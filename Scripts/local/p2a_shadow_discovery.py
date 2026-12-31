#!/usr/bin/env python3
"""P2A-1 offline shadow discovery pipeline (R25 + R26 hardened, zero network, zero prod writes).

Reads frozen EvidenceStore discovery blobs, builds unified & deduplicated
candidate records, identifies aggregate rosters with year/gender/level checks
(Daqing 1517116, Ji'an 1503822), separates playerFederation vs eventFederation
vs eventCountry, counts all 935 participation rows (chn-7d + chn-overseas-30d),
splits single-player tail by year window, calibrates empirical request costs
from telemetry.sqlite, and simulates capacity scenarios with cannot-drain flags.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import pathlib
import re
import sqlite3
import sys
from collections import Counter
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from evidence_store import EvidenceStore  # noqa: E402
from source_policy import local_state_root  # noqa: E402
from sync_static_pgn import decode_response  # noqa: E402

FROZEN_SOURCES: list[tuple[str, str, str, str]] = [
    ("fed-chn", "fed-chn", "9d75efccf0ecb204be9953f65a0d0c7a1c53861a44a102ec575f752c99f24198", "CHN directory snapshot"),
    ("chn-30d-fixed", "chn-30d-fixed", "f47dc79cedb60e24771b981f6171582b4a55788fa02d1be83987a5e83600f03e", "TurnierSuche CHN 30d"),
    ("chn-7d", "chn-7d", "f00c1ebf83a10ed7387e8ebf1b89811c3786b804f8c986ac1cbb3d1aed283cce", "SpielerSuche CHN 7d"),
    ("chn-overseas-30d", "chn-overseas-30d", "d0c566c1c35100ec2982b1cadbf8927ba655913135e843ad05a45bfe511c522a", "SpielerSuche CHN overseas 30d"),
    ("r2-keyword", "r2-keyword", "95e2851681e10c23cbf851735a640598c8986808d2f6d129c1b119abc75b3c30", "TurnierSuche keyword 棋协大师赛 180d"),
    ("r2-chn-pgn-filter", "r2-chn-pgn-filter", "8e7ca92f299c19862e540aeb6e5c131f95e4a9e38a58fc4e8dd669b08ea07671", "TurnierSuche CHN PGN filter 90d"),
]

MASTER_RE = re.compile(r"棋协大师赛|\bCCA\s+Master\s+(?:Tournament|Championship)\b", re.I)
AGGREGATE_RE = re.compile(r"全部名单|all\s+players|combined\s+list|总名单", re.I)
# R25: Remove bare "intern" substring that misclassified "International" (e.g. 1539817)!
SCHOOL_RE = re.compile(
    r"\bschool\b|\bclassroom\b|\bprimary\b|\bkindergarten\b|\binternat\b|"
    r"小学|中学|幼儿园|校区|班级|校园|年级|校内赛",
    re.I,
)
LEVEL_RE = re.compile(r"棋士|等级赛|定级|升级|级位|rating\s+tournament|qishi", re.I)
TEAM_RE = re.compile(r"\bteam\b|团体|联赛|league|olympiad|championships?\s*-\s*team", re.I)
YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
FIDE_IN_CELL_RE = re.compile(r"^\d{5,10}$")


def file_sha256(path: pathlib.Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_text(raw: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def _extract_year(text: str) -> str:
    m = YEAR_RE.search(text or "")
    return m.group(1) if m else ""


def _extract_gender(text: str) -> str:
    t = text or ""
    if "女子" in t or re.search(r"\b(?:women|girls?|female)\b", t, re.I):
        return "F"
    if "男子" in t or re.search(r"\b(?:men|boys?|male)\b", t, re.I):
        return "M"
    return "unknown"


def extract_participation_stats(html_text: str, source_name: str) -> dict[str, Any]:
    """Count anonymized participation rows & header-verified FideID coverage (R29)."""
    from crawl_player_events import parse_spieler_suche_table
    rows = parse_spieler_suche_table(html_text, "https://chess-results.com/SpielerSuche.aspx")
    total_rows = len(rows)
    tnrs = {r["tnrid"] for r in rows if r.get("tnrid")}
    rows_with_fide = sum(1 for r in rows if r.get("fide_id_status") == "parsed" and r.get("fide_id_seen"))
    rows_zero_or_empty = sum(1 for r in rows if r.get("fide_id_status") == "zero-or-empty")
    rows_col_missing = sum(1 for r in rows if r.get("fide_id_status") == "column-missing")
    rows_col_conflict = sum(1 for r in rows if r.get("fide_id_status") == "column-conflict")
    # Also compute legacy cell-scan count purely for transparent delta audit vs R29
    legacy_with_fide = 0
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html_text, re.I | re.S):
        m = re.search(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>', tr, re.I | re.S)
        if not m:
            continue
        tid = m.group(1)
        cells = [_clean_text(c) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.I | re.S)]
        if any(FIDE_IN_CELL_RE.fullmatch(c) and c != tid for c in cells):
            legacy_with_fide += 1
    return {
        "source": source_name,
        "participationRows": total_rows,
        "uniqueTnr": len(tnrs),
        "rowsWithFideId": rows_with_fide,
        "rowsWithoutFideId": max(0, total_rows - rows_with_fide),
        "rowsZeroOrEmpty": rows_zero_or_empty,
        "rowsColumnMissing": rows_col_missing,
        "rowsColumnConflict": rows_col_conflict,
        "legacyScanOvercount": max(0, legacy_with_fide - rows_with_fide),
    }


def extract_rows_from_html(html_text: str, source_name: str) -> dict[str, dict[str, Any]]:
    """Extract TNR metadata rows separating playerFederation vs eventFederation (R25/R39).

    For player-search pages (``chn-7d``, ``chn-overseas-30d``), ``hasFideIdHint``
    STRICTLY uses ``crawl_player_events.parse_spieler_suche_table()`` header-based
    ``FideID`` resolution rather than scanning arbitrary numeric cells.
    """
    out: dict[str, dict[str, Any]] = {}
    is_player_search = source_name in {"chn-7d", "chn-overseas-30d"}
    is_domestic_search = source_name in {"fed-chn", "chn-30d-fixed", "r2-keyword", "r2-chn-pgn-filter"}

    # R39: Authoritative header-driven FideID set for player-search tables.
    header_fide_tnrs: set[str] = set()
    if is_player_search:
        try:
            sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
            import crawl_player_events as cpe
            for pr in cpe.parse_spieler_suche_table(html_text, "https://s3.chess-results.com/SpielerSuche.aspx?lan=1"):
                p_tid = re.sub(r"\D", "", str(pr.get("tnrid") or ""))
                p_fid = re.sub(r"\D", "", str(pr.get("fide_id_seen") or pr.get("fide_id") or ""))
                if p_tid and p_fid and p_fid != "0" and pr.get("fide_id_status") == "parsed":
                    header_fide_tnrs.add(p_tid)
        except Exception:
            header_fide_tnrs = set()

    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html_text, re.I | re.S):
        m = re.search(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>(.*?)</a>', tr, re.I | re.S)
        if not m:
            continue
        tid, raw_label = m.group(1), m.group(2)
        title = _clean_text(raw_label)
        cells = [_clean_text(c) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.I | re.S)]
        row_text = " ".join(cells)
        fed_match = re.search(
            r"\b(CHN|HKG|MAC|TPE|SGP|MAS|USA|ESP|SWE|JPN|KOR|THA|VIE|INA|IND|AUS|CAN|GBR|GER|FRA|ITA|RUS|NED|HUN|POL)\b",
            row_text,
        )
        fed_tok = fed_match.group(1) if fed_match else ""
        date_match = re.search(r"(\d{4}[./-]\d{2}[./-]\d{2})", row_text)
        legacy_hint = any(FIDE_IN_CELL_RE.fullmatch(c) and c != tid for c in cells)
        has_fide_id = (tid in header_fide_tnrs) if is_player_search else legacy_hint
        date_val = date_match.group(1).replace("/", "-").replace(".", "-") if date_match else ""
        if is_player_search:
            player_fed = "CHN"
            event_fed = "unknown" if source_name == "chn-overseas-30d" else (fed_tok if fed_tok == "CHN" else "unknown")
            event_country = "unknown"
            disc_scope = "overseas-player-search" if source_name == "chn-overseas-30d" else "domestic-player-search"
        else:
            player_fed = ""
            event_fed = fed_tok or ("CHN" if is_domestic_search else "unknown")
            event_country = "CHN" if (is_domestic_search and event_fed == "CHN") else "unknown"
            disc_scope = "domestic-tournament-search"

        existing = out.get(tid)
        if existing is None:
            out[tid] = {
                "tnr": tid,
                "title": title[:160],
                "playerFederation": player_fed,
                "eventFederation": event_fed,
                "eventCountry": event_country,
                "discoveryScope": disc_scope,
                "date": date_val,
                "hasFideIdHint": has_fide_id,
                "legacyHasFideIdHint": legacy_hint,
                "hitCount": 1,
                "hasPgnSignal": source_name == "r2-chn-pgn-filter",
            }
        else:
            existing["hitCount"] += 1
            if not existing["title"] and title:
                existing["title"] = title[:160]
            if not existing["date"] and date_val:
                existing["date"] = date_val
            existing["hasFideIdHint"] = existing["hasFideIdHint"] or has_fide_id
            existing["legacyHasFideIdHint"] = existing["legacyHasFideIdHint"] or legacy_hint
    for tid, raw_label in re.findall(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>(.*?)</a>', html_text, re.I | re.S):
        if tid not in out:
            out[tid] = {
                "tnr": tid,
                "title": _clean_text(raw_label)[:160],
                "playerFederation": "CHN" if is_player_search else "",
                "eventFederation": "CHN" if is_domestic_search else "unknown",
                "eventCountry": "CHN" if is_domestic_search else "unknown",
                "discoveryScope": "overseas-player-search" if source_name == "chn-overseas-30d" else "domestic-tournament-search",
                "date": "",
                "hasFideIdHint": False,
                "hitCount": 1,
                "hasPgnSignal": source_name == "r2-chn-pgn-filter",
            }
    return out


def match_aggregate_related_groups(
    title: str,
    agg_date: str,
    public_events: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Match aggregate-roster groups by station, year/edition, gender, and level (R25).

    Returns ``(confirmed_sibling_hints, excluded_candidates_info)``.
    Specifically prevents matching 2024/2025 editions or opposite-gender groups
    (e.g. Daqing 1517116 -> [1517112, 1517114] excluding 1002736/1517115;
     Ji'an 1503822 -> [1503823, 1503824] excluding 1233137/1233139/1503825).
    """
    station = re.search(r"[（(]([^）)]+站)[）)]", title)
    if not station:
        return [], []
    st_token = station.group(1)
    agg_year = _extract_year(title) or _extract_year(agg_date)
    agg_gender = _extract_gender(title)
    agg_level = "一级棋士" if "一级棋士" in title else ("候补棋协大师" if "候补棋协大师" in title else "")

    matched: list[str] = []
    excluded: list[str] = []
    for e in public_events:
        name = str(e.get("displayName") or e.get("eventName") or "")
        tid = str(e.get("tournamentID") or "")
        if not tid or st_token not in name:
            continue
        if agg_level and agg_level not in name:
            continue
        ev_year = _extract_year(name) or _extract_year(str(e.get("dateEnd") or e.get("dateBegin") or e.get("date") or ""))
        ev_gender = _extract_gender(name)
        reasons = []
        if agg_year and ev_year and ev_year != agg_year:
            reasons.append(f"year:{ev_year}!={agg_year}")
        if agg_gender != "unknown" and ev_gender != "unknown" and ev_gender != agg_gender:
            reasons.append(f"gender:{ev_gender}!={agg_gender}")
        if reasons:
            excluded.append(f"{tid}({','.join(reasons)})")
        else:
            matched.append(tid)
    return sorted(set(matched)), sorted(set(excluded))


def classify_candidate(
    title: str,
    discovery_scope: str,
    event_fed: str,
    sources: list[str],
    public_events: list[dict[str, Any]],
    date: str = "",
) -> tuple[str, list[str], list[str], list[str]]:
    """Classify candidate TNR with fixed SCHOOL_RE, gender/year aggregate matching, and scope check."""
    flags: list[str] = []
    related_groups: list[str] = []
    excluded_related: list[str] = []
    if AGGREGATE_RE.search(title):
        related_groups, excluded_related = match_aggregate_related_groups(title, date, public_events)
        flags.append("aggregate-roster-check")
        return "aggregate-roster", flags, related_groups, excluded_related
    if MASTER_RE.search(title):
        flags.append("master-series")
        return "master", flags, related_groups, excluded_related
    if TEAM_RE.search(title):
        flags.append("team-d7-closed")
        return "team", flags, related_groups, excluded_related
    if SCHOOL_RE.search(title):
        flags.append("school-or-class-low-signal")
        return "school/class", flags, related_groups, excluded_related
    if discovery_scope == "overseas-player-search" or ("chn-overseas-30d" in sources and event_fed != "CHN"):
        flags.append("overseas-chinese")
        return "overseas", flags, related_groups, excluded_related
    if LEVEL_RE.search(title):
        flags.append("level-tournament")
        return "level/qishi", flags, related_groups, excluded_related
    return "other", flags, related_groups, excluded_related


def score_candidate(cand: dict[str, Any], *, calibrated_cost: float = 26.6) -> tuple[float, list[str]]:
    """Value ranking reflecting coverage gap, signal quality, and empirical request cost (R26)."""
    if cand["excludedReason"]:
        return -1.0, [cand["excludedReason"]]
    score = 0.0
    reasons: list[str] = []
    cat = cand["category"]
    if cat == "master":
        score += 100.0
        reasons.append("master-priority(+100)")
    elif cat == "overseas":
        score += 55.0
        reasons.append("overseas-coverage(+55)")
    elif cat == "other":
        score += 40.0
        reasons.append("standard-candidate(+40)")
    elif cat == "level/qishi":
        score += 25.0
        reasons.append("level-qishi(+25)")
    elif cat == "team":
        score += 5.0
        reasons.append("team-d7-closed(+5)")
    elif cat == "school/class":
        score += 8.0
        reasons.append("school-low-priority(+8)")
    if cand["hasPgnSignal"]:
        score += 35.0
        reasons.append("pgn-signal(+35)")
    if cand["hasFideIdHint"]:
        score += 15.0
        reasons.append("fide-id-evidence(+15)")
    if len(cand["sources"]) > 1:
        bonus = min(20.0, 8.0 * (len(cand["sources"]) - 1))
        score += bonus
        reasons.append(f"multi-source(+{int(bonus)})")
    est_reqs = round(calibrated_cost if cand["hasPgnSignal"] else max(10.0, calibrated_cost - 2.0), 1)
    cand["estimatedDetailRequests"] = est_reqs
    cand["valuePerRequest"] = round(score / est_reqs, 2) if est_reqs > 0 else 0.0
    reasons.append(f"est-cost({est_reqs}req)")
    return round(score, 2), reasons


def calibrate_empirical_cost(
    telemetry_db: pathlib.Path | None = None,
    *,
    min_id: int = 196,
    max_id: int | None = None,
) -> dict[str, Any]:
    """Compute real wire-request & error distributions from telemetry.sqlite (R32).

    Fixes the SQL OR precedence bug that previously let early PGN rows bypass
    ``id >= min_id``, and reports all-source wire costs separately with zero
    silent omissions. Historical 5/8-event benchmark numbers are kept only under
    ``historicalReference``.
    """
    result: dict[str, Any] = {
        "minHttpId": min_id,
        "maxHttpId": max_id,
        "historicalReference": {
            "priorFixedEstimate5Events": 58,
            "actual5RepairedEvents": 133,
            "ratio5Events": round(133 / 58.0, 2),
            "actual3UnresolvedEvents": 38,
            "actual8EventsTotal": 171,
            "warning": "Historical multi-round reference only; do NOT mechanically extrapolate 2.29x.",
        },
        "telemetryEventRuns": [],
        "telemetryEventRunsCount": 0,
        "medianWirePerEvent": None,
        "p95WirePerEvent": None,
        "allSourceBreakdown": {},
    }
    if telemetry_db and telemetry_db.is_file():
        conn = sqlite3.connect(str(telemetry_db))
        try:
            params: list[Any] = [int(min_id)]
            id_clause = "id >= ?"
            if max_id is not None:
                id_clause += " AND id <= ?"
                params.append(int(max_id))
            rows = conn.execute(
                f"""
                SELECT run_id, target_id, COUNT(*) as wire_rows,
                       SUM(CASE WHEN status_code=302 THEN 1 ELSE 0 END) as hops_302,
                       SUM(CASE WHEN status_code=200 THEN 1 ELSE 0 END) as ok_200,
                       SUM(CASE WHEN outcome='error' THEN 1 ELSE 0 END) as errors
                FROM http_requests
                WHERE {id_clause}
                  AND cache_hit = 0
                  AND target_id IS NOT NULL
                  AND (purpose LIKE 'event-detail:%' OR purpose LIKE 'pgn-%' OR purpose LIKE 'pgn:%')
                GROUP BY run_id, target_id
                ORDER BY wire_rows DESC
                """,
                params,
            ).fetchall()
            counts = [r[2] for r in rows if r[2] > 0]
            result["telemetryEventRunsCount"] = len(counts)
            result["telemetryEventRuns"] = [
                {"runId": r[0], "targetId": r[1], "wireRows": r[2], "hops302": r[3], "ok200": r[4], "errors": r[5]}
                for r in rows
            ]
            if counts:
                s = sorted(counts)
                result["medianWirePerEvent"] = s[len(s) // 2]
                result["p95WirePerEvent"] = s[min(len(s) - 1, int(len(s) * 0.95))]
            bd = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) as cache_hits,
                    SUM(CASE WHEN cache_hit = 0 THEN 1 ELSE 0 END) as wire_total,
                    SUM(CASE WHEN cache_hit = 0 AND outcome = 'error' THEN 1 ELSE 0 END) as wire_errors,
                    SUM(CASE WHEN cache_hit = 0 AND target_id IS NULL THEN 1 ELSE 0 END) as wire_no_target,
                    SUM(CASE WHEN cache_hit = 0 AND (run_id IS NULL OR run_id = '') THEN 1 ELSE 0 END) as wire_unattributed
                FROM http_requests
                WHERE {id_clause}
                """,
                params,
            ).fetchone()
            result["allSourceBreakdown"] = {
                "cacheHits": int(bd[0] or 0),
                "wireTotal": int(bd[1] or 0),
                "wireErrors": int(bd[2] or 0),
                "wireWithoutTargetId": int(bd[3] or 0),
                "wireUnattributedRunId": int(bd[4] or 0),
            }
        finally:
            conn.close()
    return result


def simulate_capacity(
    *,
    existing_due: int,
    new_eligible: int,
    daily_ordinary_cap: int = 12,
    daily_new_inflow: int = 4,
    days: int = 30,
) -> dict[str, Any]:
    """Simulate backlog depth with explicit cannot-drain handling when net <= 0 (R26)."""
    net = daily_ordinary_cap - daily_new_inflow
    backlog_baseline = existing_due
    backlog_with_shadow = existing_due + new_eligible
    baseline_series = []
    shadow_series = []
    for d in range(1, days + 1):
        backlog_baseline = max(0, backlog_baseline + daily_new_inflow - daily_ordinary_cap)
        backlog_with_shadow = max(0, backlog_with_shadow + daily_new_inflow - daily_ordinary_cap)
        if d in (1, 7, 14, 21, 30):
            baseline_series.append({"day": d, "backlog": backlog_baseline})
            shadow_series.append({"day": d, "backlog": backlog_with_shadow})
    if net <= 0:
        drain_base: float | str = "cannot-drain"
        drain_shadow: float | str = "cannot-drain"
    else:
        drain_base = round(existing_due / net, 1)
        drain_shadow = round((existing_due + new_eligible) / net, 1)
    return {
        "dailyOrdinaryCap": daily_ordinary_cap,
        "assumedDailyNewInflow": daily_new_inflow,
        "existingDueBacklog": existing_due,
        "newEligibleCandidates": new_eligible,
        "netDailyDrainCapacity": net,
        "canDrain": net > 0,
        "estimatedDaysToDrainBaseline": drain_base,
        "estimatedDaysToDrainIfAllInjected": drain_shadow,
        "baselineByDay": baseline_series,
        "withAllShadowInjectedByDay": shadow_series,
        "note": "Scenario math only (assumes 12 launches/day and 4 new/day); not measured throughput.",
    }


def load_frozen_blob(ev_store: EvidenceStore, sha256: str) -> tuple[bytes, dict[str, Any]] | None:
    if not ev_store.index_path.exists():
        return None
    conn = sqlite3.connect(str(ev_store.index_path))
    try:
        row = conn.execute(
            "SELECT sha256, raw_bytes, fetched_at, page_kind, source_type, target_id FROM records WHERE sha256 = ? ORDER BY fetched_at ASC LIMIT 1",
            (sha256,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    body = ev_store.read_blob(row[0], row[1])
    return body, {
        "sha256": row[0],
        "rawBytes": row[1],
        "fetchedAt": row[2],
        "pageKind": row[3],
        "sourceType": row[4],
        "targetId": row[5],
    }


def run_shadow(
    *,
    ev_store: EvidenceStore,
    public_events_path: pathlib.Path,
    pool_path: pathlib.Path,
    capture_state_path: pathlib.Path,
    overrides_path: pathlib.Path,
    telemetry_db: pathlib.Path | None = None,
    existing_due: int = 157,
) -> dict[str, Any]:
    pub_obj = json.loads(public_events_path.read_text(encoding="utf-8"))
    public_events = pub_obj.get("events", [])
    snapshot_id = pub_obj.get("snapshotId")
    pub_tids = {str(e.get("tournamentID")) for e in public_events if e.get("detailStatus") == "published" and e.get("tournamentID")}
    cap_obj = json.loads(capture_state_path.read_text(encoding="utf-8")).get("events", {}) if capture_state_path.is_file() else {}
    cap_complete = {str(k) for k, v in cap_obj.items() if isinstance(v, dict) and v.get("status") == "complete"}
    cap_quarantined = {str(k) for k, v in cap_obj.items() if isinstance(v, dict) and v.get("status") == "quarantined"}
    suppressed: set[str] = set()
    if overrides_path.is_file():
        with overrides_path.open(encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                if row.get("action") in {"exclude", "aggregate", "duplicate"} and row.get("tournament_id"):
                    suppressed.add(str(row["tournament_id"]))
    pool_candidates = json.loads(pool_path.read_text(encoding="utf-8")).get("candidates", {}) if pool_path.is_file() else {}

    cost_cal = calibrate_empirical_cost(telemetry_db)
    calibrated_avg = float(cost_cal.get("medianWirePerEvent") or 26.6)

    input_manifest = {
        "publicSnapshotId": snapshot_id,
        "publicEventsCount": len(public_events),
        "publishedCount": len(pub_tids),
        "captureCompleteCount": len(cap_complete),
        "captureQuarantinedCount": len(cap_quarantined),
        "overrideSuppressedCount": len(suppressed),
        "poolSha256": file_sha256(pool_path),
        "captureStateSha256": file_sha256(capture_state_path),
        "overridesSha256": file_sha256(overrides_path),
        "sources": [],
    }

    per_source_rows: dict[str, dict[str, dict[str, Any]]] = {}
    participation_stats: dict[str, dict[str, Any]] = {}
    all_tnrs: set[str] = set()
    for src_name, page_kind, expected_sha, desc in FROZEN_SOURCES:
        loaded = load_frozen_blob(ev_store, expected_sha)
        if loaded is None:
            input_manifest["sources"].append({"name": src_name, "pageKind": page_kind, "expectedSha256": expected_sha, "found": False})
            per_source_rows[src_name] = {}
            continue
        body, meta = loaded
        text = decode_response(body)
        rows = extract_rows_from_html(text, src_name)
        if src_name in {"chn-7d", "chn-overseas-30d"}:
            participation_stats[src_name] = extract_participation_stats(text, src_name)
        per_source_rows[src_name] = rows
        all_tnrs.update(rows)
        input_manifest["sources"].append({
            "name": src_name,
            "description": desc,
            "pageKind": page_kind,
            "sha256": meta["sha256"],
            "rawBytes": meta["rawBytes"],
            "fetchedAt": meta["fetchedAt"],
            "found": True,
            "uniqueTnrReturned": len(rows),
        })

    excluded_set = pub_tids | cap_complete | cap_quarantined | suppressed
    unseen_by_source: dict[str, set[str]] = {
        s: {tid for tid in rows if tid not in excluded_set}
        for s, rows in per_source_rows.items()
    }
    source_stats: dict[str, dict[str, Any]] = {}
    for src_name, rows in per_source_rows.items():
        unseen = unseen_by_source[src_name]
        other_unseen = set().union(*(s for k, s in unseen_by_source.items() if k != src_name))
        source_stats[src_name] = {
            "returnedUniqueTnr": len(rows),
            "afterExcludingKnownAndQuarantined": len(unseen),
            "uniqueToThisSource": len(unseen - other_unseen),
        }

    candidates: list[dict[str, Any]] = []
    for tid in sorted(all_tnrs):
        hit_sources = [s for s in per_source_rows if tid in per_source_rows[s]]
        title = next((per_source_rows[s][tid]["title"] for s in hit_sources if per_source_rows[s][tid]["title"]), "")
        date = next((per_source_rows[s][tid]["date"] for s in hit_sources if per_source_rows[s][tid]["date"]), "")
        player_fed = next((per_source_rows[s][tid]["playerFederation"] for s in hit_sources if per_source_rows[s][tid]["playerFederation"]), "")
        event_fed = next((per_source_rows[s][tid]["eventFederation"] for s in hit_sources if per_source_rows[s][tid]["eventFederation"] and per_source_rows[s][tid]["eventFederation"] != "unknown"), "unknown")
        event_country = next((per_source_rows[s][tid]["eventCountry"] for s in hit_sources if per_source_rows[s][tid]["eventCountry"] and per_source_rows[s][tid]["eventCountry"] != "unknown"), "unknown")
        disc_scope = per_source_rows[hit_sources[0]][tid]["discoveryScope"]
        has_fide_hint = any(per_source_rows[s][tid]["hasFideIdHint"] for s in hit_sources)
        has_pgn_sig = any(per_source_rows[s][tid]["hasPgnSignal"] for s in hit_sources)
        total_hits = sum(per_source_rows[s][tid]["hitCount"] for s in hit_sources)
        excluded_reason = ""
        if tid in pub_tids:
            excluded_reason = "already-published"
        elif tid in cap_complete:
            excluded_reason = "already-captured-complete"
        elif tid in cap_quarantined:
            excluded_reason = "already-quarantined"
        elif tid in suppressed:
            excluded_reason = "override-suppressed"
        cat, flags, related_groups, excluded_related = classify_candidate(
            title, disc_scope, event_fed, hit_sources, public_events, date=date,
        )
        if cat == "aggregate-roster" and not excluded_reason:
            excluded_reason = "aggregate-roster-duplicate"
        in_pool = tid in pool_candidates
        cand: dict[str, Any] = {
            "tnr": tid,
            "title": title,
            "date": date,
            "playerFederation": player_fed,
            "eventFederation": event_fed,
            "eventCountry": event_country,
            "discoveryScope": disc_scope,
            "sources": hit_sources,
            "sourceHitCount": total_hits,
            "category": cat,
            "flags": flags,
            "siblingHints": related_groups,
            "confirmedGroups": [],
            "excludedRelatedGroups": excluded_related,
            "hasFideIdHint": has_fide_hint,
            "hasPgnSignal": has_pgn_sig,
            "excludedReason": excluded_reason,
            "inCurrentPool": in_pool,
        }
        val_score, reasons = score_candidate(cand, calibrated_cost=calibrated_avg)
        cand["valueScore"] = val_score
        cand["scoreReasons"] = reasons
        candidates.append(cand)

    unseen_all = [c for c in candidates if c["excludedReason"] in {"", "aggregate-roster-duplicate"}]
    eligible_non_agg = [c for c in candidates if not c["excludedReason"]]
    high_rel_all = [c for c in eligible_non_agg if c["category"] not in {"school/class", "team"}]
    already_in_pool = [c["tnr"] for c in high_rel_all if c["inCurrentPool"]]
    high_rel_net_new = [c for c in high_rel_all if not c["inCurrentPool"]]
    ranked = sorted(eligible_non_agg, key=lambda c: (-c["valueScore"], c["tnr"]))
    cat_counts = Counter(c["category"] for c in unseen_all)

    pgn_only_ids = sorted(
        unseen_by_source.get("r2-chn-pgn-filter", set())
        - set().union(*(s for k, s in unseen_by_source.items() if k != "r2-chn-pgn-filter"))
    )
    pgn_unique_profiles = [
        {
            "tnr": c["tnr"],
            "title": c["title"],
            "category": c["category"],
            "hasFideIdHint": c["hasFideIdHint"],
            "pgnVerified": False,
            "chinesePlayerAssociation": "unknown-requires-detail-check",
        }
        for c in candidates if c["tnr"] in pgn_only_ids
    ]

    pool_unique_tail = [
        {"tnr": tid, "eventName": str(item.get("eventName") or "")[:120], "date": item.get("date"), "fideIDsCount": len(item.get("fideIDs") or [])}
        for tid, item in sorted(pool_candidates.items())
        if tid not in all_tnrs and tid not in excluded_set and item.get("status") == "pending"
    ]
    tail_window_split = {"pre-2026": 0, "in-window-2026": 0, "date-unknown": 0}
    for row in pool_unique_tail:
        d = str(row.get("date") or "")
        if not d:
            tail_window_split["date-unknown"] += 1
        elif d < "2026-01-01":
            tail_window_split["pre-2026"] += 1
        else:
            tail_window_split["in-window-2026"] += 1

    agg_samples = [c for c in candidates if c["tnr"] in {"1517116", "1503822"} or c["category"] == "aggregate-roster"]
    four_keys = ("fed-chn", "chn-30d-fixed", "chn-7d", "chn-overseas-30d")
    four_union = set().union(*(set(per_source_rows.get(k, {})) for k in four_keys))

    total_part_rows = sum(v["participationRows"] for v in participation_stats.values())
    total_part_fide = sum(v["rowsWithFideId"] for v in participation_stats.values())

    sensitivity = [
        simulate_capacity(existing_due=existing_due, new_eligible=len(high_rel_net_new), daily_ordinary_cap=12, daily_new_inflow=4),
        simulate_capacity(existing_due=existing_due, new_eligible=len(high_rel_net_new), daily_ordinary_cap=12, daily_new_inflow=8),
        simulate_capacity(existing_due=existing_due, new_eligible=len(high_rel_net_new), daily_ordinary_cap=12, daily_new_inflow=12),
    ]

    return {
        "schemaVersion": 2,
        "generatedBy": "p2a_shadow_discovery.py",
        "networkRequests": 0,
        "productionWrites": 0,
        "inputs": input_manifest,
        "fourSourceCheck": {
            "union": len(four_union),
            "afterExcludingPublishedAndComplete": len(four_union - (pub_tids | cap_complete)),
            "afterExcludingQuarantinedAndOverrides": len(four_union - excluded_set),
        },
        "sixSourceSummary": {
            "union": len(all_tnrs),
            "afterExcludingKnownAndQuarantined": len(unseen_all),
            "afterExcludingAggregate": len(eligible_non_agg),
            "highRelevanceBeforePoolDedup": len(high_rel_all),
            "alreadyInCurrentPool": sorted(already_in_pool),
            "highRelevanceNetNew": len(high_rel_net_new),
            "singleSourceOnly": sum(1 for c in unseen_all if len(c["sources"]) == 1),
            "multiSource": sum(1 for c in unseen_all if len(c["sources"]) > 1),
            "bySource": source_stats,
            "byCategory": dict(sorted(cat_counts.items())),
        },
        "participationSummary": {
            "bySource": participation_stats,
            "totalRows": total_part_rows,
            "totalRowsWithFideId": total_part_fide,
            "totalRowsWithoutFideId": max(0, total_part_rows - total_part_fide),
        },
        "aggregateSamples": agg_samples,
        "pgnFilterUniqueProfiles": pgn_unique_profiles,
        "singlePlayerPoolUniqueTailCount": len(pool_unique_tail),
        "singlePlayerPoolUniqueTailByWindow": tail_window_split,
        "singlePlayerPoolUniqueTailSample": pool_unique_tail[:25],
        "costCalibration": cost_cal,
        "capacitySimulation": sensitivity[0],
        "capacitySensitivity": sensitivity,
        "topRankedSample": ranked[:40],
        "candidates": candidates,
    }


def render_markdown(report: dict[str, Any]) -> str:
    s6 = report["sixSourceSummary"]
    f4 = report["fourSourceCheck"]
    ps = report["participationSummary"]
    cap = report["capacitySimulation"]
    tw = report["singlePlayerPoolUniqueTailByWindow"]
    lines = [
        "# P2A-1 离线旁路发现汇总（R25 + R26 修正版）",
        "",
        f"- 公开快照：`{report['inputs']['publicSnapshotId']}`",
        f"- 网络请求：`{report['networkRequests']}`；生产写入：`{report['productionWrites']}`",
        f"- 四路核对：`{f4['union']}` → 排公开/完成 `{f4['afterExcludingPublishedAndComplete']}` → 排隔离/覆盖 `{f4['afterExcludingQuarantinedAndOverrides']}`",
        f"- 六路并集：`{s6['union']}` → 排已知及隔离 `{s6['afterExcludingKnownAndQuarantined']}` → 排汇总 `{s6['afterExcludingAggregate']}` → 高相关 `{s6['highRelevanceBeforePoolDedup']}` → 排池内重复 **`{s6['highRelevanceNetNew']}`**（池内已有 `{len(s6['alreadyInCurrentPool'])}`：{s6['alreadyInCurrentPool']}）",
        f"- 参赛关系线索：`{ps['totalRows']}` 行（有 FIDE ID `{ps['totalRowsWithFideId']}`，无 ID `{ps['totalRowsWithoutFideId']}`）",
        f"- 类别分布：`{json.dumps(s6['byCategory'], ensure_ascii=False)}`",
        f"- 单棋手池独有长尾：`{report['singlePlayerPoolUniqueTailCount']}` 条（`{json.dumps(tw, ensure_ascii=False)}`）",
        f"- 容量模拟（12/天，4/天新入）：基线 `{cap['estimatedDaysToDrainBaseline']}` 天 → 全灌入 `{cap['estimatedDaysToDrainIfAllInjected']}` 天",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base = local_state_root()
    parser.add_argument("--public-events", type=pathlib.Path, default=base / "maintenance" / "inputs.json")
    parser.add_argument("--pool", type=pathlib.Path, default=base / "chess-results" / "event-discovery-pool.json")
    parser.add_argument("--capture-state", type=pathlib.Path, default=base / "chess-results" / "capture-state.json")
    parser.add_argument("--overrides", type=pathlib.Path, default=pathlib.Path("/Volumes/AI/coding/db-maint-code/data/community/tournament-target-overrides.csv"))
    parser.add_argument("--telemetry-db", type=pathlib.Path, default=base / "telemetry" / "telemetry.sqlite")
    parser.add_argument("--out-dir", type=pathlib.Path, default=base / "p2a-shadow" / "latest")
    parser.add_argument("--existing-due", type=int, default=157)
    args = parser.parse_args()

    raw_pub = json.loads(args.public_events.read_text(encoding="utf-8"))
    if "events" in raw_pub and isinstance(raw_pub["events"], dict) and "events" in raw_pub["events"]:
        tmp_pub = args.out_dir / ".tmp-public-events.json"
        args.out_dir.mkdir(parents=True, exist_ok=True)
        tmp_pub.write_text(json.dumps(raw_pub["events"], ensure_ascii=False), encoding="utf-8")
        pub_path = tmp_pub
    else:
        tmp_pub = None
        pub_path = args.public_events

    try:
        report = run_shadow(
            ev_store=EvidenceStore(),
            public_events_path=pub_path,
            pool_path=args.pool,
            capture_state_path=args.capture_state,
            overrides_path=args.overrides,
            telemetry_db=args.telemetry_db,
            existing_due=args.existing_due,
        )
    finally:
        if tmp_pub and tmp_pub.exists():
            tmp_pub.unlink()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(args.out_dir, 0o700)
    (args.out_dir / "shadow-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.out_dir / "shadow-summary.md").write_text(render_markdown(report), encoding="utf-8")
    print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
