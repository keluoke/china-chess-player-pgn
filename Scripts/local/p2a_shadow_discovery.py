#!/usr/bin/env python3
"""P2A-1 100% offline shadow discovery pipeline (zero network, zero prod writes).

Reads frozen EvidenceStore discovery blobs, builds unified & deduplicated
candidate records, identifies aggregate rosters (e.g. Daqing 1517116, Ji'an
1503822), profiles the 11 unique PGN-filter candidates and single-player long-tail
events, simulates backlog/wait time under the current 12/day ordinary cap, and
writes deterministic JSON + Markdown reports exclusively to a private directory.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from evidence_store import EvidenceStore  # noqa: E402
from source_policy import local_state_root  # noqa: E402
from sync_static_pgn import decode_response  # noqa: E402

# Frozen review sample hashes (docs/CHESSDB_R12_R18_P2A1.md §4.1)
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
SCHOOL_RE = re.compile(r"school|class|小学|中学|幼儿园|校区|班级|校园|年级|大学|学院|杯.*班|intern", re.I)
LEVEL_RE = re.compile(r"棋士|等级赛|定级|升级|级位|rating\s+tournament|qishi", re.I)
TEAM_RE = re.compile(r"\bteam\b|团体|联赛|league|olympiad|championships?\s*-\s*team", re.I)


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


def extract_rows_from_html(html_text: str, source_name: str) -> dict[str, dict[str, Any]]:
    """Extract TNR metadata rows from directory / TurnierSuche / SpielerSuche HTML."""
    out: dict[str, dict[str, Any]] = {}
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html_text, re.I | re.S):
        m = re.search(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>(.*?)</a>', tr, re.I | re.S)
        if not m:
            continue
        tid, raw_label = m.group(1), m.group(2)
        title = _clean_text(raw_label)
        cells = [_clean_text(c) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.I | re.S)]
        row_text = " ".join(cells)
        fed_match = re.search(r"\b(CHN|HKG|MAC|TPE|SGP|MAS|USA|ESP|SWE|JPN|KOR|THA|VIE|INA|IND|AUS|CAN|GBR|GER|FRA|ITA|RUS|NED|HUN|POL)\b", row_text)
        date_match = re.search(r"(\d{4}[./-]\d{2}[./-]\d{2})", row_text)
        has_fide_id = bool(re.search(r"\b\d{6,10}\b", " ".join(c for c in cells if tid not in c)))
        existing = out.get(tid)
        if existing is None:
            out[tid] = {
                "tnr": tid,
                "title": title[:160],
                "federation": fed_match.group(1) if fed_match else ("CHN" if source_name in {"fed-chn", "chn-30d-fixed", "r2-keyword", "r2-chn-pgn-filter"} else ""),
                "date": date_match.group(1).replace("/", "-").replace(".", "-") if date_match else "",
                "hasFideIdHint": has_fide_id,
                "hitCount": 1,
                "hasPgnSignal": source_name == "r2-chn-pgn-filter",
            }
        else:
            existing["hitCount"] += 1
            if not existing["title"] and title:
                existing["title"] = title[:160]
            if not existing["date"] and date_match:
                existing["date"] = date_match.group(1).replace("/", "-").replace(".", "-")
            existing["hasFideIdHint"] = existing["hasFideIdHint"] or has_fide_id
    # Fallback for any anchors not inside <tr>
    for tid, raw_label in re.findall(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>(.*?)</a>', html_text, re.I | re.S):
        if tid not in out:
            out[tid] = {
                "tnr": tid,
                "title": _clean_text(raw_label)[:160],
                "federation": "CHN" if source_name in {"fed-chn", "chn-30d-fixed", "r2-keyword", "r2-chn-pgn-filter"} else "",
                "date": "",
                "hasFideIdHint": False,
                "hitCount": 1,
                "hasPgnSignal": source_name == "r2-chn-pgn-filter",
            }
    return out


def classify_candidate(
    title: str,
    fed: str,
    sources: list[str],
    public_events: list[dict[str, Any]],
) -> tuple[str, list[str], list[str]]:
    """Classify a candidate TNR and detect aggregate-roster duplicates against published groups."""
    flags: list[str] = []
    related_groups: list[str] = []
    if AGGREGATE_RE.search(title):
        # Extract station hint like （大庆站） / （吉安站）
        station = re.search(r"[（(]([^）)]+站)[）)]", title)
        if station:
            st_token = station.group(1)
            for e in public_events:
                name = str(e.get("displayName") or e.get("eventName") or "")
                tid = str(e.get("tournamentID") or "")
                if st_token in name and ("一级棋士" in name or ("A组" in name or "B组" in name)):
                    related_groups.append(tid)
        flags.append("aggregate-roster-check")
        return "aggregate-roster", flags, sorted(set(related_groups))
    if MASTER_RE.search(title):
        flags.append("master-series")
        return "master", flags, related_groups
    if TEAM_RE.search(title):
        flags.append("team-d7-closed")
        return "team", flags, related_groups
    if SCHOOL_RE.search(title):
        flags.append("school-or-class-low-signal")
        return "school/class", flags, related_groups
    if "chn-overseas-30d" in sources and fed and fed != "CHN":
        flags.append("overseas-chinese")
        return "overseas", flags, related_groups
    if LEVEL_RE.search(title):
        flags.append("level-tournament")
        return "level/qishi", flags, related_groups
    if "chn-overseas-30d" in sources:
        flags.append("overseas-candidate")
        return "overseas", flags, related_groups
    return "other", flags, related_groups


def score_candidate(cand: dict[str, Any]) -> tuple[float, list[str]]:
    """Deterministic value ranking with transparent reason tags."""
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
    elif cat == "aggregate-roster":
        score = 0.0
        reasons.append("aggregate-roster-exclude(0)")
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
    est_reqs = 12 if cand["hasPgnSignal"] else 10
    cand["estimatedDetailRequests"] = est_reqs
    return round(score, 2), reasons


def simulate_capacity(
    *,
    existing_due: int,
    new_eligible: int,
    daily_ordinary_cap: int = 12,
    daily_new_inflow: int = 4,
    days: int = 30,
) -> dict[str, Any]:
    """Simulate backlog depth and wait time under the current 12/day ordinary cap."""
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
    drain_days_base = round(existing_due / max(1, daily_ordinary_cap - daily_new_inflow), 1)
    drain_days_shadow = round((existing_due + new_eligible) / max(1, daily_ordinary_cap - daily_new_inflow), 1)
    return {
        "dailyOrdinaryCap": daily_ordinary_cap,
        "assumedDailyNewInflow": daily_new_inflow,
        "existingDueBacklog": existing_due,
        "newEligibleCandidates": new_eligible,
        "netDailyDrainCapacity": max(0, daily_ordinary_cap - daily_new_inflow),
        "estimatedDaysToDrainBaseline": drain_days_base,
        "estimatedDaysToDrainIfAllInjected": drain_days_shadow,
        "baselineByDay": baseline_series,
        "withAllShadowInjectedByDay": shadow_series,
        "recommendation": "Never dump all unseen candidates directly into the production queue; admit top-ranked slices under explicit daily quota.",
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
    player_state_path: pathlib.Path | None = None,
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
    source_stats: dict[str, dict[str, Any]] = {}
    unseen_by_source: dict[str, set[str]] = {}
    for src_name, rows in per_source_rows.items():
        unseen = {tid for tid in rows if tid not in excluded_set}
        unseen_by_source[src_name] = unseen

    for src_name, rows in per_source_rows.items():
        unseen = unseen_by_source[src_name]
        other_unseen = set().union(*(s for k, s in unseen_by_source.items() if k != src_name))
        unique_only = unseen - other_unseen
        source_stats[src_name] = {
            "returnedUniqueTnr": len(rows),
            "afterExcludingKnownAndQuarantined": len(unseen),
            "uniqueToThisSource": len(unique_only),
        }

    # Build unified candidate list
    candidates: list[dict[str, Any]] = []
    for tid in sorted(all_tnrs):
        hit_sources = [s for s in per_source_rows if tid in per_source_rows[s]]
        # Prefer richer title/date from search sources
        title = next((per_source_rows[s][tid]["title"] for s in hit_sources if per_source_rows[s][tid]["title"]), "")
        date = next((per_source_rows[s][tid]["date"] for s in hit_sources if per_source_rows[s][tid]["date"]), "")
        fed = next((per_source_rows[s][tid]["federation"] for s in hit_sources if per_source_rows[s][tid]["federation"]), "")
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
        cat, flags, related_groups = classify_candidate(title, fed, hit_sources, public_events)
        if cat == "aggregate-roster" and not excluded_reason:
            excluded_reason = "aggregate-roster-duplicate"
        cand: dict[str, Any] = {
            "tnr": tid,
            "title": title,
            "date": date,
            "federation": fed,
            "sources": hit_sources,
            "sourceHitCount": total_hits,
            "category": cat,
            "flags": flags,
            "relatedGroups": related_groups,
            "hasFideIdHint": has_fide_hint,
            "hasPgnSignal": has_pgn_sig,
            "excludedReason": excluded_reason,
            "inCurrentPool": tid in pool_candidates,
        }
        val_score, reasons = score_candidate(cand)
        cand["valueScore"] = val_score
        cand["scoreReasons"] = reasons
        candidates.append(cand)

    unseen_all = [c for c in candidates if c["excludedReason"] in {"", "aggregate-roster-duplicate"}]
    eligible_non_agg = [c for c in candidates if not c["excludedReason"]]
    ranked = sorted(eligible_non_agg, key=lambda c: (-c["valueScore"], c["tnr"]))
    cat_counts = Counter(c["category"] for c in unseen_all)
    multi_hit = sum(1 for c in unseen_all if len(c["sources"]) > 1)
    single_hit = sum(1 for c in unseen_all if len(c["sources"]) == 1)

    # Profile the 11 unique PGN-filter candidates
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

    # Single-player pool tail unique (not in 6-source union)
    pool_unique_tail = [
        {"tnr": tid, "eventName": str(item.get("eventName") or "")[:120], "date": item.get("date"), "fideIDsCount": len(item.get("fideIDs") or [])}
        for tid, item in sorted(pool_candidates.items())
        if tid not in all_tnrs and tid not in excluded_set and item.get("status") == "pending"
    ]

    # Explicit aggregate-roster verification samples (1517116, 1503822)
    agg_samples = [c for c in candidates if c["tnr"] in {"1517116", "1503822"} or c["category"] == "aggregate-roster"]

    # Four-source baseline check (fed-chn, chn-30d-fixed, chn-7d, chn-overseas-30d)
    four_keys = ("fed-chn", "chn-30d-fixed", "chn-7d", "chn-overseas-30d")
    four_union = set().union(*(set(per_source_rows.get(k, {})) for k in four_keys))
    four_excl_pub_comp = four_union - (pub_tids | cap_complete)
    four_excl_all = four_union - excluded_set

    capacity = simulate_capacity(
        existing_due=existing_due,
        new_eligible=len([c for c in eligible_non_agg if c["category"] not in {"school/class", "team"}]),
    )

    return {
        "schemaVersion": 1,
        "generatedBy": "p2a_shadow_discovery.py",
        "networkRequests": 0,
        "productionWrites": 0,
        "inputs": input_manifest,
        "fourSourceCheck": {
            "union": len(four_union),
            "afterExcludingPublishedAndComplete": len(four_excl_pub_comp),
            "afterExcludingQuarantinedAndOverrides": len(four_excl_all),
        },
        "sixSourceSummary": {
            "union": len(all_tnrs),
            "afterExcludingKnownAndQuarantined": len(unseen_all),
            "singleSourceOnly": single_hit,
            "multiSource": multi_hit,
            "bySource": source_stats,
            "byCategory": dict(sorted(cat_counts.items())),
        },
        "aggregateSamples": agg_samples,
        "pgnFilterUniqueProfiles": pgn_unique_profiles,
        "singlePlayerPoolUniqueTailCount": len(pool_unique_tail),
        "singlePlayerPoolUniqueTailSample": pool_unique_tail[:25],
        "capacitySimulation": capacity,
        "topRankedSample": ranked[:40],
        "candidates": candidates,
    }


def render_markdown(report: dict[str, Any]) -> str:
    s6 = report["sixSourceSummary"]
    f4 = report["fourSourceCheck"]
    cap = report["capacitySimulation"]
    lines = [
        "# P2A-1 离线旁路发现汇总",
        "",
        f"- 公开快照：`{report['inputs']['publicSnapshotId']}`",
        f"- 网络请求：`{report['networkRequests']}`；生产写入：`{report['productionWrites']}`",
        f"- 四路核对：`{f4['union']}` → 排公开/完成 `{f4['afterExcludingPublishedAndComplete']}` → 排隔离/覆盖 `{f4['afterExcludingQuarantinedAndOverrides']}`",
        f"- 六路并集：`{s6['union']}` → 排已知及隔离 **`{s6['afterExcludingKnownAndQuarantined']}`**（独有 `{s6['singleSourceOnly']}`，多路 `{s6['multiSource']}`）",
        "",
        "| 来源 | 返回唯一 TNR | 排已知及隔离 | 六路独有 |",
        "|---|---:|---:|---:|",
    ]
    for name, st in s6["bySource"].items():
        lines.append(f"| `{name}` | {st['returnedUniqueTnr']} | {st['afterExcludingKnownAndQuarantined']} | {st['uniqueToThisSource']} |")
    lines.extend([
        "",
        f"- 类别分布：`{json.dumps(s6['byCategory'], ensure_ascii=False)}`",
        f"- 汇总名单样本（`aggregate-roster`）：`{len(report['aggregateSamples'])}` 条",
        f"- `r2-chn-pgn-filter` 独有候选：`{len(report['pgnFilterUniqueProfiles'])}` 条（均标 `unknown-requires-detail-check`）",
        f"- 单棋手池独有长尾：`{report['singlePlayerPoolUniqueTailCount']}` 条",
        f"- 容量模拟：现有到期 `{cap['existingDueBacklog']}`，新增高相关 `{cap['newEligibleCandidates']}`，理论上限 `{cap['dailyOrdinaryCap']}/天`（净消化约 `{cap['estimatedDaysToDrainBaseline']}` 天 → 全灌入约 `{cap['estimatedDaysToDrainIfAllInjected']}` 天）",
    ])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    base = local_state_root()
    parser.add_argument("--public-events", type=pathlib.Path, default=base / "maintenance" / "inputs.json")
    parser.add_argument("--pool", type=pathlib.Path, default=base / "chess-results" / "event-discovery-pool.json")
    parser.add_argument("--capture-state", type=pathlib.Path, default=base / "chess-results" / "capture-state.json")
    parser.add_argument("--overrides", type=pathlib.Path, default=pathlib.Path("/Volumes/AI/coding/db-maint-code/data/community/tournament-target-overrides.csv"))
    parser.add_argument("--out-dir", type=pathlib.Path, default=base / "p2a-shadow" / "latest")
    parser.add_argument("--existing-due", type=int, default=157)
    args = parser.parse_args()

    # Load public events (supports either maintenance/inputs.json wrapper or raw public-events.json)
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
