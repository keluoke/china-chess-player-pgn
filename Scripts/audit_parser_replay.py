#!/usr/bin/env python3
"""R23/R30 shared required-pages contract and read-only evidence inventory.

Zero network access, zero mutations. Used identically by ``maintenance.py`` and
``sync_chess_results_event.py`` so inventory classification and execution routing
never diverge.

Four canonical classifications:
- ``complete-replayable``: every required page is readable, hash-verified (where
  indexed), non-empty, and free of pinned conflicts.
- ``partial-pages``: at least one valid page exists; explicit ``missingPages``
  lists only the missing pages to fetch online.
- ``no-local-evidence``: zero readable required pages exist locally (even if
  ``capture-state.json`` still carries a stale ``runPrivateRoot`` string).
- ``conflict-or-corrupt``: pinned conflict, corrupt gzip/HTML, or SHA/size
  mismatch; must be held/quarantined rather than silently overwritten.
"""

from __future__ import annotations

import argparse
from collections import Counter
import gzip
import hashlib
import json
import pathlib
import sqlite3
from typing import Any


BASE_REQUIRED_PAGES: tuple[str, ...] = ("starting-rank", "standings", "tournament-details")


def required_page_kinds(entry: dict[str, Any] | None = None, *, rounds: int | None = None) -> list[str]:
    """Return the canonical ordered list of required raw page kinds for an event."""
    if rounds is None:
        raw_r = (entry or {}).get("rounds") or (entry or {}).get("standingsThroughRound") or 0
        try:
            rounds = int(raw_r)
        except (TypeError, ValueError):
            rounds = 0
    kinds = list(BASE_REQUIRED_PAGES)
    if rounds and rounds > 0:
        kinds.extend(f"round-{i}" for i in range(1, rounds + 1))
    return kinds


def _verify_raw_file(path: pathlib.Path) -> tuple[bool, str]:
    """Verify a local ``.html`` or ``.html.gz`` file is readable and looks like HTML."""
    try:
        raw = path.read_bytes()
        if path.name.endswith(".gz"):
            raw = gzip.decompress(raw)
        if len(raw) < 100:
            return False, "too-small"
        sample = raw[:20000].lower()
        if b"<html" not in sample and b"<table" not in sample and b"<!doctype" not in sample:
            return False, "not-html"
        return True, ""
    except (OSError, gzip.BadGzipFile, EOFError, ValueError) as exc:
        return False, f"corrupt:{type(exc).__name__}"


def _verify_evidence_blob(ev_root: pathlib.Path, sha256: str, expected_bytes: int | None) -> tuple[bool, str]:
    """Verify an EvidenceStore blob using EvidenceStore's real ``.bin.gz`` reader (R36)."""
    if not sha256 or len(sha256) != 64:
        return False, "invalid-sha"
    from evidence_store import EvidenceCorruptError, EvidenceStore
    store = EvidenceStore(ev_root)
    try:
        store.read_blob(sha256, int(expected_bytes) if expected_bytes is not None and int(expected_bytes) > 0 else None)
        return True, ""
    except EvidenceCorruptError as exc:
        msg = str(exc).lower()
        if "missing blob" in msg:
            return False, "missing"
        return False, f"corrupt:{msg[:80]}"
    except OSError as exc:
        return False, f"corrupt:{type(exc).__name__}"


def scan_runs_raw(runs_dir: pathlib.Path) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
    """Scan local ``runs/`` validating actual file readability (never paths alone)."""
    found: dict[str, set[str]] = {}
    corrupt: dict[str, list[str]] = {}
    if not runs_dir.is_dir():
        return found, corrupt
    for pattern in ("*/raw/chess-results/tnr*", "*/chess-results/tnr*"):
        for event_dir in runs_dir.glob(pattern):
            if not event_dir.is_dir():
                continue
            tid = event_dir.name.removeprefix("tnr")
            if not tid.isdigit():
                continue
            for p in sorted(event_dir.glob("*.html*")):
                if not p.is_file():
                    continue
                kind = p.name.removesuffix(".gz").removesuffix(".html")
                ok, reason = _verify_raw_file(p)
                if ok:
                    found.setdefault(tid, set()).add(kind)
                else:
                    corrupt.setdefault(tid, []).append(f"run:{p.name}:{reason}")
    return found, corrupt


def scan_evidence_store(
    ev_root: pathlib.Path,
    *,
    source_type: str = "chess-results-event",
) -> tuple[dict[str, set[str]], set[str], dict[str, list[str]]]:
    """Scan EvidenceStore index strictly scoped to ``source_type`` (R36).

    Never mixes player-search or directory pages into event replay inventories.
    Separates ``pinned-conflict``, ``missing``, ``corrupt``, and ``wrong-target``.
    """
    pages: dict[str, set[str]] = {}
    conflicts: set[str] = set()
    corrupt: dict[str, list[str]] = {}
    idx = ev_root / "index.sqlite"
    if not idx.is_file():
        return pages, conflicts, corrupt
    conn = sqlite3.connect(str(idx))
    try:
        rows = conn.execute(
            "SELECT source_type, target_id, page_kind, sha256, raw_bytes, pinned_conflict "
            "FROM records WHERE source_type = ?",
            (source_type,),
        ).fetchall()
    finally:
        conn.close()
    checked_blobs: dict[str, tuple[bool, str]] = {}
    for row_src, tid, page_kind, sha256, raw_bytes, pinned in rows:
        tid_s = str(tid or "")
        if not tid_s.isdigit():
            continue
        if row_src != source_type:
            corrupt.setdefault(tid_s, []).append(f"ev:{page_kind}:wrong-target")
            continue
        if pinned:
            conflicts.add(tid_s)
        sha_s = str(sha256 or "")
        if sha_s not in checked_blobs:
            checked_blobs[sha_s] = _verify_evidence_blob(ev_root, sha_s, raw_bytes)
        ok, reason = checked_blobs[sha_s]
        if ok:
            pages.setdefault(tid_s, set()).add(str(page_kind or ""))
        else:
            corrupt.setdefault(tid_s, []).append(f"ev:{page_kind}:{reason}")
    return pages, conflicts, corrupt


def classify_recoverability(
    *,
    required_pages: list[str] | None = None,
    expected_pages: int = 0,
    run_pages: set[str],
    evidence_pages: set[str],
    has_conflict: bool = False,
    corrupt_reasons: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Classify one event strictly into the 4 R30 buckets and return missing pages."""
    if has_conflict or corrupt_reasons:
        return "conflict-or-corrupt", []
    combined = run_pages | evidence_pages
    if required_pages:
        missing = [pk for pk in required_pages if pk not in combined]
        if not missing:
            return "complete-replayable", []
        if len(missing) < len(required_pages):
            return "partial-pages", missing
        return "no-local-evidence", list(required_pages)
    # Fallback when called with count only
    if expected_pages > 0 and len(combined) >= expected_pages:
        return "complete-replayable", []
    if combined:
        return "partial-pages", []
    return "no-local-evidence", []


def assess_target_evidence(
    tid: str,
    entry: dict[str, Any] | None,
    runs_dir: pathlib.Path,
    ev_root: pathlib.Path,
) -> dict[str, Any]:
    """Single-target canonical evidence check shared by scheduler and collector."""
    req = required_page_kinds(entry)
    r_pages: set[str] = set()
    corrupt_reasons: list[str] = []
    prev_root = (entry or {}).get("runPrivateRoot")
    candidate_dirs: list[pathlib.Path] = []
    if prev_root:
        pr = pathlib.Path(str(prev_root)) / "raw" / "chess-results" / f"tnr{tid}"
        if pr.is_dir():
            candidate_dirs.append(pr)
    if runs_dir.is_dir():
        for pattern in (f"*/raw/chess-results/tnr{tid}", f"*/chess-results/tnr{tid}"):
            for d in runs_dir.glob(pattern):
                if d.is_dir() and d not in candidate_dirs:
                    candidate_dirs.append(d)
    for d in candidate_dirs:
        for p in sorted(d.glob("*.html*")):
            if not p.is_file():
                continue
            ok, reason = _verify_raw_file(p)
            kind = p.name.removesuffix(".gz").removesuffix(".html")
            if ok:
                r_pages.add(kind)
            else:
                corrupt_reasons.append(f"run:{p.name}:{reason}")

    e_pages: set[str] = set()
    has_conflict = False
    idx = ev_root / "index.sqlite"
    if idx.is_file():
        conn = sqlite3.connect(str(idx))
        try:
            rows = conn.execute(
                "SELECT page_kind, sha256, raw_bytes, pinned_conflict FROM records "
                "WHERE source_type = ? AND target_id = ?",
                ("chess-results-event", str(tid)),
            ).fetchall()
        finally:
            conn.close()
        for page_kind, sha256, raw_bytes, pinned in rows:
            if pinned:
                has_conflict = True
            ok, reason = _verify_evidence_blob(ev_root, str(sha256 or ""), raw_bytes)
            if ok:
                e_pages.add(str(page_kind or ""))
            else:
                corrupt_reasons.append(f"ev:{page_kind}:{reason}")

    cls, missing = classify_recoverability(
        required_pages=req,
        run_pages=r_pages,
        evidence_pages=e_pages,
        has_conflict=has_conflict,
        corrupt_reasons=corrupt_reasons,
    )
    return {
        "tournamentID": str(tid),
        "requiredPages": req,
        "runPages": sorted(r_pages),
        "evidencePages": sorted(e_pages),
        "missingPages": missing,
        "hasConflict": has_conflict,
        "corruptReasons": corrupt_reasons,
        "staleRunPrivateRoot": bool(prev_root and not pathlib.Path(str(prev_root)).exists()),
        "classification": cls,
    }


def inventory(
    *,
    public_events: list[dict[str, Any]],
    pool_candidates: dict[str, dict[str, Any]],
    capture_state: dict[str, dict[str, Any]],
    runs_dir: pathlib.Path,
    ev_root: pathlib.Path,
    current_parser_version: str = "chess-results-v9",
) -> dict[str, Any]:
    pub_tids = {
        str(e.get("tournamentID"))
        for e in public_events
        if e.get("detailStatus") == "published" and e.get("tournamentID")
    }
    run_pages, run_corrupt = scan_runs_raw(runs_dir)
    es_pages, es_conflicts, es_corrupt = scan_evidence_store(ev_root)

    parser_counts: Counter[str] = Counter()
    class_counts: Counter[str] = Counter()
    items: list[dict[str, Any]] = []

    for tid, pool_item in sorted(pool_candidates.items()):
        if tid not in pub_tids or pool_item.get("status") != "pending":
            continue
        cap = capture_state.get(tid, {})
        ver = str(cap.get("parserVersion") or "")
        if cap.get("status") != "complete" or not ver or ver == current_parser_version:
            continue
        req = required_page_kinds(cap)
        r_set = run_pages.get(tid, set())
        e_set = es_pages.get(tid, set())
        c_reasons = run_corrupt.get(tid, []) + es_corrupt.get(tid, [])
        cls, missing = classify_recoverability(
            required_pages=req,
            run_pages=r_set,
            evidence_pages=e_set,
            has_conflict=tid in es_conflicts,
            corrupt_reasons=c_reasons,
        )
        prev_root = str(cap.get("runPrivateRoot") or "")
        stale_root = bool(prev_root and not pathlib.Path(prev_root).exists())
        parser_counts[ver] += 1
        class_counts[cls] += 1
        items.append({
            "tournamentID": tid,
            "parserVersion": ver,
            "rounds": cap.get("rounds"),
            "requiredPages": req,
            "pagesExpected": len(req),
            "runPages": len(r_set),
            "evidencePages": len(e_set),
            "missingPages": missing,
            "missingPagesEstimate": len(missing),
            "staleRunPrivateRoot": stale_root,
            "corruptReasons": c_reasons,
            "classification": cls,
            "recommendedAction": (
                "offline-replay" if cls == "complete-replayable"
                else "gap-fetch-only" if cls == "partial-pages"
                else "hold-conflict" if cls == "conflict-or-corrupt"
                else "quota-limited-backfill"
            ),
        })

    return {
        "schemaVersion": 2,
        "networkRequests": 0,
        "currentParserVersion": current_parser_version,
        "totalPublishedCompleteOldParser": len(items),
        "byParserVersion": dict(sorted(parser_counts.items())),
        "byRecoverability": dict(sorted(class_counts.items())),
        "staleRunPrivateRootCount": sum(1 for row in items if row["staleRunPrivateRoot"]),
        "items": items,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base = pathlib.Path.home() / "Library/Application Support/ChinaChessPlayerPGN"
    parser.add_argument("--inputs", type=pathlib.Path, default=base / "maintenance" / "inputs.json")
    parser.add_argument("--pool", type=pathlib.Path, default=base / "chess-results" / "event-discovery-pool.json")
    parser.add_argument("--capture-state", type=pathlib.Path, default=base / "chess-results" / "capture-state.json")
    parser.add_argument("--runs-dir", type=pathlib.Path, default=base / "runs")
    parser.add_argument("--evidence-store", type=pathlib.Path, default=base / "evidence-store")
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    events = json.loads(args.inputs.read_text(encoding="utf-8")).get("events", {}).get("events", [])
    pool = json.loads(args.pool.read_text(encoding="utf-8")).get("candidates", {})
    cap = json.loads(args.capture_state.read_text(encoding="utf-8")).get("events", {}) if args.capture_state.is_file() else {}
    report = inventory(
        public_events=events,
        pool_candidates=pool,
        capture_state=cap,
        runs_dir=args.runs_dir,
        ev_root=args.evidence_store,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
