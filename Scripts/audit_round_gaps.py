#!/usr/bin/env python3
"""Read-only quality audit comparing published event rounds against discovery pool.

Never mutates public data, discovery pool, or schedules. Flags potential round
gaps for human/collector verification (planned-vs-actual vs true missing round)
and surfaces snapshot staleness and in-flight outbox deliveries (R24).
"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any


def audit_round_gaps(
    public_events: list[dict[str, Any]],
    pool_candidates: dict[str, dict[str, Any]],
    capture_state: dict[str, dict[str, Any]] | None = None,
    *,
    input_snapshot_id: str | None = None,
    live_snapshot_id: str | None = None,
    inputs_synced_at: Any = None,
    in_flight_runs: list[str] | None = None,
) -> dict[str, Any]:
    pub_by_tid = {
        str(e.get("tournamentID")): e
        for e in public_events
        if e.get("detailStatus") == "published" and e.get("tournamentID")
    }
    gaps: list[dict[str, Any]] = []
    for tid, pool_item in sorted(pool_candidates.items()):
        pub = pub_by_tid.get(str(tid))
        if not pub:
            continue
        pub_rounds = pub.get("rounds")
        pool_rounds = pool_item.get("rounds")
        try:
            pr = int(pub_rounds) if pub_rounds is not None else 0
            dr = int(pool_rounds) if pool_rounds is not None else 0
        except (TypeError, ValueError):
            continue
        if pr > 0 and dr > pr:
            cap = (capture_state or {}).get(str(tid), {})
            gaps.append({
                "tournamentID": str(tid),
                "displayName": pub.get("displayName") or pool_item.get("eventName") or "",
                "publishedRounds": pr,
                "poolRounds": dr,
                "delta": dr - pr,
                "poolDate": pool_item.get("date"),
                "captureStatus": cap.get("status"),
                "captureErrorCode": cap.get("errorCode"),
                "captureDateEnd": cap.get("dateEnd"),
                "captureUpdatedAt": cap.get("updatedAt"),
                "classification": "needs-source-verification",
            })
    inputs_stale = bool(live_snapshot_id and input_snapshot_id and live_snapshot_id != input_snapshot_id)
    return {
        "schemaVersion": 2,
        "inputSnapshotId": input_snapshot_id,
        "liveSnapshotId": live_snapshot_id,
        "inputsStale": inputs_stale,
        "inputsSyncedAt": inputs_synced_at,
        "inFlightRuns": sorted(set(in_flight_runs or [])),
        "publishedChecked": len(pub_by_tid),
        "gapCount": len(gaps),
        "gaps": sorted(gaps, key=lambda x: (-x["delta"], x["tournamentID"])),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base = pathlib.Path.home() / "Library" / "Application Support" / "ChinaChessPlayerPGN"
    parser.add_argument("--inputs", type=pathlib.Path, default=base / "maintenance" / "inputs.json")
    parser.add_argument("--production", type=pathlib.Path, default=base / "maintenance" / "production.json")
    parser.add_argument("--pool", type=pathlib.Path, default=base / "chess-results" / "event-discovery-pool.json")
    parser.add_argument("--capture-state", type=pathlib.Path, default=base / "chess-results" / "capture-state.json")
    parser.add_argument("--outbox", type=pathlib.Path, default=base / "outbox")
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    raw_inputs = json.loads(args.inputs.read_text(encoding="utf-8"))
    ev_wrap = raw_inputs.get("events", {})
    events = ev_wrap.get("events", [])
    input_snap = ev_wrap.get("snapshotId")
    prod = json.loads(args.production.read_text(encoding="utf-8")) if args.production.is_file() else {}
    live_snap = prod.get("snapshotId")
    in_flight: list[str] = []
    if args.outbox.is_dir():
        for dp in args.outbox.glob("*/delivery.json"):
            try:
                d = json.loads(dp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if d.get("status") in {"pending", "pushed", "ingested-to-main", "indexes-rebuilt", "deployed"}:
                in_flight.append(str(d.get("runId") or dp.parent.name))
    pool = json.loads(args.pool.read_text(encoding="utf-8")).get("candidates", {})
    cap = json.loads(args.capture_state.read_text(encoding="utf-8")).get("events", {}) if args.capture_state.is_file() else {}
    report = audit_round_gaps(
        events,
        pool,
        cap,
        input_snapshot_id=input_snap,
        live_snapshot_id=live_snap,
        inputs_synced_at=prod.get("observed"),
        in_flight_runs=in_flight,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
