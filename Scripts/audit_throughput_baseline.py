#!/usr/bin/env python3
"""R32 read-only same-window throughput, stock-conservation, latency & ranking audit.

Zero network access, zero mutations. Reads maintenance.sqlite, telemetry.sqlite,
event-discovery-pool.json, capture-state.json, and outbox/ to report:
- Daily stock conservation (opening, deduped new, re-due, completed, quarantined, closing)
- Launches vs cache no-ops vs real wire requests vs deliveries vs online-verified
- Backlog age distribution and wait/latency median & P95 (never zeroing incomplete items)
- Cost breakdown by format/rounds/player-count/PGN/cache
- Offline comparison of current vs cost-calibrated queue ordering
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import datetime as dt
import json
import pathlib
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")


def _parse_iso(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZONE)
        return d
    except ValueError:
        return None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * pct)))
    return round(s[idx], 2)


def compute_throughput_baseline(
    *,
    maintenance_db: pathlib.Path,
    telemetry_db: pathlib.Path,
    pool_path: pathlib.Path,
    capture_state_path: pathlib.Path,
    outbox_dir: pathlib.Path,
    days: int = 7,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    now = now_dt or dt.datetime.now(ZONE)
    pool = json.loads(pool_path.read_text(encoding="utf-8")).get("candidates", {}) if pool_path.is_file() else {}
    cap = json.loads(capture_state_path.read_text(encoding="utf-8")).get("events", {}) if capture_state_path.is_file() else {}

    # 1. Backlog age distribution (separate incomplete/waiting — never zero-fill!)
    pending_ages_days: list[float] = []
    never_captured = 0
    quarantined_or_unsupported = 0
    complete_count = 0
    for tid, item in pool.items():
        if item.get("status") != "pending":
            continue
        c = cap.get(tid, {})
        st = c.get("status")
        if st == "complete":
            complete_count += 1
        elif st in {"quarantined", "unsupported"}:
            quarantined_or_unsupported += 1
        else:
            if not c:
                never_captured += 1
            disc = _parse_iso(item.get("firstDiscoveredAt")) or _parse_iso(item.get("date"))
            if disc:
                pending_ages_days.append(max(0.0, (now - disc).total_seconds() / 86400.0))

    # 2. Daily discovery additions & maintenance runs
    new_by_day: Counter[str] = Counter()
    for item in pool.values():
        disc = _parse_iso(item.get("firstDiscoveredAt"))
        if disc:
            new_by_day[disc.astimezone(ZONE).date().isoformat()] += 1

    runs_by_day: dict[str, Counter[str]] = defaultdict(Counter)
    if maintenance_db.is_file():
        conn = sqlite3.connect(str(maintenance_db))
        try:
            for task, started, finished, result, run_id, detail in conn.execute(
                "SELECT task, started, finished, result, run_id, detail FROM runs"
            ).fetchall():
                if not started:
                    continue
                day = dt.datetime.fromtimestamp(int(started), tz=ZONE).date().isoformat()
                if str(task).startswith("event:"):
                    runs_by_day[day]["eventLaunches"] += 1
                    if result == "ok":
                        runs_by_day[day]["eventOk"] += 1
                    elif result == "deferred":
                        runs_by_day[day]["eventDeferred"] += 1
                    else:
                        runs_by_day[day]["eventFailed"] += 1
                elif task == "players":
                    runs_by_day[day]["playerDiscoveryBatches"] += 1
                elif task == "directory":
                    runs_by_day[day]["directoryChecks"] += 1
        finally:
            conn.close()

    # 3. Telemetry wire requests, cache no-ops, failures, cost breakdowns
    wire_by_day: dict[str, Counter[str]] = defaultdict(Counter)
    event_wire_map: dict[tuple[str, str], dict[str, Any]] = {}
    if telemetry_db.is_file():
        conn = sqlite3.connect(str(telemetry_db))
        try:
            for ts, provider, purpose, tid, status_code, cache_hit, outcome, run_id in conn.execute(
                "SELECT ts, provider, purpose, target_id, status_code, cache_hit, outcome, run_id FROM http_requests"
            ).fetchall():
                d = _parse_iso(ts)
                day = d.astimezone(ZONE).date().isoformat() if d else "unknown"
                if cache_hit:
                    wire_by_day[day]["cacheHits"] += 1
                else:
                    wire_by_day[day]["wireRequests"] += 1
                    if outcome == "error":
                        wire_by_day[day]["wireErrors"] += 1
                    if tid is None:
                        wire_by_day[day]["wireNoTargetId"] += 1
                    if run_id and tid and (str(purpose).startswith("event-detail:") or str(purpose).startswith("pgn")):
                        rec = event_wire_map.setdefault((str(run_id), str(tid)), {"wire": 0, "errors": 0, "hops302": 0})
                        rec["wire"] += 1
                        if outcome == "error":
                            rec["errors"] += 1
                        if status_code == 302:
                            rec["hops302"] += 1
        finally:
            conn.close()

    # 4. Delivery & online-verified latency (from createdAt -> online.checkedAt)
    delivered_by_day: Counter[str] = Counter()
    verified_by_day: Counter[str] = Counter()
    online_latencies_min: list[float] = []
    waiting_deliveries = 0
    if outbox_dir.is_dir():
        for dp in outbox_dir.glob("*/delivery.json"):
            try:
                d = json.loads(dp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            created = _parse_iso(d.get("createdAt"))
            if created:
                delivered_by_day[created.astimezone(ZONE).date().isoformat()] += 1
            if d.get("status") == "online-verified":
                checked = _parse_iso(((d.get("receipts") or {}).get("online") or {}).get("checkedAt"))
                if checked:
                    verified_by_day[checked.astimezone(ZONE).date().isoformat()] += 1
                    if created:
                        online_latencies_min.append(max(0.0, (checked - created).total_seconds() / 60.0))
            elif d.get("status") not in {"abandoned"}:
                waiting_deliveries += 1

    # 5. Cost breakdown by format / round-bucket / player-bucket
    by_format: dict[str, list[int]] = defaultdict(list)
    by_rounds: dict[str, list[int]] = defaultdict(list)
    by_players: dict[str, list[int]] = defaultdict(list)
    for (_rid, tid), stats in event_wire_map.items():
        c = cap.get(tid, {})
        fmt = str(c.get("format") or "unknown")
        by_format[fmt].append(stats["wire"])
        rds = int(c.get("rounds") or 0)
        rb = "unknown" if rds <= 0 else ("1-5r" if rds <= 5 else ("6-9r" if rds <= 9 else "10r+"))
        by_rounds[rb].append(stats["wire"])
        pls = int(c.get("players") or 0)
        pb = "unknown" if pls <= 0 else ("1-50p" if pls <= 50 else ("51-150p" if pls <= 150 else "151p+"))
        by_players[pb].append(stats["wire"])

    def _dist(m: dict[str, list[int]]) -> dict[str, dict[str, Any]]:
        return {
            k: {
                "samples": len(vs),
                "median": _percentile([float(x) for x in vs], 0.5),
                "p95": _percentile([float(x) for x in vs], 0.95),
                "min": min(vs),
                "max": max(vs),
            }
            for k, vs in sorted(m.items())
        }

    # 6. Same-window daily table (conserved stock delta reported explicitly)
    daily_rows: list[dict[str, Any]] = []
    for i in range(days - 1, -1, -1):
        day = (now.date() - dt.timedelta(days=i)).isoformat()
        rc = runs_by_day.get(day, Counter())
        wc = wire_by_day.get(day, Counter())
        new_cnt = int(new_by_day.get(day, 0))
        done_cnt = int(rc.get("eventOk", 0))
        daily_rows.append({
            "date": day,
            "dedupedNewCandidates": new_cnt,
            "eventLaunches": int(rc.get("eventLaunches", 0)),
            "eventOk": done_cnt,
            "eventDeferred": int(rc.get("eventDeferred", 0)),
            "eventFailed": int(rc.get("eventFailed", 0)),
            "netBacklogDelta": new_cnt - done_cnt,
            "playerDiscoveryBatches": int(rc.get("playerDiscoveryBatches", 0)),
            "directoryChecks": int(rc.get("directoryChecks", 0)),
            "wireRequests": int(wc.get("wireRequests", 0)),
            "cacheHits": int(wc.get("cacheHits", 0)),
            "wireErrors": int(wc.get("wireErrors", 0)),
            "wireNoTargetId": int(wc.get("wireNoTargetId", 0)),
            "deliveriesCreated": int(delivered_by_day.get(day, 0)),
            "onlineVerified": int(verified_by_day.get(day, 0)),
        })

    # 7. Offline comparison: current FIFO-by-date vs cost-calibrated score
    uncaptured_sample = []
    for tid, item in sorted(pool.items()):
        if item.get("status") != "pending" or tid in cap:
            continue
        est_rounds = int(item.get("rounds") or 0) or 7
        est_cost = float(max(6, est_rounds * 2 + 6))
        is_master = 1 if item.get("masterDirectory") else 0
        fide_cnt = len(item.get("fideIDs") or [])
        val = (100 if is_master else 40) + min(30, fide_cnt * 5)
        uncaptured_sample.append({
            "tid": tid,
            "date": item.get("date"),
            "fideCount": fide_cnt,
            "estRounds": est_rounds,
            "estCostWire": est_cost,
            "calibratedValuePerReq": round(val / est_cost, 2),
        })
    current_top = [r["tid"] for r in sorted(uncaptured_sample, key=lambda x: str(x["date"] or ""), reverse=True)[:10]]
    calibrated_top = [r["tid"] for r in sorted(uncaptured_sample, key=lambda x: (-x["calibratedValuePerReq"], x["tid"]))[:10]]

    total_new_window = sum(r["dedupedNewCandidates"] for r in daily_rows)
    total_done_window = sum(r["eventOk"] for r in daily_rows)
    can_drain = total_done_window > total_new_window

    return {
        "schemaVersion": 1,
        "networkRequests": 0,
        "productionWrites": 0,
        "windowDays": days,
        "asOf": now.isoformat(),
        "stockSnapshot": {
            "poolPendingTotal": sum(1 for item in pool.values() if item.get("status") == "pending"),
            "neverCaptured": never_captured,
            "completeInCaptureState": complete_count,
            "quarantinedOrUnsupported": quarantined_or_unsupported,
            "waitingDeliveries": waiting_deliveries,
            "incompleteWaitMedianDays": _percentile(pending_ages_days, 0.5),
            "incompleteWaitP95Days": _percentile(pending_ages_days, 0.95),
            "incompleteSamples": len(pending_ages_days),
        },
        "windowSummary": {
            "dedupedNewTotal": total_new_window,
            "eventCompletionsTotal": total_done_window,
            "netDrainTotal": total_done_window - total_new_window,
            "drainStatus": "draining" if can_drain else ("cannot-drain" if total_new_window >= total_done_window and total_new_window > 0 else "unknown"),
            "deliveryToOnlineMedianMinutes": _percentile(online_latencies_min, 0.5),
            "deliveryToOnlineP95Minutes": _percentile(online_latencies_min, 0.95),
            "latencyBasis": "delivery-createdAt-to-online-checkedAt (source-update timestamp unavailable; marked separately)",
            "onlineLatencySamples": len(online_latencies_min),
        },
        "costDistributions": {
            "byFormat": _dist(by_format),
            "byRounds": _dist(by_rounds),
            "byPlayers": _dist(by_players),
            "totalEventRunsObserved": len(event_wire_map),
        },
        "rankingComparison": {
            "currentDateFirstTop10": current_top,
            "costCalibratedTop10": calibrated_top,
            "overlapCount": len(set(current_top) & set(calibrated_top)),
            "note": "Offline comparison only; live queue order unchanged.",
        },
        "daily": daily_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base = pathlib.Path.home() / "Library/Application Support/ChinaChessPlayerPGN"
    parser.add_argument("--maintenance-db", type=pathlib.Path, default=base / "maintenance" / "maintenance.sqlite")
    parser.add_argument("--telemetry-db", type=pathlib.Path, default=base / "telemetry" / "telemetry.sqlite")
    parser.add_argument("--pool", type=pathlib.Path, default=base / "chess-results" / "event-discovery-pool.json")
    parser.add_argument("--capture-state", type=pathlib.Path, default=base / "chess-results" / "capture-state.json")
    parser.add_argument("--outbox", type=pathlib.Path, default=base / "outbox")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    report = compute_throughput_baseline(
        maintenance_db=args.maintenance_db,
        telemetry_db=args.telemetry_db,
        pool_path=args.pool,
        capture_state_path=args.capture_state,
        outbox_dir=args.outbox,
        days=args.days,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
