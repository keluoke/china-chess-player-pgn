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


def _validate_opening_snapshot(
    op: Any,
    now_dt: dt.datetime,
    *,
    expected_snapshot_id: str | None = None,
) -> tuple[bool, list[str], dt.datetime | None, list[str]]:
    """R46: Strictly validate opening snapshot — NEVER treat ``{}`` or invalid data as verified."""
    errors: list[str] = []
    if not isinstance(op, dict):
        return False, ["opening-snapshot-not-object"], None, []
    raw_ts = op.get("capturedAt")
    cap_dt = _parse_iso(raw_ts) if raw_ts else None
    if not raw_ts or cap_dt is None:
        errors.append("missing-or-invalid-capturedAt")
    elif cap_dt > now_dt:
        errors.append("capturedAt-in-future")
    raw_tids = op.get("poolPendingTids")
    if not isinstance(raw_tids, list):
        errors.append("missing-or-invalid-poolPendingTids")
        tids_list: list[str] = []
    else:
        tids_list = [str(t) for t in raw_tids]
        if len(tids_list) != len(set(tids_list)):
            errors.append("duplicate-poolPendingTids")
        if any(not t.strip() for t in tids_list):
            errors.append("blank-tid-in-poolPendingTids")
    if expected_snapshot_id:
        op_snap = op.get("liveSnapshotId") or op.get("snapshotId")
        if not op_snap or not str(op_snap).strip():
            errors.append("missing-snapshotId")
        elif str(op_snap).strip() != str(expected_snapshot_id).strip():
            errors.append(f"snapshot-mismatch:{op_snap}!={expected_snapshot_id}")
    return len(errors) == 0, errors, cap_dt, tids_list


def compute_throughput_baseline(
    *,
    maintenance_db: pathlib.Path,
    telemetry_db: pathlib.Path,
    pool_path: pathlib.Path,
    capture_state_path: pathlib.Path,
    outbox_dir: pathlib.Path,
    opening_snapshot_path: pathlib.Path | None = None,
    transition_log_path: pathlib.Path | None = None,
    expected_snapshot_id: str | None = None,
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

    # 4. Delivery & online-verified latency (exclude legacy RELEASE_BASE_CONFLICT!)
    delivered_by_day: Counter[str] = Counter()
    verified_by_day: Counter[str] = Counter()
    online_latencies_min: list[float] = []
    first_obs_to_online_hours: list[float] = []
    waiting_deliveries = 0
    excluded_conflict_deliveries: list[str] = []
    first_disc_by_tid = {
        str(k): _parse_iso(v.get("firstDiscoveredAt"))
        for k, v in pool.items()
        if isinstance(v, dict)
    }
    if outbox_dir.is_dir():
        for dp in outbox_dir.glob("*/delivery.json"):
            try:
                d = json.loads(dp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if d.get("lastError") == "RELEASE_BASE_CONFLICT":
                excluded_conflict_deliveries.append(str(d.get("runId") or dp.parent.name))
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
                    # Track firstObserved -> online when run result lists exact TNR(s)
                    run_res = dp.parent.parent.parent / "runs" / str(d.get("runId") or dp.parent.name) / "result.json"
                    if run_res.is_file():
                        try:
                            for tid in (json.loads(run_res.read_text(encoding="utf-8")).get("targets") or {}):
                                fd = first_disc_by_tid.get(str(tid))
                                if fd and checked >= fd:
                                    first_obs_to_online_hours.append((checked - fd).total_seconds() / 3600.0)
                        except (OSError, json.JSONDecodeError):
                            pass
            elif d.get("status") not in {"abandoned"}:
                waiting_deliveries += 1

    # 4b. Opening snapshot strict validation & independent transition-log conservation (R46)
    opening_info: dict[str, Any] = {"openingStatus": "unknown", "conserved": False, "reason": "no-opening-snapshot"}
    cur_pending_tids = {str(k) for k, v in pool.items() if isinstance(v, dict) and v.get("status") == "pending"}
    closing_pending = len(cur_pending_tids)
    if opening_snapshot_path and opening_snapshot_path.is_file():
        try:
            op = json.loads(opening_snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            op = None
            opening_info = {
                "openingStatus": "invalid",
                "conserved": False,
                "validationErrors": [f"unreadable-opening-json:{type(exc).__name__}"],
            }
        if op is not None:
            ok, errs, cap_dt, op_tids_list = _validate_opening_snapshot(
                op, now, expected_snapshot_id=expected_snapshot_id
            )
            if not ok:
                opening_info = {
                    "openingStatus": "invalid",
                    "conserved": False,
                    "validationErrors": errs,
                    "capturedAt": op.get("capturedAt") if isinstance(op, dict) else None,
                    "closingPending": closing_pending,
                }
            else:
                op_pending_tids = set(op_tids_list)
                set_entered = sorted(cur_pending_tids - op_pending_tids)
                set_removed = sorted(op_pending_tids - cur_pending_tids)
                if transition_log_path and transition_log_path.is_file():
                    raw_events: list[tuple[dt.datetime, int, int, dict[str, Any]]] = []
                    corrections_by_target: dict[str, dict[str, Any]] = {}
                    tx_errors: list[str] = []
                    tx_anomalies: list[str] = []
                    retained_checks = 0
                    applied_corrections: list[str] = []
                    valid_kinds = {
                        "first-eligible-entry",
                        "re-due",
                        "effective-completion",
                        "quarantined-or-removed",
                        "pool-retained-check",
                        "correction",
                    }
                    for lineno, line in enumerate(transition_log_path.read_text(encoding="utf-8").splitlines(), 1):
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            ev = json.loads(s)
                        except json.JSONDecodeError:
                            tx_errors.append(f"bad-jsonl-line:{lineno}")
                            continue
                        ev_ts = _parse_iso(ev.get("ts"))
                        if ev_ts is None:
                            tx_errors.append(f"invalid-ts-line:{lineno}")
                            continue
                        kind = str(ev.get("kind") or "").strip()
                        if kind not in valid_kinds:
                            tx_errors.append(f"unknown-kind:{kind}")
                            continue
                        if kind == "correction":
                            target_eid = str(ev.get("targetEventId") or "").strip()
                            corrected_kind = str(ev.get("correctedKind") or "").strip()
                            if not target_eid or corrected_kind not in valid_kinds:
                                tx_errors.append(f"invalid-correction-line:{lineno}")
                                continue
                            corrections_by_target[target_eid] = ev
                            continue
                        if (cap_dt and ev_ts < cap_dt) or ev_ts > now:
                            continue
                        tid_s = str(ev.get("tid") or "").strip()
                        if not tid_s:
                            tx_errors.append(f"missing-tid-line:{lineno}")
                            continue
                        raw_cycle = ev.get("cycle", 1)
                        try:
                            cycle_int = int(raw_cycle)
                        except (TypeError, ValueError):
                            cycle_int = 1
                        raw_events.append((ev_ts, cycle_int, lineno, ev))

                    # R54/R61: Sort chronologically by (ts, cycle, lineno), apply explicit
                    # auditable corrections without mutating source JSONL lines, deduplicate,
                    # and replay active-set state transitions step-by-step.
                    raw_events.sort(key=lambda item: (item[0], item[1], item[2]))
                    seen_event_ids: set[str] = set()
                    deduped_count = 0
                    active_set: set[str] = set(op_pending_tids)
                    first_entries = 0
                    re_dues = 0
                    completions = 0
                    removals = 0
                    by_task_type: Counter[str] = Counter()
                    by_trigger: Counter[str] = Counter()
                    for ev_ts, cycle_int, _lineno, ev in raw_events:
                        tid_s = str(ev.get("tid")).strip()
                        kind = str(ev.get("kind")).strip()
                        run_id_s = str(ev.get("runId") or "")
                        event_id = str(ev.get("eventId") or f"{tid_s}|{cycle_int}|{kind}|{run_id_s}|{ev_ts.isoformat()}")
                        if event_id in seen_event_ids:
                            deduped_count += 1
                            continue
                        seen_event_ids.add(event_id)
                        if event_id in corrections_by_target:
                            kind = str(corrections_by_target[event_id]["correctedKind"]).strip()
                            applied_corrections.append(event_id)
                        by_task_type[str(ev.get("taskType") or "unspecified")] += 1
                        by_trigger[str(ev.get("trigger") or "unspecified")] += 1
                        if kind == "pool-retained-check":
                            retained_checks += 1
                            continue
                        if kind == "first-eligible-entry":
                            if tid_s in active_set:
                                tx_anomalies.append(f"duplicate-active-entry:{tid_s}@cycle{cycle_int}")
                            else:
                                active_set.add(tid_s)
                                first_entries += 1
                        elif kind == "re-due":
                            if tid_s in active_set:
                                tx_anomalies.append(f"duplicate-active-redue:{tid_s}@cycle{cycle_int}")
                            else:
                                active_set.add(tid_s)
                                re_dues += 1
                        elif kind == "effective-completion":
                            if tid_s not in active_set:
                                tx_anomalies.append(f"exit-not-active-completion:{tid_s}@cycle{cycle_int}")
                            else:
                                active_set.remove(tid_s)
                                completions += 1
                        elif kind == "quarantined-or-removed":
                            if tid_s not in active_set:
                                tx_anomalies.append(f"exit-not-active-removed:{tid_s}@cycle{cycle_int}")
                            else:
                                active_set.remove(tid_s)
                                removals += 1

                    expected_closing = len(op_pending_tids) + first_entries + re_dues - completions - removals
                    unexplained_entered = sorted(cur_pending_tids - active_set)
                    unexplained_exited = sorted(active_set - cur_pending_tids)
                    unexplained_delta = closing_pending - expected_closing
                    conserved = (
                        (not tx_errors)
                        and (not tx_anomalies)
                        and len(active_set) == expected_closing == closing_pending
                        and not unexplained_entered
                        and not unexplained_exited
                    )
                    opening_info = {
                        "openingStatus": "verified",
                        "conservationBasis": "chronological-cycle-replay-verified",
                        "snapshotId": op.get("liveSnapshotId") or op.get("snapshotId"),
                        "capturedAt": op.get("capturedAt"),
                        "openingPending": len(op_pending_tids),
                        "firstEligibleEntry": first_entries,
                        "reDue": re_dues,
                        "effectiveCompletion": completions,
                        "removedOrExited": removals,
                        "poolRetainedChecks": retained_checks,
                        "appliedCorrections": applied_corrections,
                        "dedupedDuplicateEvents": deduped_count,
                        "expectedClosingPending": expected_closing,
                        "replayedActiveClosing": len(active_set),
                        "closingPending": closing_pending,
                        "unexplainedDelta": unexplained_delta,
                        "unexplainedEnteredTids": unexplained_entered[:20],
                        "unexplainedExitedTids": unexplained_exited[:20],
                        "transitionErrors": tx_errors,
                        "transitionAnomalies": tx_anomalies,
                        "byTaskType": dict(by_task_type),
                        "byTrigger": dict(by_trigger),
                        "conserved": conserved,
                    }
                else:
                    opening_info = {
                        "openingStatus": "verified-set-diff-only",
                        "conservationBasis": "snapshot-set-diff-no-transition-log",
                        "capturedAt": op.get("capturedAt"),
                        "openingPending": len(op_pending_tids),
                        "firstEligibleEntry": len(set_entered),
                        "reDue": None,
                        "effectiveCompletion": None,
                        "removedOrExited": len(set_removed),
                        "closingPending": closing_pending,
                        "conserved": (len(op_pending_tids) + len(set_entered) - len(set_removed)) == closing_pending,
                        "enteredTidsSample": set_entered[:20],
                        "removedTidsSample": set_removed[:20],
                    }

    # 4c. Historical formula error (control max(6, r*2+6) vs actual wire requests)
    formula_abs_errors: list[float] = []
    formula_pct_errors: list[float] = []
    for (_rid, tid), stats in event_wire_map.items():
        c = cap.get(tid, {})
        rds = int(c.get("rounds") or 0)
        if rds <= 0 or stats["wire"] <= 0:
            continue
        pred = float(max(6, rds * 2 + 6))
        actual = float(stats["wire"])
        formula_abs_errors.append(abs(actual - pred))
        formula_pct_errors.append(abs(actual - pred) / actual)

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

    # R40: Split manual vs scheduled launches and exclude telemetry gap from claiming drain proof.
    first_completions_in_win = sum(
        1 for c in cap.values()
        if isinstance(c, dict)
        and c.get("status") == "complete"
        and (dt_cap := _parse_iso(c.get("capturedAt"))) is not None
        and dt_cap.astimezone(ZONE).date() >= (now.date() - dt.timedelta(days=days - 1))
    )
    # R61: Never equate eventOk (which includes ongoing checks & retries) with true pool drain!
    if opening_info.get("openingStatus") == "verified" and opening_info.get("conserved"):
        true_net_drain: int | None = int(opening_info["openingPending"]) - int(opening_info["closingPending"])
        true_drain_basis = "verified-pool-conservation"
        drain_status = "draining" if true_net_drain > 0 else ("growing" if true_net_drain < 0 else "flat")
    else:
        true_net_drain = None
        true_drain_basis = "unknown-missing-verified-conservation"
        drain_status = "unknown"
    return {
        "schemaVersion": 2,
        "networkRequests": 0,
        "productionWrites": 0,
        "windowDays": days,
        "asOf": now.isoformat(),
        "openingConservation": opening_info,
        "excludedConflictDeliveries": sorted(excluded_conflict_deliveries),
        "stockSnapshot": {
            "poolPendingTotal": closing_pending,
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
            "eventOkRunsTotal": total_done_window,
            "effectivePoolCompletions": opening_info.get("effectiveCompletion") if opening_info.get("conserved") else None,
            "uniqueFirstCompletions": first_completions_in_win,
            "netDrainTotal": true_net_drain,
            "netDrainBasis": true_drain_basis,
            "drainStatus": drain_status,
            "drainEta": None if (true_net_drain is None or true_net_drain <= 0) else "requires-multi-day-telemetry",
            "telemetryCoverageNote": "Wire request telemetry begins 2026-12-30 evening; earlier days mark wire requests as incomplete/unknown.",
            "latencies": {
                "sourceUpdateToQueryable": {"status": "unknown", "reason": "source-update-timestamp-unavailable"},
                "firstObservedToOnlineHours": {
                    "median": _percentile(first_obs_to_online_hours, 0.5),
                    "p95": _percentile(first_obs_to_online_hours, 0.95),
                    "samples": len(first_obs_to_online_hours),
                },
                "deliveryToOnlineVerifiedMinutes": {
                    "median": _percentile(online_latencies_min, 0.5),
                    "p95": _percentile(online_latencies_min, 0.95),
                    "samples": len(online_latencies_min),
                    "excludedConflictCount": len(excluded_conflict_deliveries),
                },
            },
            "deliveryToOnlineMedianMinutes": _percentile(online_latencies_min, 0.5),
            "deliveryToOnlineP95Minutes": _percentile(online_latencies_min, 0.95),
            "latencyBasis": "delivery-createdAt-to-online-checkedAt (excludes RELEASE_BASE_CONFLICT)",
            "onlineLatencySamples": len(online_latencies_min),
        },
        "costEstimatorCheck": {
            "controlFormula": "max(6, rounds * 2 + 6)",
            "samples": len(formula_abs_errors),
            "maeWire": round(sum(formula_abs_errors) / len(formula_abs_errors), 2) if formula_abs_errors else None,
            "mape": round(sum(formula_pct_errors) / len(formula_pct_errors), 4) if formula_pct_errors else None,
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
    parser.add_argument("--opening-snapshot", type=pathlib.Path)
    parser.add_argument("--transition-log", type=pathlib.Path)
    parser.add_argument("--expected-snapshot-id", type=str, default=None)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    report = compute_throughput_baseline(
        maintenance_db=args.maintenance_db,
        telemetry_db=args.telemetry_db,
        pool_path=args.pool,
        capture_state_path=args.capture_state,
        outbox_dir=args.outbox,
        opening_snapshot_path=args.opening_snapshot,
        transition_log_path=args.transition_log,
        expected_snapshot_id=args.expected_snapshot_id,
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
