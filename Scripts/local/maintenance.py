"""Single local scheduler. All provider traffic goes through the collector."""
from collections import Counter
from datetime import datetime, timedelta
import fcntl
import csv
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")
ROOT = Path.home() / "Library/Application Support/ChinaChessPlayerPGN"
BASE = ROOT / "maintenance"
POOL = ROOT / "chess-results"
REPO = "keluoke/china-chess-player-pgn"
MASTER = "chess-association-master"
DEFAULT_PARSER_VERSION = "chess-results-v9"


def _load_parser_version():
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from sync_chess_results_event import PARSER_VERSION
        return PARSER_VERSION
    except Exception:
        return DEFAULT_PARSER_VERSION


def _has_stage(stage, run_id, target_id=""):
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from request_telemetry import has_stage_event
        return has_stage_event(run_id=run_id, stage=stage, target_id=target_id)
    except Exception:
        return False


def _record_stage(stage, status, **kwargs):
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from request_telemetry import record_stage_event
        record_stage_event(stage=stage, status=status, **kwargs)
    except Exception:
        pass


def read(path, default=None):
    if default is not None and not path.exists():
        return default
    return json.loads(path.read_bytes())


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def epoch(value):
    try:
        return datetime.fromisoformat(value).replace(tzinfo=ZONE).timestamp() if len(value) == 10 else datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError):
        return 0


def window(now, hours):
    options = [now.replace(hour=h, minute=0, second=0, microsecond=0) for h in hours]
    return int(max([t for t in options if t <= now] + [options[-1]-timedelta(days=1)]).timestamp())


def rank_players(people, history, candidates, now):
    latest = {}
    for c in candidates.values():
        for fid in c.get("fideIDs", []):
            latest[fid] = max(latest.get(fid, 0), epoch(c.get("date")))
    due = []
    for p in people:
        fid = p["fideID"]
        if p.get("federation") != "CHN" or not re.fullmatch(r"\d{5,10}", fid):
            continue
        state = history.get(fid, {})
        checked = epoch(state.get("checkedAt"))
        age = (now-latest.get(fid, 0))/86400
        days = 7 if age <= 30 else 30 if age <= 365 else 365 if p.get("inactive") else 180
        if state.get("error"):
            days = 1
        if checked + days*86400 <= now:
            due.append((0 if days == 7 else 1 if not p.get("inactive") else 2, checked, fid))
    return [x[-1] for x in sorted(due)]


def interval(age):
    if age < -7:
        return 72
    if age < -2:
        return 24
    if age < 0:
        return 6
    if age < 1:
        return 2
    for day in (3, 7):
        if age < day:
            return (day-age)*24
    return None


def github(*args):
    return subprocess.check_output(["gh", *args], timeout=60, env=dict(os.environ, HTTPS_PROXY="http://127.0.0.1:15236"))


def load_evidence_start_hints(ev_store_root, tids=None):
    """Read-only EvidenceStore scan for event start dates and observed rounds (R19)."""
    hints = {}
    root = Path(ev_store_root)
    idx = root / "index.sqlite"
    if not idx.is_file():
        return hints
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from evidence_store import EvidenceStore
        from sync_static_pgn import decode_response
        from sync_chess_results_event import extract_event_dates, parse_html
    except Exception:
        return hints
    store = EvidenceStore(root)
    kinds = ("live-t1-turdet", "tournament-details", "tournament-details-expanded", "r2-h07-art1", "live-t1-art1", "standings")
    placeholders = ",".join("?" for _ in kinds)
    conn = sqlite3.connect(str(idx))
    try:
        rows = conn.execute(
            f"SELECT target_id, page_kind, sha256, raw_bytes FROM records WHERE page_kind IN ({placeholders}) ORDER BY fetched_at ASC",
            kinds,
        ).fetchall()
    finally:
        conn.close()
    want = {str(t) for t in tids} if tids is not None else None
    for tid, _pk, sha, raw_len in rows:
        tid_s = str(tid or "")
        if not tid_s.isdigit() or (want is not None and tid_s not in want):
            continue
        try:
            body = decode_response(store.read_blob(sha, raw_len))
        except Exception:
            continue
        info = hints.setdefault(tid_s, {"dateBegin": None, "dateEnd": None, "observedRounds": 0})
        if not info["dateBegin"]:
            try:
                db, de = extract_event_dates(parse_html(body, f"https://chess-results.com/tnr{tid_s}.aspx?lan=1"))
                if db:
                    info["dateBegin"] = db
                if de and not info["dateEnd"]:
                    info["dateEnd"] = de
            except Exception:
                pass
        rd_match = re.search(r"(?:Rank after Round|Final Ranking after)\s*(\d+)", body, re.I)
        if rd_match:
            info["observedRounds"] = max(info["observedRounds"], int(rd_match.group(1)))
    return hints


def select_event_queue(
    pool_candidates,
    published,
    capture_state,
    suppressed,
    last_fn,
    now_ts,
    now_dt,
    quarantine_dir,
    *,
    deliveries=None,
    current_parser_version=None,
    published_meta=None,
    evidence_hints=None,
    replayable_tids=None,
    partial_tids=None,
    conflict_tids=None,
    parser_backfill_used_today=False,
    pgn_retry_starvation_hours=12.0,
):
    """Select due event targets with R19/R30/R31 ongoing, 4-bucket replay/backfill, and backoff guards."""
    parser_ver = current_parser_version or _load_parser_version()
    in_flight_run_ids = {
        d.get("runId")
        for d in (deliveries or [])
        if d.get("status") in {"pushed", "ingested-to-main", "indexes-rebuilt", "deployed"}
        and d.get("runId")
    }
    hints = evidence_hints or {}
    replayable = {str(t) for t in (replayable_tids or set())}
    partials = {str(t) for t in (partial_tids or set())}
    conflicts = {str(t) for t in (conflict_tids or set())}

    def isolated(tid):
        if tid in suppressed:
            return True
        state = capture_state.get(tid, {})
        return (state.get("status") == "quarantined" and
                (state.get("errorCode") != "EVENT_EMPTY" or now_ts - epoch(state.get("updatedAt")) < 604800))

    queue = []
    skipped = {
        "teamCapturedUnpublished": 0,
        "deliveredPendingSnapshot": 0,
        "publishedStable": 0,
        "unsupportedBlocked": 0,
        "retryBackoff": 0,
        "calendarConflicts": 0,
        "parserBackfillDeferred": 0,
        "conflictBlocked": 0,
        "reasons": {},
    }
    for tid, item in pool_candidates.items():
        if isolated(tid) or not tid.isdigit() or item.get("status") != "pending":
            continue
        is_master = item.get("masterDirectory") or re.search(r"棋协大师赛|CCA Master Tournament", item.get("eventName", ""), re.I)
        if not is_master and not item.get("fideIDs"):
            continue
        cap = capture_state.get(tid, {})
        hint = hints.get(tid, {})
        date = epoch(cap.get("dateEnd") or hint.get("dateEnd") or item.get("date")) or epoch(item.get("firstDiscoveredAt"))
        age = (now_ts - date) / 86400
        hours = interval(age)
        # R31: Ongoing active event (dateBegin <= now <= dateEnd) uses active 6h cadence,
        # keyed off lastSourceCheckAt (never cache-only no-ops).
        start_raw = cap.get("dateBegin") or hint.get("dateBegin") or ((published_meta or {}).get(tid) or {}).get("dateBegin") or item.get("dateBegin")
        start_ts = epoch(start_raw) if start_raw else 0
        is_active_ongoing = bool(start_ts and start_ts <= now_ts and age < 0)
        if is_active_ongoing:
            hours = 6
        started, result, detail = last_fn("event:" + tid)
        last_source_check_ts = epoch(cap.get("lastSourceCheckAt"))
        cap_updated_ts = epoch(cap.get("updatedAt"))
        recheck_req_ts = epoch(item.get("recheckRequestedAt"))
        recheck_requested = bool(
            item.get("recheckRequestedAt")
            and (
                (recheck_req_ts and recheck_req_ts > cap_updated_ts and recheck_req_ts > (started or 0))
                or (not recheck_req_ts and not cap_updated_ts)
            )
        )
        # R24: Honor capture-state nextRetryAt (unifies manual & scheduled backoff).
        next_retry_ts = epoch(cap.get("nextRetryAt"))
        if next_retry_ts and next_retry_ts > now_ts and not recheck_requested:
            skipped["retryBackoff"] += 1
            continue
        # R24: Structural/regression blocks stay parked under the same parserVersion
        # until parser changes or explicit recheck is requested.
        if (
            cap.get("status") == "unsupported"
            and cap.get("parserVersion") == parser_ver
            and not recheck_requested
        ):
            skipped["unsupportedBlocked"] += 1
            continue
        # R24: If a manual run completed cleanly after the last scheduled failure,
        # clear the stale failure cooldown for scheduling decisions.
        if cap.get("status") == "complete" and cap_updated_ts > (started or 0) and result == "failed":
            result = "ok"
            detail = ""
        parser_upgraded = bool(
            cap.get("status") == "complete"
            and cap.get("parserVersion")
            and cap.get("parserVersion") != parser_ver
        )
        pub_row = (published_meta or {}).get(tid) or {}
        pub_rounds = pub_row.get("rounds")
        item_rounds = item.get("rounds")
        re_ev = cap.get("roundEvidence") if isinstance(cap.get("roundEvidence"), dict) else {}
        round_gap = False
        paired_no_public_backoff = False
        # R37: Separate event-detail completeness from pending PGN supplement retry!
        pgn_retry_pending = bool(
            cap.get("errorCode") == "PGN_COLLECTION_INCOMPLETE"
            and tid in published
            and (not next_retry_ts or next_retry_ts <= now_ts)
            and (not started or now_ts - started >= 3600)
        )
        if pgn_retry_pending:
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                from fetch_event_pgn import pgn_source_eligibility
                if not pgn_source_eligibility(tid)["eligible"]:
                    pgn_retry_pending = False
            except Exception:
                pass
        if tid in published:
            try:
                round_gap = bool(pub_rounds and item_rounds and int(pub_rounds) < int(item_rounds))
            except (TypeError, ValueError):
                round_gap = False
            # R35: Back off 7 days on verified paired-no-public-results (e.g. 1501582 R7)
            # unless source signal / recheckRequestedAt changes.
            if round_gap and not recheck_requested:
                empty_rds = re_ev.get("emptyOrUnplayedRounds") or []
                ev_sha = ((re_ev.get("evidenceMeta") or {}).get("evidenceSha256"))
                try:
                    missing_range = range(int(pub_rounds) + 1, int(item_rounds) + 1)
                    if (
                        ev_sha
                        and empty_rds
                        and all(r in empty_rds for r in missing_range)
                        and not re_ev.get("probeErrors")
                        and last_source_check_ts
                        and (now_ts - last_source_check_ts) < 7 * 86400
                    ):
                        paired_no_public_backoff = True
                        round_gap = False
                except (TypeError, ValueError):
                    pass
            if not (hours is not None or recheck_requested or parser_upgraded or round_gap or pgn_retry_pending):
                if paired_no_public_backoff:
                    skipped["pairedNoPublicBackoff"] = skipped.get("pairedNoPublicBackoff", 0) + 1
                else:
                    skipped["publishedStable"] += 1
                continue
        if (
            cap.get("status") == "complete"
            and cap.get("format") == "team"
            and not parser_upgraded
            and hours is None
            and not recheck_requested
        ):
            skipped["teamCapturedUnpublished"] += 1
            continue
        cap_run_root = str(cap.get("runPrivateRoot") or "")
        cap_run_id = Path(cap_run_root).name if cap_run_root else ""
        if (
            cap.get("status") == "complete"
            and not parser_upgraded
            and hours is None
            and cap_run_id in in_flight_run_ids
            and not recheck_requested
        ):
            skipped["deliveredPendingSnapshot"] += 1
            continue
        if result == "ok" and hours is None and not parser_upgraded and not recheck_requested and not round_gap:
            continue
        if result == "failed":
            hours = 168 if detail == "EVENT_EMPTY" else 24
        # R31: For active ongoing events, measure cooldown from lastSourceCheckAt
        # (so cache-only no-ops do NOT suppress a real source check).
        effective_last = last_source_check_ts if (is_active_ongoing and last_source_check_ts) else started
        if is_active_ongoing and not last_source_check_ts and result == "ok":
            effective_last = 0
        bypass_cooldown = (
            (recheck_requested and (not started or started < recheck_req_ts))
            or (parser_upgraded and result == "ok")
            or pgn_retry_pending
        )
        if not bypass_cooldown and effective_last and now_ts - effective_last < (hours or 24) * 3600:
            continue
        if is_master and age < 1 and not 8 <= now_dt.hour < 22:
            continue
        # R19: Start-date & observed-round check for ongoing unfinished events.
        observed_rounds = int(cap.get("rounds") or 0) or int(hint.get("observedRounds") or 0)
        if start_ts and start_ts > now_ts:
            if observed_rounds > 0:
                skipped["calendarConflicts"] += 1
            continue
        started_already = (
            tid in published
            or (start_ts > 0 and start_ts <= now_ts)
            or (observed_rounds > 0)
        )
        if (quarantine_dir / tid).exists() or (age < 0 and not started_already):
            continue
        if not is_master and (age > 365 or not item.get("date")):
            continue
        # R30: 4-bucket routing for pure historical parser upgrades.
        pure_parser_upgrade = bool(
            parser_upgraded and tid in published and hours is None and not round_gap and not recheck_requested
        )
        if pure_parser_upgrade and tid in conflicts:
            skipped["conflictBlocked"] += 1
            continue
        if pure_parser_upgrade and tid not in replayable and parser_backfill_used_today:
            skipped["parserBackfillDeferred"] += 1
            continue
        if recheck_requested:
            reason = "recheck-requested"
        elif pgn_retry_pending:
            reason = "pgn-retry"
        elif round_gap:
            reason = "round-gap"
        elif pure_parser_upgrade:
            if tid in replayable:
                reason = "parser-upgrade-replay"
            elif tid in partials:
                reason = "parser-upgrade-partial"
            else:
                reason = "parser-upgrade-backfill"
        elif age < 0 and started_already:
            reason = "ongoing-started"
        else:
            reason = "ordinary-due"
        skipped["reasons"][tid] = reason
        # Lower rank = higher priority; R53 fixes priority inversion so active ongoing
        # 6h events (0.25) are NEVER starved by overdue pgn-retry (0.5).
        # Master stays 0, normal/fresh pgn-retry/recheck/round-gap stay 1, backfill stays 2.
        # All non-master tiers still share the single 2h ordinary cadence.
        if is_master:
            tier = 0
            sort_key = -date
        elif is_active_ongoing:
            tier = 0.25
            sort_key = float(last_source_check_ts) if last_source_check_ts else -1e18
        elif reason == "pgn-retry":
            ref_ts = next_retry_ts or cap_updated_ts or now_ts
            overdue_secs = max(0.0, float(now_ts - ref_ts))
            if overdue_secs >= float(pgn_retry_starvation_hours) * 3600.0:
                tier = 0.5
                sort_key = -overdue_secs
            else:
                tier = 1
                sort_key = -date
        elif reason in {"parser-upgrade-backfill", "parser-upgrade-partial"}:
            tier = 2
            sort_key = -date
        else:
            tier = 1
            sort_key = -date
        queue.append((tier, sort_key, tid))
    return queue, skipped


def reconcile_player_window_state(
    win_state,
    cur_player_win,
    candidate_players,
    db_runs_rows,
    runs_dir,
    max_per_window=25,
    player_history=None,
    evidence_db_path=None,
    cur_player_win_end=None,
):
    """R53: Reconstruct exact queried player IDs, frozen batch, and offsets for the active window.

    Uses real fields in priority order:
    1. Existing persisted ``window-state.json`` frozen ``batch`` & ``queriedPlayers``.
    2. ``runs/<run_id>/result.json`` (``queriedPlayers``, ``attemptedPlayers``, ``players``, ``targets``).
    3. ``runs/<run_id>/raw/chess-results/player-search/fide*.html.gz``.
    4. ``evidence-store/index.sqlite`` (``source_type='chess-results-player-search'``, ``page_kind='search-result'``, ``run_id``).
    5. ``player_history`` timestamps (``checkedAt``, ``lastCheckedAt``, ``lastAttemptedAt``, ``updatedAt``) inside ``>= cur_player_win``.

    If a run in the current window has NO recoverable per-player IDs (pruned dir +
    missing evidence), freezes an uncertain quota deduction instead of treating the
    missing evidence as a fresh 0/25 window. Guarantees ``queried + remaining <= max_per_window``.
    """
    pw = dict((win_state or {}).get("players") or {})
    if pw.get("window") != cur_player_win:
        if pw.get("window") and pw.get("completedOffsets") and len(pw.get("completedOffsets")) < 3:
            win_state["lastMissedPlayerWindow"] = {
                "window": pw.get("window"),
                "completedOffsets": list(pw.get("completedOffsets")),
            }
        pw = {
            "window": cur_player_win,
            "completedOffsets": [],
            "queriedPlayers": [],
            "batch": [],
            "uncertainQuotaUsed": 0,
        }
    queried = {str(p) for p in (pw.get("queriedPlayers") or []) if p}
    ev_conn = None
    if evidence_db_path and Path(evidence_db_path).is_file():
        try:
            ev_conn = sqlite3.connect(f"file:{evidence_db_path}?mode=ro", uri=True)
        except sqlite3.Error:
            ev_conn = None
    uncertain_quota = 0
    seen_run_ids = []
    try:
        for row in (db_runs_rows or []):
            if isinstance(row, (list, tuple)):
                rid = str(row[0] or "")
                row_res = str(row[1] or "") if len(row) > 1 else "ok"
                row_detail = str(row[2] or "") if len(row) > 2 else ""
            else:
                rid = str(row or "")
                row_res, row_detail = "ok", ""
            # Lock-busy deferred runs never consume window quota!
            if row_res == "deferred" or row_detail == "COLLECTOR_BUSY" or not rid:
                continue
            seen_run_ids.append(rid)
            run_found = set()
            rdir = Path(runs_dir) / rid
            res_path = rdir / "result.json"
            players_checked_hint = 0
            if res_path.is_file():
                try:
                    rj = json.loads(res_path.read_text(encoding="utf-8"))
                    players_checked_hint = int(rj.get("playersChecked") or 0) if str(rj.get("playersChecked") or "").isdigit() else 0
                    for key in ("queriedPlayers", "players", "targets"):
                        val = rj.get(key)
                        if isinstance(val, dict):
                            run_found.update(str(k) for k in val.keys() if k)
                        elif isinstance(val, list):
                            run_found.update(str(x) for x in val if x)
                    att = rj.get("attemptedPlayers")
                    if isinstance(att, list):
                        for item in att:
                            if isinstance(item, dict) and item.get("fideID"):
                                run_found.add(str(item["fideID"]))
                except (OSError, json.JSONDecodeError):
                    pass
            raw_dir = rdir / "raw" / "chess-results" / "player-search"
            if raw_dir.is_dir():
                for gp in raw_dir.glob("fide*.html.gz"):
                    m = re.match(r"fide(\d+)\.html\.gz$", gp.name)
                    if m:
                        run_found.add(m.group(1))
            if ev_conn is not None:
                try:
                    for (tid_val,) in ev_conn.execute(
                        "SELECT DISTINCT target_id FROM records "
                        "WHERE source_type='chess-results-player-search' AND page_kind='search-result' AND run_id=?",
                        (rid,),
                    ).fetchall():
                        if tid_val:
                            run_found.add(str(tid_val))
                except sqlite3.Error:
                    pass
            if run_found:
                queried.update(run_found)
                # R64: Partial evidence loss (e.g., playersChecked=10 but only 1 ID recovered)
                # must freeze the unaccounted quota so total queried + uncertain + remaining <= max_per_window.
                if players_checked_hint > len(run_found):
                    uncertain_quota += players_checked_hint - len(run_found)
            else:
                # Evidence missing for a real non-deferred run: freeze uncertain quota!
                uncertain_quota += players_checked_hint if players_checked_hint > 0 else 10
    finally:
        if ev_conn is not None:
            ev_conn.close()

    # R53: Incorporate real discovery-state ``checkedAt`` (plus legacy field names).
    for fid, info in (player_history or {}).items():
        if not isinstance(info, dict):
            continue
        ts_val = epoch(
            info.get("checkedAt")
            or info.get("lastCheckedAt")
            or info.get("lastAttemptedAt")
            or info.get("updatedAt")
        )
        if ts_val and ts_val >= cur_player_win and (cur_player_win_end is None or ts_val < cur_player_win_end):
            queried.add(str(fid))

    # Preserve frozen ordered batch; prepend already-queried IDs so ranking shifts
    # after checkedAt updates can NEVER expand total window queries past max_per_window.
    existing_batch = [str(p) for p in (pw.get("batch") or []) if p]
    remaining_budget = max(0, int(max_per_window) - len(queried) - int(uncertain_quota))
    if existing_batch:
        merged_batch = list(dict.fromkeys([*sorted(queried), *existing_batch]))
        # Keep queried + at most remaining_budget unqueried from existing frozen batch
        unqueried_keep = [p for p in merged_batch if p not in queried][:remaining_budget]
        batch_pool = [*sorted(queried), *unqueried_keep][:max_per_window]
    else:
        unqueried_new = [str(p) for p in candidate_players if str(p) not in queried][:remaining_budget]
        batch_pool = [*sorted(queried), *unqueried_new][:max_per_window]

    # When uncertain quota covers the remaining slots and queried is empty, cap offsets.
    pw["batch"] = batch_pool
    pw["queriedPlayers"] = sorted(queried)
    pw["uncertainQuotaUsed"] = int(uncertain_quota)
    pw["recoveredRunIds"] = seen_run_ids
    done_offsets = set()
    if len(queried) + uncertain_quota >= max_per_window:
        done_offsets = {0, 10, 20}
    else:
        # Derive completion strictly from exact slice membership (never count-only guesses).
        for offset in (0, 10, 20):
            slice_ids = [str(p) for p in batch_pool[offset:min(max_per_window, offset + 10)]]
            if not slice_ids or all(fid in queried for fid in slice_ids):
                done_offsets.add(offset)
    pw["completedOffsets"] = sorted(done_offsets)
    win_state["players"] = pw
    return win_state, pw


def tick(collector):
    now = datetime.now(ZONE)
    ts = int(now.timestamp())
    db = sqlite3.connect(BASE / "maintenance.sqlite")
    db.execute("CREATE TABLE IF NOT EXISTS runs(task, started, finished, result, run_id, detail)")
    db.execute("CREATE INDEX IF NOT EXISTS latest ON runs(task,started)")
    db.execute("UPDATE runs SET result='interrupted',finished=? WHERE finished IS NULL", (ts,))
    db.commit()

    def last(key):
        return db.execute("SELECT started,result,detail FROM runs WHERE task=? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone() or (0, "", "")

    def perform(key, action):
        row = db.execute("INSERT INTO runs(task,started,result) VALUES(?,?,'running')", (key, int(time.time()))).lastrowid
        db.commit()
        run_id = detail = ""
        try:
            if callable(action):
                action()
                result = "ok"
            else:
                # R38: Respect run_manager's real active.lock/ directory + owner.json PID protocol.
                # NEVER open a directory as a file (avoids IsADirectoryError!).
                active_lock = ROOT / "active.lock"
                if active_lock.is_dir():
                    owner = read(active_lock / "owner.json", {})
                    owner_pid = int(owner.get("pid") or 0) if str(owner.get("pid") or "").isdigit() else 0
                    alive = False
                    if owner_pid > 0:
                        try:
                            os.kill(owner_pid, 0)
                            alive = True
                        except ProcessLookupError:
                            alive = False
                        except PermissionError:
                            alive = True
                    if alive:
                        db.execute("UPDATE runs SET finished=?,result='deferred',run_id='',detail='COLLECTOR_BUSY' WHERE rowid=?",
                                   (int(time.time()), row))
                        db.commit()
                        return "deferred"
                elif active_lock.is_file():
                    try:
                        with active_lock.open("r+") as _lk:
                            fcntl.flock(_lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            fcntl.flock(_lk.fileno(), fcntl.LOCK_UN)
                    except (BlockingIOError, IsADirectoryError):
                        db.execute("UPDATE runs SET finished=?,result='deferred',run_id='',detail='COLLECTOR_BUSY' WHERE rowid=?",
                                   (int(time.time()), row))
                        db.commit()
                        return "deferred"
                pool_pending_before = set()
                if action[0] == "event-queue":
                    _pool_before = read(ROOT/"chess-results"/"event-discovery-pool.json", {}).get("candidates", {})
                    pool_pending_before = {
                        str(k) for k, v in _pool_before.items()
                        if isinstance(v, dict) and v.get("status") == "pending"
                    }
                before = read(ROOT/"current.json", {}).get("runId")
                rc = subprocess.run(["bash", "Scripts/local/refresh.sh", *action], cwd=collector, timeout=3600).returncode
                current = read(ROOT/"current.json")
                if before == current["runId"] or current["command"] != action[0]:
                    result, detail = "deferred", "COLLECTOR_BUSY"
                    db.execute("UPDATE runs SET finished=?,result=?,run_id='',detail=? WHERE rowid=?",
                               (int(time.time()), result, detail, row))
                    db.commit()
                    return "deferred"
                run_id = current["runId"]
                result = "ok" if rc == 0 and current["result"] == "ok" else "failed"
                detail = current.get("errorCode") or ""
                if action[0] == "event-queue":
                    target_id = action[2]
                    target = read(ROOT/"runs"/run_id/"result.json", {}).get("targets", {}).get(target_id, {})
                    cap_status = target.get("status") or ""
                    detail = target.get("errorCode") or cap_status or detail
                    fin_status = current.get("finalizationStatus") or (
                        "failed" if current.get("errorCode") == "FINAL_STATE_WRITE_FAILED" else "ok"
                    )
                    outbox_delivery = read(ROOT/"outbox"/run_id/"delivery.json", {})
                    if not _has_stage("capture", run_id, target_id):
                        _record_stage(
                            "capture",
                            cap_status or ("ok" if rc == 0 else "failed"),
                            run_id=run_id,
                            target_id=target_id,
                            error_code=target.get("errorCode") or "",
                        )
                    if outbox_delivery and not _has_stage("delivery", run_id):
                        _record_stage(
                            "delivery",
                            outbox_delivery.get("status") or "unknown",
                            run_id=run_id,
                            target_id=target_id,
                            error_code=outbox_delivery.get("lastError") or "",
                        )
                    if not _has_stage("finalization", run_id):
                        _record_stage(
                            "finalization",
                            fin_status,
                            run_id=run_id,
                            target_id=target_id,
                            error_code=current.get("errorCode") or "" if fin_status != "ok" else "",
                        )
                    # R61: Emit pool exit ONLY when tid actually exited event-discovery-pool pending set.
                    # If tid remains pending (e.g. ongoing event check or awaiting publish), record pool-retained-check.
                    if cap_status in {"complete", "quarantined"} and not action[3:] == ["--pgn-only"]:
                        _pool_after = read(ROOT/"chess-results"/"event-discovery-pool.json", {}).get("candidates", {})
                        pool_pending_after = {
                            str(k) for k, v in _pool_after.items()
                            if isinstance(v, dict) and v.get("status") == "pending"
                        }
                        tid_s = str(target_id)
                        was_pending = tid_s in pool_pending_before
                        still_pending = tid_s in pool_pending_after
                        if was_pending and not still_pending:
                            tx_kind = "effective-completion" if cap_status == "complete" else "quarantined-or-removed"
                            from_state, to_state = "pending", cap_status
                        else:
                            tx_kind = "pool-retained-check"
                            from_state = "pending" if was_pending else "absent"
                            to_state = "pending" if still_pending else cap_status
                        tx_path = BASE / "backlog-transitions.jsonl"
                        try:
                            with tx_path.open("a", encoding="utf-8") as fh:
                                fh.write(json.dumps({
                                    "ts": datetime.now(ZONE).replace(microsecond=0).isoformat(),
                                    "tid": tid_s,
                                    "kind": tx_kind,
                                    "cycle": 1,
                                    "eventId": f"maint:{run_id}:{tid_s}:{tx_kind}",
                                    "runId": run_id,
                                    "taskType": "scheduled-event",
                                    "trigger": "scheduled",
                                    "fromState": from_state,
                                    "toState": to_state,
                                    "reason": target.get("errorCode") or cap_status,
                                }, ensure_ascii=False) + "\n")
                            os.chmod(tx_path, 0o600)
                        except OSError:
                            pass
        except Exception as exc:
            result, detail = "failed", type(exc).__name__
        db.execute("UPDATE runs SET finished=?,result=?,run_id=?,detail=? WHERE rowid=?",
                   (int(time.time()), result, run_id, detail, row))
        db.commit()
        return result == "ok"

    if ts-last("heartbeat")[0] >= 6*3600 or last("heartbeat")[1] != "ok":
        perform("heartbeat", lambda: github("variable","set","COLLECTOR_HEARTBEAT","--body",str(ts),"-R",REPO))

    def observe():
        data = json.loads(subprocess.check_output(["curl","-fsSL","--max-time","40",
                          "https://db.chessdiff.com/data/snapshot.json"]))
        sid = data["snapshotId"]
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]+", sid):
            raise ValueError("invalid snapshot")
        github("variable","set","COLLECTOR_VERIFIED_SNAPSHOT","--body",f"{ts}/{sid}","-R",REPO)
        save(BASE/"production.json", {"snapshotId":sid,"observed":ts})

    if ts-last("production")[0] >= 3600 or last("production")[1] != "ok":
        perform("production", observe)

    def sync():
        # Read only the public projections. Never pull or rebase the collector.
        data = {}
        for key, path in (("people","registry/players"),("events","index/public-events")):
            data[key] = json.loads(subprocess.check_output(["curl","--fail","--silent","--show-error","--max-time","90",
                "https://db.chessdiff.com/data/"+path+".json"]))
        if len(data["people"]) < 12000 or len(data["events"]["events"]) < 352:
            raise ValueError("incomplete projection")
        save(BASE/"inputs.json", data)

    if read(BASE/"production.json", {}).get("snapshotId") != read(BASE/"inputs.json", {}).get("events", {}).get("snapshotId") or ts-last("inputs")[0] >= 21600 or last("inputs")[1] != "ok":
        perform("inputs", sync)
    inputs = read(BASE/"inputs.json")
    events = inputs["events"]["events"]
    master = [e for e in events if e.get("series") == MASTER]
    published = {str(e.get("tournamentID")) for e in events if e.get("detailStatus") == "published"}
    gaps = [e for e in master if e.get("detailStatus") != "published"]
    save(BASE/"review.json", [{"id": e["id"], "name": e["displayName"], "tnr":e.get("tournamentID"),
        "action":"check-source" if e.get("tournamentID") else "needs-verified-source-link"} for e in gaps])
    deliveries = [read(p) for p in (ROOT/"outbox").glob("*/delivery.json")]
    pending = [d for d in deliveries if d["status"] not in ("abandoned","online-verified") and not d.get("lastError") == "RELEASE_BASE_CONFLICT"]
    if any(d["status"] == "pending" for d in pending):
        perform("publish", ["publish"])
    elif pending and ts-last("receipts")[0] >= (900 if any(ts-epoch(d["createdAt"])<86400 for d in pending) else 21600):
        perform("receipts", ["receipts"])
    if last("directory")[0] < window(now, [8,20]):
        perform("directory", ["discover-events","--","--master-directory"])

    def pool():
        return read(POOL/"event-discovery-pool.json", {}).get("candidates", {})

    history = read(POOL/"player-event-discovery-state.json", {}).get("players", {})
    players = rank_players(inputs["people"], history, pool(), ts)
    cur_player_win = window(now, [7, 12, 18, 23])
    win_state_path = BASE / "window-state.json"
    win_state = read(win_state_path, {})
    ok_runs_in_win = db.execute(
        "SELECT run_id, result, detail FROM runs "
        "WHERE task='players' AND started>=? AND result!='deferred' AND run_id!='' "
        "ORDER BY started ASC",
        (int(cur_player_win),),
    ).fetchall()
    win_state, pw = reconcile_player_window_state(
        win_state,
        cur_player_win,
        players,
        ok_runs_in_win,
        ROOT / "runs",
        max_per_window=25,
        player_history=history,
        evidence_db_path=ROOT / "evidence-store" / "index.sqlite",
    )
    save(win_state_path, win_state)
    lock_busy_deferred = 0
    if players and len(pw.get("completedOffsets") or []) < 3:
        batch_pool = pw.get("batch") or players[:25]
        already_queried = {str(p) for p in (pw.get("queriedPlayers") or [])}
        for offset in (0, 10, 20):
            if offset in (pw.get("completedOffsets") or []):
                continue
            batch = [p for p in batch_pool[offset:min(25, offset + 10)] if str(p) not in already_queried]
            if not batch:
                pw.setdefault("completedOffsets", []).append(offset)
                pw["completedOffsets"] = sorted(set(pw["completedOffsets"]))
                win_state["players"] = pw
                save(win_state_path, win_state)
                continue
            outcome = perform("players", ["discover-events", "--", *batch])
            if outcome == "deferred":
                lock_busy_deferred += 1
                break
            if not outcome:
                break
            already_queried.update(str(p) for p in batch)
            pw["queriedPlayers"] = sorted(already_queried)
            pw.setdefault("completedOffsets", []).append(offset)
            pw["completedOffsets"] = sorted(set(pw["completedOffsets"]))
            win_state["players"] = pw
            save(win_state_path, win_state)
    capture = read(POOL/"capture-state.json", {}).get("events", {})
    with (collector / "data/community/tournament-target-overrides.csv").open(encoding="utf-8-sig") as stream:
        suppressed = {row["tournament_id"] for row in csv.DictReader(stream)
                      if row["action"] in {"exclude", "aggregate", "duplicate"}}

    def isolated(tid):
        if tid in suppressed:
            return True
        state = capture.get(tid, {})
        return (state.get("status") == "quarantined" and
                (state.get("errorCode") != "EVENT_EMPTY" or ts-epoch(state.get("updatedAt")) < 604800))

    published_meta = {
        str(e.get("tournamentID")): e
        for e in events
        if e.get("detailStatus") == "published" and e.get("tournamentID")
    }
    evidence_hints = load_evidence_start_hints(ROOT / "evidence-store", pool().keys())
    replayable_tids = set()
    partial_tids = set()
    conflict_tids = set()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import audit_parser_replay
        replay_inv = audit_parser_replay.inventory(
            public_events=events,
            pool_candidates=pool(),
            capture_state=capture,
            runs_dir=ROOT / "runs",
            ev_root=ROOT / "evidence-store",
            current_parser_version=_load_parser_version(),
        )
        for row in replay_inv.get("items", []):
            t_id = str(row["tournamentID"])
            cls = row.get("classification")
            if cls == "complete-replayable":
                replayable_tids.add(t_id)
            elif cls == "partial-pages":
                partial_tids.add(t_id)
            elif cls == "conflict-or-corrupt":
                conflict_tids.add(t_id)
    except Exception:
        replayable_tids, partial_tids, conflict_tids = set(), set(), set()
    parser_backfill_used_today = last("parser-backfill")[0] >= window(now, [0])
    queue, queue_skipped = select_event_queue(
        pool(),
        published,
        capture,
        suppressed,
        last,
        ts,
        now,
        BASE/"quarantine",
        deliveries=deliveries,
        published_meta=published_meta,
        evidence_hints=evidence_hints,
        replayable_tids=replayable_tids,
        partial_tids=partial_tids,
        conflict_tids=conflict_tids,
        parser_backfill_used_today=parser_backfill_used_today,
    )
    selected_tid = None
    selected_reason = None
    if queue and (min(queue)[0] == 0 or ts-last("ordinary")[0] >= 7200):
        priority, _, tid = min(queue)
        selected_tid = tid
        reason = (queue_skipped.get("reasons") or {}).get(tid, "ordinary-due")
        selected_reason = reason
        if reason == "parser-upgrade-replay":
            event_cmd = ["event-queue", "--", tid, "--replay"]
        elif reason in {"parser-upgrade-partial", "parser-upgrade-backfill"}:
            event_cmd = ["event-queue", "--", tid, "--parser-backfill"]
        elif reason == "pgn-retry":
            event_cmd = ["event-queue", "--", tid, "--pgn-only"]
        else:
            event_cmd = ["event-queue", "--", tid]
            # R31: Ongoing-started due targets get --check-updates even before first publish.
            if reason == "ongoing-started" or (
                tid in published and reason in {"round-gap", "recheck-requested", "ordinary-due"}
            ):
                event_cmd.append("--check-updates")
        ev_outcome = perform("event:"+tid, event_cmd)
        if ev_outcome == "deferred":
            lock_busy_deferred += 1
        else:
            if priority == 2:
                perform("parser-backfill", lambda: None)
            if priority and reason != "parser-upgrade-replay":
                perform("ordinary", lambda: None)
    if (now.hour,now.minute) >= (1,30) and last("history")[0] < window(now,[1]):
        perform("history", lambda: None)
        for e in [e for e in gaps if e.get("tournamentID")][:5]:
            tid = str(e["tournamentID"])
            if not tid.isdigit() or isolated(tid):
                continue
            key = "history:"+tid
            when, result, detail = last(key)
            if result != "ok" and ts-when >= (7 if detail=="EVENT_EMPTY" else 1)*86400:
                perform(key, ["event-queue","--",tid,"--force-source","--overwrite"])
    evidence_cleanup = None
    if (now.hour, now.minute) >= (1, 30) and last("evidence-cleanup")[0] < window(now, [1]):
        def _cleanup_evidence():
            nonlocal evidence_cleanup
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from evidence_store import EvidenceStore
            evidence_cleanup = EvidenceStore().cleanup_expired(dry_run=False)
        perform("evidence-cleanup", _cleanup_evidence)
    deliveries = [read(p) for p in (ROOT/"outbox").glob("*/delivery.json")]
    capture = read(POOL/"capture-state.json", {}).get("events", {})
    check = read(BASE/"review.json")
    for item in check:
        state = capture.get(str(item["tnr"]), {})
        if state:
            item.update(sourceStatus=state.get("status"), reason=state.get("errorCode"),
                        nextRetryAt=state.get("nextRetryAt"), checked=state.get("updatedAt"))
    save(BASE/"review.json",check)
    latest = db.execute("SELECT task,result,detail,run_id,started FROM runs WHERE rowid IN (SELECT max(rowid) FROM runs GROUP BY task)").fetchall()
    input_snap = inputs["events"].get("snapshotId")
    live_snap = read(BASE/"production.json", {}).get("snapshotId")
    inputs_stale = bool(live_snap and input_snap and live_snap != input_snap)
    status = dict(checkedAt=ts, snapshot=input_snap, inputSnapshotId=input_snap,
        liveSnapshotId=live_snap, inputsStale=inputs_stale,
        inputsSyncedAt=last("inputs")[0] or None, playerQueue=len(players),
        eventsDue=len(queue), teamCapturedUnpublished=queue_skipped["teamCapturedUnpublished"],
        deliveredPendingSnapshot=queue_skipped["deliveredPendingSnapshot"],
        publishedStable=queue_skipped["publishedStable"],
        unsupportedBlocked=queue_skipped.get("unsupportedBlocked", 0),
        retryBackoff=queue_skipped.get("retryBackoff", 0),
        calendarConflicts=queue_skipped.get("calendarConflicts", 0),
        parserBackfillDeferred=queue_skipped.get("parserBackfillDeferred", 0),
        conflictBlocked=queue_skipped.get("conflictBlocked", 0),
        lockBusyDeferred=lock_busy_deferred,
        selectedTarget=selected_tid,
        selectedReason=selected_reason,
        masterGroups=len(master), masterGaps=len(gaps), needsSource=sum(not e.get("tournamentID") for e in gaps),
        delivery=Counter(d["status"] for d in deliveries), tasks=latest)
    if evidence_cleanup is not None:
        status["evidenceCleanup"] = evidence_cleanup
    save(BASE/"status.json",status)
    save(BASE/"reports"/(str(now.date())+".json"),status)
    db.close()


if __name__ == "__main__":
    os.umask(0o077)
    BASE.mkdir(exist_ok=True, parents=True)
    (BASE/"reports").mkdir(exist_ok=True)
    with (BASE/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        tick(Path(sys.argv[1]))
