#!/usr/bin/env python3
"""R23 read-only inventory of parser-upgrade targets and offline recoverability.

Zero network access, zero mutations. Classifies old-parser published complete
targets across local ``runs/`` (both ``.html`` and ``.html.gz``) and
``EvidenceStore`` into:
- full-offline-replayable
- partial-pages
- no-local-evidence
- version-or-hash-conflict
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import pathlib
import sqlite3
from typing import Any


def classify_recoverability(
    *,
    expected_pages: int,
    run_pages: set[str],
    evidence_pages: set[str],
    has_conflict: bool = False,
) -> str:
    if has_conflict:
        return "version-or-hash-conflict"
    combined = run_pages | evidence_pages
    if expected_pages > 0 and len(combined) >= expected_pages:
        return "full-offline-replayable"
    if combined:
        return "partial-pages"
    return "no-local-evidence"


def scan_runs_raw(runs_dir: pathlib.Path) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    if not runs_dir.is_dir():
        return found
    for pattern in ("*/raw/chess-results/tnr*", "*/chess-results/tnr*"):
        for event_dir in runs_dir.glob(pattern):
            if not event_dir.is_dir():
                continue
            tid = event_dir.name.removeprefix("tnr")
            if not tid.isdigit():
                continue
            kinds = {
                p.name.removesuffix(".gz").removesuffix(".html")
                for p in event_dir.glob("*.html*")
                if p.is_file()
            }
            if kinds:
                found.setdefault(tid, set()).update(kinds)
    return found


def scan_evidence_store(ev_root: pathlib.Path) -> tuple[dict[str, set[str]], set[str]]:
    pages: dict[str, set[str]] = {}
    conflicts: set[str] = set()
    idx = ev_root / "index.sqlite"
    if not idx.is_file():
        return pages, conflicts
    conn = sqlite3.connect(str(idx))
    try:
        for tid, page_kind, pinned in conn.execute(
            "SELECT target_id, page_kind, pinned_conflict FROM records"
        ).fetchall():
            tid_s = str(tid or "")
            if not tid_s.isdigit():
                continue
            pages.setdefault(tid_s, set()).add(str(page_kind or ""))
            if pinned:
                conflicts.add(tid_s)
    finally:
        conn.close()
    return pages, conflicts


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
    run_pages = scan_runs_raw(runs_dir)
    es_pages, es_conflicts = scan_evidence_store(ev_root)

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
        exp = int(cap.get("pagesExpected") or (3 + int(cap.get("rounds") or 0)))
        r_set = run_pages.get(tid, set())
        e_set = es_pages.get(tid, set())
        cls = classify_recoverability(
            expected_pages=exp,
            run_pages=r_set,
            evidence_pages=e_set,
            has_conflict=tid in es_conflicts,
        )
        parser_counts[ver] += 1
        class_counts[cls] += 1
        items.append({
            "tournamentID": tid,
            "parserVersion": ver,
            "rounds": cap.get("rounds"),
            "pagesExpected": exp,
            "runPages": len(r_set),
            "evidencePages": len(e_set),
            "missingPagesEstimate": max(0, exp - len(r_set | e_set)),
            "classification": cls,
            "recommendedAction": (
                "offline-replay" if cls == "full-offline-replayable"
                else "gap-fetch-only" if cls == "partial-pages"
                else "hold-conflict" if cls == "version-or-hash-conflict"
                else "quota-limited-backfill"
            ),
        })

    return {
        "schemaVersion": 1,
        "networkRequests": 0,
        "currentParserVersion": current_parser_version,
        "totalPublishedCompleteOldParser": len(items),
        "byParserVersion": dict(sorted(parser_counts.items())),
        "byRecoverability": dict(sorted(class_counts.items())),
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
