#!/usr/bin/env python3
"""Single-entry derived-data rebuild under one atomic snapshot id.

Every derived artifact is rebuilt in dependency order (review §3.2) under one
exported ``SNAPSHOT_ID``:

    canonical player facts → completeness → person observations → domestic identity → projections
    → aggregates → API → validators → snapshot-consistency gate

Builders report structured outcomes: their stdout JSON may carry ``skipped``
(kept committed output) or ``reprojected`` (manifest re-derived from committed
public files); both are recorded verbatim in ``docs/data/snapshot.json`` —
never silently upgraded to "built" (review §3.1).

Atomic-switch semantics: if any step fails — including the final check that
every public derived manifest references this snapshot id — the process
aborts with a non-zero exit and nothing is committed, so the previously
committed snapshot keeps serving as a whole.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SNAPSHOT_JSON = ROOT / "docs" / "data" / "snapshot.json"
REQUIRED_BUILDERS = (
    'Scripts/build_seo_pages.py',
    'Scripts/validate_seo_pages.py',
    'Scripts/event_pgn_objects.py',
    'Scripts/apply_aliases_to_registry.py',
    'Scripts/build_player_facts.py',
    'Scripts/build_static_player_pgn.py',
    'Scripts/build_pgn_collection_status.py',
    'Scripts/build_completeness_report.py',
    'Scripts/build_event_details.py',
    'Scripts/build_person_observations.py',
    'Scripts/sync_domestic_players.py',
    'Scripts/build_domestic_progressions.py',
    'Scripts/build_event_catalog.py',
    'Scripts/build_master_series_summary.py',
    'Scripts/build_player_participation.py',
    'Scripts/archive_rating_observations.py',
    'Scripts/build_domestic_event_queue.py',
    'Scripts/build_data_quality_audit.py',
    'Scripts/reconcile_pgn_sources.py',
    'Scripts/build_search_bootstrap.py',
    'Scripts/build_public_metrics.py',
    'Scripts/build_leaderboards.py',
    'Scripts/build_brilliancies.py',
    'Scripts/build_api.py',
    'Scripts/build_changelog.py',
    'Scripts/build_dashboard.py',
    'Scripts/build_event_library.py',
    'Scripts/validate_registry_authority.py',
    'Scripts/validate_public_metrics.py',
    'Scripts/validate_brilliancies.py',
    'Scripts/validate_game_quality.py',
    'Scripts/validate_public_privacy.py',
    'Scripts/validate_snapshot_consistency.py',
    'Scripts/validate_registry_release.py',
    'Scripts/validate_identity_clustering.py',
)

def preflight_builders():
    missing = [name for name in REQUIRED_BUILDERS if not (ROOT / name).is_file()]
    if missing:
        raise RuntimeError("SNAPSHOT_BUILDER_MISSING: " + ", ".join(missing))



def file_fact(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {"path": str(path.relative_to(ROOT)), "present": False}
    raw = path.read_bytes()
    fact = {
        "path": str(path.relative_to(ROOT)),
        "present": True,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    if path.suffix == ".json":
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                fact["schemaVersion"] = payload.get("schemaVersion")
                if isinstance(payload.get("events"), list):
                    fact["eventCount"] = len(payload["events"])
                elif isinstance(payload.get("events"), dict):
                    fact["eventCount"] = len(payload["events"])
            elif isinstance(payload, list):
                fact["rowCount"] = len(payload)
        except (UnicodeDecodeError, json.JSONDecodeError):
            fact["schemaVersion"] = "invalid"
    return fact


def output_facts() -> list[dict]:
    paths = [
        ROOT / "docs/data/seo/manifest.json",
        ROOT / "data/generated/local-release-manifest.json",
        ROOT / "docs/data/registry/players.json",
        ROOT / "docs/data/registry/manifest.json",
        ROOT / "data/generated/person-observations.csv",
        ROOT / "data/generated/person-observations.meta.json",
        ROOT / "data/generated/event-completeness-report.json",
        ROOT / "data/generated/game-result-review.json",
        ROOT / "data/generated/chess-results-player-events.csv",
        ROOT / "data/generated/chess-results-player-name-map.csv",
        ROOT / "data/generated/pgn-collection-status.json",
        ROOT / "data/generated/r2-object-receipts/events--chess-results.json",
        ROOT / "docs/data/index/event-pgn-objects.json",
        ROOT / "docs/data/index/catalog-pgn-packages.json",
        ROOT / "docs/data/index/public-events.json",
        ROOT / "docs/data/brilliancies/manifest.json",
        ROOT / "docs/data/brilliancies/items.json",
        ROOT / "data/generated/player-event-facts/manifest.json",
        ROOT / "data/generated/player-game-facts/manifest.json",
        ROOT / "data/manual/domestic-player-sightings.csv",
        ROOT / "data/manual/player-identity-links.csv",
        ROOT / "data/manual/presentation-disputes.csv",
        ROOT / "data/manual/brilliancies/curated.json",
        ROOT / "data/manual/brilliancies/archive-date-corrections.json",
    ]
    approved_dir = ROOT / "data/generated/brilliancies-approved"
    for directory, pattern in ((ROOT / 'docs/data/brilliancies/shards', '*.json'),
                               (ROOT / 'docs/data/brilliancies/pgn', '*.pgn'),
                               (ROOT / 'docs/data/brilliancies/lists', '*.json*')):
        paths.extend(sorted(directory.glob(pattern)))
    paths.append(approved_dir / "manifest.json")
    if approved_dir.is_dir():
        paths.extend(sorted(path for path in approved_dir.glob("*.json")
                            if path.name != "manifest.json"))
    return [file_fact(path) for path in paths]


def input_facts() -> list[dict]:
    # Capture before the first builder mutates the candidate tree.
    derived = {"game-result-review.json", "event-completeness-report.json", "pgn-collection-status.json", "event-pgn-objects.json", "catalog-pgn-packages.json", "public-events.json"}
    return [{**fact, "role": "retained-observation-baseline" if "person-observations" in fact["path"] else "canonical-input"}
            for fact in output_facts()
            if pathlib.Path(fact["path"]).name not in derived
            and "player-event-facts/" not in fact["path"]
            and "player-game-facts/" not in fact["path"]
            and "docs/data/seo/" not in fact["path"]
            and "docs/data/brilliancies/" not in fact["path"]]


def snapshot_document(
    snapshot_id: str,
    generated_at: str,
    input_commit: str,
    facts: list[dict],
    steps: list[dict],
    outputs: list[dict] | None = None,
) -> dict:
    return {
        "schemaVersion": 6,
        "snapshotId": snapshot_id,
        "generatedAt": generated_at,
        "inputCommit": input_commit,
        "producerVersion": "build-release-snapshot-v6",
        "inputs": facts,
        "outputs": outputs or [],
        "steps": steps,
    }


def atomic_snapshot_bytes(raw: bytes | None) -> None:
    """Atomically install snapshot bytes, or remove a candidate when absent."""
    if raw is None:
        SNAPSHOT_JSON.unlink(missing_ok=True)
        return
    SNAPSHOT_JSON.parent.mkdir(parents=True, exist_ok=True)
    temporary = SNAPSHOT_JSON.with_name(f".{SNAPSHOT_JSON.name}.{os.getpid()}.tmp")
    temporary.write_bytes(raw)
    os.replace(temporary, SNAPSHOT_JSON)


def write_snapshot(payload: dict) -> None:
    atomic_snapshot_bytes(
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )


def step(cmd: list[str]) -> dict:
    """Run one build step; abort the snapshot on failure."""
    if len(cmd) > 1 and cmd[1].endswith(".py") and not (ROOT / cmd[1]).is_file():
        raise RuntimeError(f"SNAPSHOT_BUILDER_MISSING: {cmd[1]}")
    started = dt.datetime.now(dt.timezone.utc)
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode != 0:
        print(f"SNAPSHOT ABORTED at: {' '.join(cmd)} (exit {result.returncode})", file=sys.stderr)
        raise SystemExit(result.returncode or 1)
    status = "built"
    detail = None
    # Builders speak a structured convention on their last stdout line.
    for line in reversed(result.stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            break
        if "skipped" in payload:
            status, detail = "skipped", payload.get("skipped")
        elif "reprojected" in payload:
            status, detail = "reprojected", f"manifest re-derived ({payload.get('reprojected')} events)"
        break
    return {
        "command": " ".join(cmd),
        "required": True,
        "status": status,
        **({"detail": detail} if detail else {}),
        "seconds": round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-registry-aliases", action="store_true")
    parser.add_argument("--skip-domestic", action="store_true")
    parser.add_argument("--display-name-base", type=pathlib.Path,
                        help="Opt in to fast-path evaluation against a separate, trusted prior release checkout")
    parser.add_argument("--display-name-base-sha256", help="SHA-256 of the trusted prior docs/data/snapshot.json")
    args = parser.parse_args()
    if bool(args.display_name_base) != bool(args.display_name_base_sha256):
        parser.error("--display-name-base and --display-name-base-sha256 must be supplied together")

    from snapshot_context import snapshot_id
    sid = snapshot_id()
    os.environ["SNAPSHOT_ID"] = sid
    print(f"snapshotId={sid}")
    input_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    print(f"inputCommit={input_commit}")

    preflight_builders()
    facts = input_facts()
    py = sys.executable
    steps: list[dict] = []

    # --- registry layer -------------------------------------------------
    if not args.skip_registry_aliases and (ROOT / "docs/data/registry/players.json").is_file():
        steps.append(step([py, "Scripts/apply_aliases_to_registry.py"]))
    steps.append(step([
        py, "Scripts/validate_registry_release.py",
        "--registry", "docs/data/registry",
        "--corrections", "data/community/name-corrections.csv",
    ]))

    plan = None
    if args.display_name_base is not None and not (args.skip_registry_aliases or args.skip_domestic):
        from display_name_fast_path import ReusePlan
        try:
            plan = ReusePlan.prepare(args.display_name_base.resolve(), args.display_name_base_sha256, sid)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as error:
            print(json.dumps({"displayNameFastPath": "full", "reason": str(error)}, ensure_ascii=False))
        else:
            print(json.dumps({"displayNameFastPath": "enabled", "fideId": plan.fid}, ensure_ascii=False))
    elif args.display_name_base is not None:
        print('{"displayNameFastPath":"full","reason":"standard registry/domestic stages required"}')

    def run_stage(script):
        cmd = [py, f"Scripts/{script}"]
        if plan is None:
            return step(cmd)
        started = dt.datetime.now(dt.timezone.utc)
        status = "reprojected"
        detail = f"verified single display-name correction for FIDE {plan.fid}"
        if script == "build_player_facts.py":
            plan.write_facts(sid)
        elif script == "build_static_player_pgn.py":
            plan.project_player(sid)
        else:
            print(json.dumps(plan.brilliancy_step(script, sid), ensure_ascii=False))
            status, detail = "built", f"verified archived PGN lookup reuses: {plan.memo.hits}"
        return {"command": " ".join(cmd), "required": True, "status": status, "detail": detail,
                "seconds": round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 1)}

    # --- PGN / event fact layers ---------------------------------------
    # Canonical static PGNs are immutable inputs here. ``sync_static_pgn`` is
    # an explicit migration/collection utility and must not read its previous
    # indexes during a derived rebuild.
    steps.append(run_stage("build_player_facts.py"))
    steps.append(run_stage("build_static_player_pgn.py"))
    steps.append(step([py, "Scripts/build_pgn_collection_status.py"]))
    # CompletenessReport decides the publishable event set BEFORE any public
    # event projection or identity layer consumes event facts.
    steps.append(step([py, "Scripts/build_completeness_report.py"]))
    # The event roster projection resolves same-event FIDE IDs used by the
    # display-only identity candidate layer below.
    steps.append(step([py, "Scripts/build_event_details.py"]))


    # --- identity layers (observations BEFORE domestic sync, review §3.2) --
    steps.append(step([py, "Scripts/build_person_observations.py"]))
    if not args.skip_domestic:
        steps.append(step([py, "Scripts/sync_domestic_players.py"]))
        # Embedded FIDE-labelled roster rows act as an offline truth set.
        # A precision or hard-conflict regression aborts the whole snapshot
        # before any downstream search/API projection is rebuilt.
        steps.append(step([
            py, "Scripts/validate_identity_clustering.py",
        ]))
        steps.append(step([py, "Scripts/build_domestic_progressions.py"]))

    # --- public event projections --------------------------------------
    steps.append(step([py, "Scripts/build_event_catalog.py"]))
    steps.append(step([py, "Scripts/build_event_library.py"]))
    steps.append(step([py, "Scripts/event_pgn_objects.py"]))
    steps.append(step([py, "Scripts/build_master_series_summary.py"]))
    steps.append(step([py, "Scripts/build_player_participation.py"]))

    # --- maintainer queues / audits ------------------------------------
    steps.append(step([py, "Scripts/archive_rating_observations.py"]))
    steps.append(step([py, "Scripts/build_domestic_event_queue.py"]))
    steps.append(step([py, "Scripts/build_data_quality_audit.py"]))
    steps.append(step([py, "Scripts/reconcile_pgn_sources.py", "--write-audit"]))

    # --- user-facing aggregates ----------------------------------------
    steps.append(step([py, "Scripts/build_search_bootstrap.py"]))
    steps.append(step([py, "Scripts/build_public_metrics.py"]))
    steps.append(step([py, "Scripts/build_leaderboards.py"]))
    steps.append(run_stage("build_brilliancies.py"))
    steps.append(step([py, "Scripts/build_api.py"]))
    steps.append(step([py, "Scripts/build_changelog.py"]))
    steps.append(step([py, "Scripts/build_dashboard.py"]))
    steps.append(step([py, "Scripts/build_seo_pages.py"]))

    # --- gates ----------------------------------------------------------
    steps.append(step([py, "Scripts/validate_registry_authority.py"]))
    steps.append(step([py, "Scripts/validate_public_metrics.py"]))
    steps.append(run_stage("validate_brilliancies.py"))
    steps.append(step([py, "Scripts/validate_game_quality.py"]))
    steps.append(step([py, "Scripts/validate_public_privacy.py"]))

    # The consistency gate reads the canonical path, so install a candidate
    # there temporarily. If the gate or final write fails, restore the exact
    # previous snapshot bytes; a failed rebuild must never leave a new,
    # unverified snapshot id in the worktree.
    outputs = [fact for fact in output_facts()
               if not fact["path"].startswith("data/manual/")
               and not fact["path"].startswith("data/generated/brilliancies-approved/")
               and pathlib.Path(fact["path"]).name not in {"local-release-manifest.json", "chess-results-player-events.csv", "chess-results-player-name-map.csv", "events--chess-results.json"}]
    generated_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    previous_snapshot = SNAPSHOT_JSON.read_bytes() if SNAPSHOT_JSON.is_file() else None
    try:
        write_snapshot(snapshot_document(sid, generated_at, input_commit, facts, steps, outputs))
        steps.append(step([py, "Scripts/validate_seo_pages.py"]))
        steps.append(step([py, "Scripts/validate_snapshot_consistency.py"]))
        write_snapshot(snapshot_document(sid, generated_at, input_commit, facts, steps, outputs))
    except BaseException:
        atomic_snapshot_bytes(previous_snapshot)
        raise
    print(json.dumps({
        "snapshotId": sid,
        "steps": len(steps),
        "built": sum(1 for s in steps if s["status"] == "built"),
        "skipped": sum(1 for s in steps if s["status"].startswith("skipped")),
        "reprojected": sum(1 for s in steps if s["status"] == "reprojected"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
