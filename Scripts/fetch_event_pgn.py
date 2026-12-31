#!/usr/bin/env python3
"""Fetch full-tournament PGN from Chess-Results — high-efficiency rewrite.

Strategy shift from per-player requests to per-tournament bulk download:

1. For each tournament ID, call download_chess_results_pgn("", tid) to get
   the COMPLETE tournament PGN (empty FIDE ID = no player filter).
2. Parse all games locally, keeping only those where White or Black is a
   known Chinese player (by FIDE ID or normalised name match).
3. Write per-player files following the existing static layout.

This reduces HTTP requests from O(players × events) to O(events).

Usage:
  python3 fetch_event_pgn.py --category li-chengzhi
  python3 fetch_event_pgn.py --tournament-id 1356505
  python3 fetch_event_pgn.py --category national-amateur-master --workers 5
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import html
import json
import os
import pathlib
import re
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from text_normalization import clean  # noqa: E402
from sync_static_pgn import (  # noqa: E402
    REPO_ROOT,
    STATIC_PGN_ROOT,
    count_pgn_games,
    download_chess_results_pgn,
)
from source_policy import require_chess_results_publication  # noqa: E402
from source_http import SourceHTTPError, fetch_bytes  # noqa: E402
from request_telemetry import record_stage_event, telemetry_scope  # noqa: E402
from stable_json import write_json  # noqa: E402

SOURCES_CSV = REPO_ROOT / "data" / "manual" / "chess-results-starting-rank-sources.csv"
ALIAS_CSV = REPO_ROOT / "data" / "manual" / "player-aliases.csv"
REGISTRY_PLAYERS = REPO_ROOT / "docs" / "data" / "registry" / "players.json"
# Complete-tournament PGN archive (every game, not only Chinese players):
# the canonical machine layer for event completeness.
EVENT_PGN_ARCHIVE = REPO_ROOT / "data" / "generated" / "chess-results-event-pgn"
EVENT_DETAILS = REPO_ROOT / "data" / "generated" / "chess-results-event-details"
COLLECTION_STATUS = REPO_ROOT / "data" / "generated" / "pgn-collection-status.json"
EVENT_ATTEMPT_ROOT = REPO_ROOT / "data" / "generated" / "pgn-source-attempts"
FIDE_EVENT_INFO_URL = "https://ratings.fide.com/tournament_information.phtml?event={event_id}"
FIDE_HREF_RE = re.compile(
    r'href\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s>]+))',
    re.IGNORECASE,
)
USER_AGENT = "ChinaChessPlayerPGN/FIDEEventPGN-1.0"


class FidePGNNotPublished(RuntimeError):
    pass


def source_error_code(error: Any, fallback: str) -> str:
    """Keep a stable machine code while leaving diagnostics in private logs."""
    match = re.match(r"^([A-Z][A-Z0-9_]+)(?::|$)", clean(error))
    return match.group(1) if match else fallback


def _private_pgn_check_state_path() -> pathlib.Path:
    from source_policy import local_state_root
    return local_state_root() / "chess-results" / "pgn-check-state.json"


def _record_private_pgn_check(tournament_id: str, attempted_at: str, outcome: dict[str, Any], state_path: pathlib.Path | None = None) -> None:
    path = state_path or _private_pgn_check_state_path()
    try:
        data = _read_json(path)
        events = data.setdefault("events", {})
        events[tournament_id] = {
            "lastPgnCheckAt": attempted_at,
            "status": outcome.get("status"),
            "errorCode": outcome.get("errorCode"),
            **({"fideEventID": outcome["fideEventID"]} if outcome.get("fideEventID") else {}),
        }
        data["schemaVersion"] = 1
        data["updatedAt"] = attempted_at
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def write_event_attempt(
    root: pathlib.Path,
    tournament_id: str,
    attempted_at: str,
    outcome: dict[str, Any],
    *,
    private_state_path: pathlib.Path | None = None,
) -> bool:
    """Persist one independently mergeable PGN source fact per event.

    R22: If business fields (status, errorCode, via, fideEventID, games) match
    the existing public file, record only ``lastPgnCheckAt`` in private state
    and avoid rewriting the public file (returns False).
    """
    _record_private_pgn_check(tournament_id, attempted_at, outcome, private_state_path)
    target = root / f"tnr{tournament_id}.json"
    candidate = {
        "schemaVersion": 1,
        "tournamentID": tournament_id,
        "attemptedAt": attempted_at,
        **outcome,
    }
    if target.is_file():
        existing = _read_json(target)
        ex_biz = {k: v for k, v in existing.items() if k != "attemptedAt"}
        ca_biz = {k: v for k, v in candidate.items() if k != "attemptedAt"}
        if ex_biz and ex_biz == ca_biz:
            return False
    write_json(target, candidate, ensure_ascii=False, indent=2)
    return True


def _extract_pgn_moves(game: str) -> list[str]:
    parts = re.split(r"\n\s*\n", game.strip(), maxsplit=1)
    if len(parts) < 2:
        return []
    body = parts[1]
    body = re.sub(r"\{[^}]*\}", " ", body)
    body = re.sub(r"\([^)]*\)", " ", body)
    body = re.sub(r";[^\n]*", " ", body)
    body = re.sub(r"\$\d+", " ", body)
    tokens: list[str] = []
    for tok in body.split():
        if re.fullmatch(r"\d+\.+", tok) or tok in {"1-0", "0-1", "1/2-1/2", "*"}:
            continue
        cleaned = re.sub(r"[!?]+$", "", tok)
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _pgn_game_key(headers: dict[str, str]) -> tuple[str, str, str, str]:
    rnd = clean(headers.get("Round") or "")
    board = clean(headers.get("Board") or "")
    w = normalize_name(headers.get("White") or "")
    b = normalize_name(headers.get("Black") or "")
    return (rnd, board, w, b)


def check_pgn_move_prefix_regression(existing_pgn: str, fresh_pgn: str) -> list[dict[str, Any]]:
    """Verify existing PGN games are preserved as exact move prefixes (R20).

    Allows pure extensions (e.g. 222 -> 253 plies on 1470614 R8 B18) and
    unknown-to-decided result completion; flags truncation, move divergence,
    missing games, and decided-result reversal.
    """
    issues: list[dict[str, Any]] = []
    ex_map: dict[tuple[str, str, str, str], tuple[dict[str, str], list[str]]] = {}
    for g in split_games(existing_pgn):
        h = parse_headers(g)
        ex_map[_pgn_game_key(h)] = (h, _extract_pgn_moves(g))
    fr_map: dict[tuple[str, str, str, str], tuple[dict[str, str], list[str]]] = {}
    for g in split_games(fresh_pgn):
        h = parse_headers(g)
        fr_map[_pgn_game_key(h)] = (h, _extract_pgn_moves(g))
    for key, (eh, emoves) in ex_map.items():
        if key not in fr_map:
            issues.append({"kind": "pgn-game-missing", "key": list(key)})
            continue
        fh, fmoves = fr_map[key]
        er = clean(eh.get("Result") or "")
        fr = clean(fh.get("Result") or "")
        if er in {"1-0", "0-1", "1/2-1/2"} and fr != er:
            issues.append({"kind": "pgn-result-changed", "key": list(key), "existing": er, "fresh": fr})
        if len(fmoves) < len(emoves):
            issues.append({"kind": "pgn-moves-truncated", "key": list(key), "existingPlies": len(emoves), "freshPlies": len(fmoves)})
        elif fmoves[:len(emoves)] != emoves:
            div = next((i for i, (a, b) in enumerate(zip(emoves, fmoves)) if a != b), len(emoves))
            issues.append({"kind": "pgn-move-divergence", "key": list(key), "atPly": div + 1, "existing": emoves[div], "fresh": fmoves[div]})
        if len(issues) >= 20:
            break
    return issues


# ---------------------------------------------------------------------------
# Registry / alias helpers
# ---------------------------------------------------------------------------

def normalize_name(value: str) -> str:
    return re.sub(r"[\s,.\-_'\u2019\u00b7()\uff08\uff09]+", "", clean(value)).casefold()


def load_china_fide_ids() -> set[str]:
    ids: set[str] = set()
    if not REGISTRY_PLAYERS.exists():
        return ids
    for player in json.loads(REGISTRY_PLAYERS.read_text(encoding="utf-8")):
        if str(player.get("federation", "")).upper() == "CHN":
            fid = str(player.get("fideID") or "").strip()
            if fid:
                ids.add(fid)
    return ids


def load_name_index() -> dict[str, str]:
    index: dict[str, str] = {}
    ambiguous: set[str] = set()

    def add(alias: str, fide_id: str) -> None:
        key = normalize_name(alias)
        if not key or not fide_id:
            return
        cur = index.get(key)
        if cur is None:
            index[key] = fide_id
        elif cur != fide_id:
            ambiguous.add(key)

    if REGISTRY_PLAYERS.exists():
        for player in json.loads(REGISTRY_PLAYERS.read_text(encoding="utf-8")):
            if str(player.get("federation", "")).upper() != "CHN":
                continue
            fid = str(player.get("fideID") or "").strip()
            for alias in player.get("aliases") or []:
                add(str(alias), fid)
            for key in ("displayName", "name", "chineseName", "pinyin"):
                add(str(player.get(key) or ""), fid)

    if ALIAS_CSV.exists():
        with ALIAS_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                fid = clean(row.get("fide_id", ""))
                if not fid:
                    continue
                for alias in (row.get("aliases") or "").split("|"):
                    add(alias, fid)
                add(row.get("chinese_name") or "", fid)
                add(row.get("pinyin_name") or "", fid)

    for key in ambiguous:
        index.pop(key, None)
    return index


# ---------------------------------------------------------------------------
# Game parsing helpers
# ---------------------------------------------------------------------------

def split_games(pgn: str) -> list[str]:
    normalized = pgn.replace("\r\n", "\n")
    starts = [
        m.start() for m in re.finditer(r'^\[Event\s+"', normalized, flags=re.MULTILINE)
    ]
    games = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(normalized)
        chunk = normalized[start:end].strip()
        if chunk:
            games.append(chunk)
    return games


def parse_headers(game: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for m in re.finditer(
        r'^\[([A-Za-z0-9_]+)\s+"(.*)"\]', game, flags=re.MULTILINE
    ):
        headers[m.group(1)] = clean(m.group(2))
    return headers


def fide_id_for(
    headers: dict[str, str], side: str, china_ids: set[str], names: dict[str, str]
) -> str | None:
    for tag in (f"{side}FideId", f"{side}FideID", f"{side}FIDEID"):
        digits = re.sub(r"\D", "", headers.get(tag, ""))
        if digits and digits != "0" and digits in china_ids:
            return digits

    name = headers.get(side, "")
    if name:
        key = normalize_name(name)
        hit = names.get(key)
        if hit and hit in china_ids:
            return hit
        parts = [p for p in re.split(r"[,\s]+", name) if p]
        if len(parts) >= 2:
            hit = names.get(normalize_name(" ".join(reversed(parts))))
            if hit and hit in china_ids:
                return hit
    return None


# ---------------------------------------------------------------------------
# Source CSV helpers
# ---------------------------------------------------------------------------

def tournament_ids_from_sources(path: pathlib.Path, category: str) -> list[str]:
    ids: list[str] = []
    if not path.exists():
        return ids
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if category and clean(row.get("category", "")) != category:
                continue
            tid = re.sub(r"\D", "", clean(row.get("tournament_id", "")))
            if tid:
                ids.append(tid)
    return list(dict.fromkeys(ids))


def selected_tournament_ids(
    sources: pathlib.Path,
    category: str,
    explicit_ids: list[str],
    neighbor_window: int,
    max_events: int,
) -> list[str]:
    """Choose either an explicit batch or the source-table default queue.

    ``--tournament-id`` is used by the event collector after it has completed
    a bounded batch.  It must not silently append every historical row from
    the source table, otherwise a ten-event collection turns into a large,
    unrelated source crawl during the PGN stage.
    """
    explicit = [re.sub(r"\D", "", value) for value in explicit_ids]
    ids = [value for value in dict.fromkeys(explicit) if value]
    if not ids:
        ids = tournament_ids_from_sources(sources, category)

    if neighbor_window > 0:
        seeds = list(ids)
        for seed in seeds:
            base = int(seed)
            for tid in range(base - neighbor_window, base + neighbor_window + 1):
                sid = str(tid)
                if sid not in ids:
                    ids.append(sid)

    return ids[:max_events] if max_events else ids


def source_explicitly_omits_pgn(tournament_id: str) -> bool:
    """Return whether the captured event pages explicitly expose no PGN links.

    This is deliberately stricter than merely seeing no local archive: every
    non-bye pairing must have been captured and none may advertise a PGN URL.
    It is therefore a source-gap verdict, not a synthetic empty archive.
    """
    payload = _read_json(EVENT_DETAILS / f"tnr{tournament_id}.json")
    pairings: list[dict[str, Any]] = []
    for round_payload in payload.get("rounds") or []:
        for pairing in round_payload.get("pairings") or []:
            white = pairing.get("white") or {}
            black = pairing.get("black") or {}
            names = {clean(white.get("name") or "").casefold(), clean(black.get("name") or "").casefold()}
            if names & {"bye", "not paired"}:
                continue
            if white.get("playerNo") and black.get("playerNo"):
                pairings.append(pairing)
    return bool(pairings) and not any(
        bool(pairing.get("hasPGN")) or bool(clean(pairing.get("pgnURL") or ""))
        for pairing in pairings
    )


def _read_json(path: pathlib.Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def fide_event_id_for(tournament_id: str) -> str:
    value = clean(_read_json(EVENT_DETAILS / f"tnr{tournament_id}.json").get("fideEventID") or "")
    return value if re.fullmatch(r"\d{4,12}", value) else ""


def _parse_iso_dt(value: Any) -> dt.datetime | None:
    text = clean(str(value or ""))
    if not text:
        return None
    try:
        if len(text) == 10:
            return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc)
        stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.replace(tzinfo=dt.timezone.utc) if stamp.tzinfo is None else stamp.astimezone(dt.timezone.utc)


def pgn_source_eligibility(
    tournament_id: str,
    *,
    overwrite: bool = False,
    pgn_only: bool = False,
    omits_pgn_fn: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Classify PGN source eligibility without conflating CR omission and FIDE supplement.

    R07: ``FIDE_EVENT_PGN_NOT_PUBLISHED`` uses time-bounded TTLs rather than an
    indefinite cache: recent events (<=14d since end date) are rechecked after
    48h, while historical events (>14d) are rechecked after 90d. Network or
    strict-match failures always remain retry-eligible.
    """
    archive_path = EVENT_PGN_ARCHIVE / f"tnr{tournament_id}.pgn"
    if not overwrite and archive_path.is_file():
        return {"eligible": False, "reason": "archive-present", "via": "local-archive", "fideEventID": fide_event_id_for(tournament_id)}
    checker = omits_pgn_fn or source_explicitly_omits_pgn
    if checker(tournament_id):
        fide_id = fide_event_id_for(tournament_id)
        if not fide_id:
            return {"eligible": False, "reason": "source-omits-no-fide-id", "via": "none", "fideEventID": ""}
        if not overwrite and not pgn_only:
            prev_attempt = _read_json(EVENT_ATTEMPT_ROOT / f"tnr{tournament_id}.json")
            prev_status = prev_attempt.get("status")
            prev_code = prev_attempt.get("errorCode")
            if prev_status in {"failed", "error", "fetch-failed"}:
                return {"eligible": True, "reason": "fide-retry-eligible", "via": "fide-event-id", "fideEventID": fide_id}
            if (
                prev_status == "not-published"
                and prev_code == "FIDE_EVENT_PGN_NOT_PUBLISHED"
                and clean(prev_attempt.get("fideEventID") or "") == fide_id
            ):
                ref_now = now or dt.datetime.now(dt.timezone.utc)
                attempted_dt = _parse_iso_dt(prev_attempt.get("attemptedAt") or prev_attempt.get("updatedAt"))
                priv_entry = (_read_json(_private_pgn_check_state_path()).get("events") or {}).get(tournament_id) or {}
                priv_dt = _parse_iso_dt(priv_entry.get("lastPgnCheckAt"))
                if priv_dt is not None and (attempted_dt is None or priv_dt > attempted_dt):
                    attempted_dt = priv_dt
                detail = _read_json(EVENT_DETAILS / f"tnr{tournament_id}.json")
                event_end_dt = _parse_iso_dt(detail.get("dateEnd") or detail.get("dateBegin"))
                event_age_days = (ref_now - event_end_dt).total_seconds() / 86400.0 if event_end_dt else 0.0
                ttl_hours = 90 * 24 if event_age_days > 14 else 48
                if attempted_dt is not None and (ref_now - attempted_dt).total_seconds() >= ttl_hours * 3600:
                    return {
                        "eligible": True,
                        "reason": "fide-not-published-recheck-due",
                        "via": "fide-event-id",
                        "fideEventID": fide_id,
                        "ttlHours": ttl_hours,
                    }
                return {
                    "eligible": False,
                    "reason": "fide-not-published-cached",
                    "via": "fide-event-id",
                    "fideEventID": fide_id,
                    "ttlHours": ttl_hours,
                }
        return {"eligible": True, "reason": "fide-supplement-eligible", "via": "fide-event-id", "fideEventID": fide_id}
    return {"eligible": True, "reason": "chess-results-advertised-or-unverified", "via": "chess-results", "fideEventID": fide_event_id_for(tournament_id)}


def _save_private_fide_page(private_root: pathlib.Path | None, event_id: str, body: bytes, url: str) -> None:
    if private_root is None:
        return
    root = private_root / "raw" / "fide-events" / f"event{event_id}"
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    target = root / "information.html.gz"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(gzip.compress(body, compresslevel=9, mtime=0))
    os.replace(tmp, target)
    target.chmod(0o600)
    meta = root / "page.json"
    meta_tmp = meta.with_name(f".{meta.name}.{os.getpid()}.tmp")
    meta_tmp.write_text(json.dumps({"url": url, "bytes": len(body)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(meta_tmp, meta)
    meta.chmod(0o600)


def _save_private_fide_pgn(private_root: pathlib.Path | None, event_id: str, body: bytes, url: str) -> None:
    """Persist the exact official PGN response for local audit and replay."""
    if private_root is None:
        return
    root = private_root / "raw" / "fide-events" / f"event{event_id}"
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    target = root / "official.pgn.gz"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(gzip.compress(body, compresslevel=9, mtime=0))
    os.replace(tmp, target)
    target.chmod(0o600)
    meta = root / "pgn.json"
    meta_tmp = meta.with_name(f".{meta.name}.{os.getpid()}.tmp")
    meta_tmp.write_text(json.dumps({
        "url": url,
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(meta_tmp, meta)
    meta.chmod(0o600)


def fide_pgn_links(info_html: str, base_url: str) -> list[str]:
    """Extract only official FIDE PGN links from a tournament page."""
    links: list[str] = []
    for href_groups in FIDE_HREF_RE.findall(info_html):
        raw_href = next((value for value in href_groups if value), "")
        if "pgn" not in raw_href.casefold():
            continue
        candidate = urllib.parse.urljoin(base_url, html.unescape(raw_href))
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "https" and (host == "fide.com" or host.endswith(".fide.com")):
            links.append(candidate)
    return list(dict.fromkeys(links))


def _decode_pgn_bytes(body: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = body.decode(encoding)
        except UnicodeDecodeError:
            continue
        if split_games(text) and count_pgn_games(text) > 0:
            return text
    raise ValueError("FIDE_PGN_INVALID: response is not a parseable PGN")


def download_fide_event_pgn(event_id: str, private_root: pathlib.Path | None = None) -> str:
    """Follow an official FIDE tournament page to its advertised PGN."""
    info_url = FIDE_EVENT_INFO_URL.format(event_id=event_id)
    request = urllib.request.Request(info_url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    body, final_url, headers = fetch_bytes(
        request,
        expected_types=("text/html", "application/xhtml+xml"),
    )
    _save_private_fide_page(private_root, event_id, body, final_url)
    text = body.decode(headers.get_content_charset() or "utf-8", errors="replace")
    links = fide_pgn_links(text, final_url)
    if not links:
        raise FidePGNNotPublished(f"FIDE_EVENT_PGN_NOT_PUBLISHED: event {event_id} has no official PGN link")
    errors: list[str] = []
    for url in links[:4]:
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/x-chess-pgn,text/plain,*/*"},
            )
            pgn_body, final_pgn_url, _headers = fetch_bytes(request)
            _save_private_fide_pgn(private_root, event_id, pgn_body, final_pgn_url)
            return _decode_pgn_bytes(pgn_body)
        except (SourceHTTPError, ValueError) as error:
            errors.append(str(error))
    raise ValueError("FIDE_PGN_DOWNLOAD_INVALID: " + "; ".join(errors[:4]))


def _round_id(value: Any) -> str:
    match = re.match(r"(\d+)", clean(value))
    return match.group(1) if match else clean(value)


def _result_id(value: Any) -> str:
    return re.sub(r"\s+", "", clean(value)).replace("½", "1/2")


def _header_fide_id(headers: dict[str, str], side: str) -> str:
    for key in (f"{side}FideId", f"{side}FideID", f"{side}FIDEID"):
        value = re.sub(r"\D", "", headers.get(key, ""))
        if value and value != "0":
            return value
    return ""


def _replace_pgn_header(game: str, tag: str, value: str) -> str:
    pattern = re.compile(rf'^\[{re.escape(tag)}\s+".*"\]$', re.MULTILINE)
    replacement = f'[{tag} "{value}"]'
    return pattern.sub(replacement, game, count=1) if pattern.search(game) else replacement + "\n" + game


def validate_fide_supplement(payload: dict[str, Any], pgn: str) -> tuple[str, dict[str, int]]:
    """Require every FIDE PGN game to match one unique captured pairing.

    FIDE ID pairs are preferred; normalized names are the fallback. Round is
    mandatory, results must agree, and duplicate/unmatched games reject the
    whole supplement. Missing Board tags are filled from the matched pairing
    so downstream completeness checks keep their round+board natural key.
    """
    candidates: list[dict[str, str]] = []
    for round_row in payload.get("rounds") or []:
        rid = _round_id(round_row.get("round"))
        for pairing in round_row.get("pairings") or []:
            white = pairing.get("white") or {}
            black = pairing.get("black") or {}
            if not white.get("playerNo") or not black.get("playerNo"):
                continue
            result = _result_id(pairing.get("result"))
            if not result or result in {"+--", "--+", "---"}:
                continue
            candidates.append({
                "round": rid,
                "board": clean(pairing.get("board")),
                "names": "|".join(sorted([normalize_name(white.get("name")), normalize_name(black.get("name"))])),
                "fide": "|".join(sorted(filter(None, [clean(white.get("fideID")), clean(black.get("fideID"))]))),
                "result": result,
            })
    # FIDE occasionally repeats an identical game block in an otherwise valid
    # download. Exact byte-equivalent duplicates are transport noise; anything
    # merely similar still reaches the natural-key duplicate gate below.
    games = list(dict.fromkeys(game.strip() for game in split_games(pgn)))
    if not games:
        raise ValueError("FIDE_PGN_EMPTY: no games")
    round_votes: dict[str, set[str]] = defaultdict(set)
    for game in games:
        headers = parse_headers(game)
        rid = _round_id(headers.get("Round"))
        fide_key = "|".join(sorted(filter(None, [_header_fide_id(headers, "White"), _header_fide_id(headers, "Black")])))
        fide_key = fide_key if "|" in fide_key else ""
        name_key = "|".join(sorted([normalize_name(headers.get("White")), normalize_name(headers.get("Black"))]))
        identity_matches = [
            row for row in candidates
            if (fide_key and row["fide"] == fide_key) or row["names"] == name_key
        ]
        vote_matches = identity_matches
        if len(vote_matches) > 1 and headers.get("Result"):
            vote_matches = [row for row in vote_matches if row["result"] == _result_id(headers["Result"])]
        if len(vote_matches) == 1:
            round_votes[rid].add(vote_matches[0]["round"])
    conflicting_round = next((rid for rid, values in round_votes.items() if len(values) > 1), "")
    if conflicting_round:
        raise ValueError(f"FIDE_PGN_ROUND_MAPPING_CONFLICT: official round {conflicting_round}")
    inferred_rounds = {rid: next(iter(values)) for rid, values in round_votes.items() if len(values) == 1}
    used: set[tuple[str, str]] = set()
    official_to_local_round: dict[str, str] = {}
    local_to_official_round: dict[str, str] = {}
    normalized_games: list[str] = []
    for game in games:
        headers = parse_headers(game)
        rid = _round_id(headers.get("Round"))
        if not rid:
            raise ValueError("FIDE_PGN_UNMATCHED: game has no round")
        fide_key = "|".join(sorted(filter(None, [_header_fide_id(headers, "White"), _header_fide_id(headers, "Black")])))
        fide_key = fide_key if "|" in fide_key else ""
        name_key = "|".join(sorted([normalize_name(headers.get("White")), normalize_name(headers.get("Black"))]))
        identity_matches = [
            row for row in candidates
            if (fide_key and row["fide"] == fide_key) or row["names"] == name_key
        ]
        # Some official FIDE files number rounds across consecutive event
        # sections (for example blitz 1-9, rapid 10-20), whereas each
        # Chess-Results group restarts at 1. Prefer a unique identity match
        # across the whole event even when the two numeric ranges overlap;
        # use round/result only to disambiguate repeated opponents.
        matches = identity_matches
        inferred_round = inferred_rounds.get(rid)
        if inferred_round:
            matches = [row for row in matches if row["round"] == inferred_round]
        if len(matches) > 1:
            same_round = [row for row in matches if row["round"] == rid]
            if len(same_round) == 1:
                matches = same_round
        if len(matches) > 1 and headers.get("Result"):
            result_matches = [row for row in matches if row["result"] == _result_id(headers["Result"])]
            if len(result_matches) == 1:
                matches = result_matches
        if len(matches) != 1:
            raise ValueError(f"FIDE_PGN_UNMATCHED: round {rid} has {len(matches)} pairing matches")
        match = matches[0]
        local_round = match["round"]
        if official_to_local_round.get(rid, local_round) != local_round:
            raise ValueError(f"FIDE_PGN_ROUND_MAPPING_CONFLICT: official round {rid}")
        if local_to_official_round.get(local_round, rid) != rid:
            raise ValueError(f"FIDE_PGN_ROUND_MAPPING_CONFLICT: local round {local_round}")
        official_to_local_round[rid] = local_round
        local_to_official_round[local_round] = rid
        natural_key = (local_round, match["board"])
        if natural_key in used:
            raise ValueError(f"FIDE_PGN_DUPLICATE: round {rid} board {match['board']}")
        if headers.get("Result") and match["result"] and _result_id(headers["Result"]) != match["result"]:
            raise ValueError(f"FIDE_PGN_RESULT_MISMATCH: round {rid} board {match['board']}")
        used.add(natural_key)
        if rid != local_round:
            game = _replace_pgn_header(game, "Round", local_round)
        if match["board"] and not clean(headers.get("Board")):
            insertion = f'[Board "{match["board"]}"]\n'
            split_at = game.find("\n\n")
            game = game[:split_at + 1] + insertion + game[split_at + 1:] if split_at >= 0 else insertion + game
        normalized_games.append(game.strip())
    return "\n\n".join(normalized_games) + "\n", {"matched": len(used), "played": len(candidates)}


# ---------------------------------------------------------------------------
# Per-event worker
# ---------------------------------------------------------------------------

def process_event(
    tournament_id: str,
    china_ids: set[str],
    names: dict[str, str],
    out_root: pathlib.Path,
    overwrite: bool,
    dry_run: bool,
    pgn_text: str | None = None,
    full_archive: bool = False,
    private_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Split a tournament PGN per Chinese player.

    ``pgn_text`` lets callers reuse an already-downloaded PGN (the community
    contribution tool archives the raw PGN as evidence, then splits the same
    bytes) instead of hitting Chess-Results a second time.

    ``full_archive`` additionally writes the complete tournament PGN (every
    game) to ``data/generated/chess-results-event-pgn/tnr<id>.pgn`` so event
    data stays complete regardless of player nationality.
    """
    require_chess_results_publication()
    result: dict[str, Any] = {
        "tid": tournament_id,
        "status": "ok",
        "games": 0,
        "assigned": 0,
        "unassigned": 0,
        "players": 0,
        "error": "",
        "archiveSource": "chess-results",
    }

    out_dir = out_root / f"tnr{tournament_id}"
    archive_path = EVENT_PGN_ARCHIVE / f"tnr{tournament_id}.pgn"
    if pgn_text is not None:
        pgn = pgn_text
    elif full_archive and not overwrite and archive_path.is_file():
        # Repair/rebuild player splits from a validated local full-event
        # archive without another source request.  This also fixes old partial
        # per-player files which previously looked "existing" and were skipped.
        print(f"tnr{tournament_id}: 复用本地完整 PGN 归档。", file=sys.stderr, flush=True)
        pgn = archive_path.read_text(encoding="utf-8", errors="replace")
    elif full_archive and source_explicitly_omits_pgn(tournament_id):
        # A pairing page that was fully captured but exposes no per-game PGN
        # links is primary evidence that Chess-Results does not publish PGN for
        # the event.  Only fall through to the official FIDE event supplement
        # when a unique FIDE-Event-ID is present.
        fide_event_id = fide_event_id_for(tournament_id)
        if not fide_event_id:
            result["status"] = "source_unavailable"
            result["error"] = "SOURCE_PGN_NOT_PUBLISHED"
            print(f"tnr{tournament_id}: 来源页面未公开棋谱，且无 FIDE-Event-ID。", file=sys.stderr, flush=True)
            return result
        try:
            print(f"tnr{tournament_id}: 使用 FIDE-Event-ID {fide_event_id} 检查官方 PGN…", file=sys.stderr, flush=True)
            result["archiveSource"] = "fide-event-id"
            result["fideEventID"] = fide_event_id
            with telemetry_scope(purpose="pgn-fide-supplement", target_id=tournament_id):
                pgn = download_fide_event_pgn(fide_event_id, private_root)
            pgn, coverage = validate_fide_supplement(_read_json(EVENT_DETAILS / f"tnr{tournament_id}.json"), pgn)
            result["archiveSource"] = "fide-event-id"
            result["supplementMatched"] = coverage["matched"]
            result["supplementPlayed"] = coverage["played"]
        except FidePGNNotPublished as exc:
            result["status"] = "source_unavailable"
            result["error"] = "FIDE_EVENT_PGN_NOT_PUBLISHED"
            print(f"tnr{tournament_id}: {exc}", file=sys.stderr, flush=True)
            return result
        except Exception as exc:
            result["status"] = "error"
            result["error"] = str(exc)
            print(f"tnr{tournament_id}: FIDE 官方 PGN 补源失败：{exc}", file=sys.stderr, flush=True)
            return result
    elif (
        not full_archive
        and not overwrite
        and out_dir.exists()
        and any(out_dir.glob("*.pgn"))
    ):
        # Player-specific splits are not evidence of a complete event archive.
        # When a caller requests --full-archive, continue to the source fetch
        # unless the canonical archive above is already present.
        result["status"] = "skipped_existing"
        return result
    else:
        try:
            print(f"tnr{tournament_id}: 正在抓取完整 PGN 棋谱…", file=sys.stderr, flush=True)
            with telemetry_scope(purpose="pgn-chess-results", target_id=tournament_id):
                pgn = download_chess_results_pgn("", tournament_id)
        except Exception as exc:
            result["status"] = "error"
            result["error"] = str(exc)
            print(f"tnr{tournament_id}: PGN 抓取失败：{exc}", file=sys.stderr, flush=True)
            return result

    games = split_games(pgn)
    if not games or count_pgn_games(pgn) == 0:
        result["status"] = "empty"
        return result

    if full_archive and not dry_run:
        if archive_path.is_file():
            existing_pgn = archive_path.read_text(encoding="utf-8", errors="replace")
            pgn_issues = check_pgn_move_prefix_regression(existing_pgn, pgn)
            if pgn_issues:
                result["status"] = "error"
                result["error"] = f"PGN_MOVE_DIVERGENCE: {pgn_issues[0]}"
                print(f"tnr{tournament_id}: R20 拦截棋谱改写/截断：{pgn_issues[0]}", file=sys.stderr, flush=True)
                return result
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = archive_path.with_name(f".{archive_path.name}.tmp")
        tmp.write_text(pgn.rstrip("\n") + "\n", encoding="utf-8")
        tmp.replace(archive_path)

    result["games"] = len(games)
    per_player: dict[str, list[str]] = defaultdict(list)

    for game in games:
        headers = parse_headers(game)
        matched_ids: list[str] = []
        for side in ("White", "Black"):
            fid = fide_id_for(headers, side, china_ids, names)
            if fid and fid not in matched_ids:
                matched_ids.append(fid)

        if matched_ids:
            for fid in matched_ids:
                per_player[fid].append(game)
                result["assigned"] += 1
        else:
            result["unassigned"] += 1

    result["players"] = len(per_player)

    if not dry_run and per_player:
        out_dir.mkdir(parents=True, exist_ok=True)
        for fid, player_games in per_player.items():
            path = out_dir / f"fide-{fid}-{tournament_id}.pgn"
            path.write_text("\n\n".join(player_games) + "\n", encoding="utf-8")

    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bulk-fetch tournament PGN from Chess-Results and split per Chinese player."
    )
    parser.add_argument("--sources", type=pathlib.Path, default=SOURCES_CSV)
    parser.add_argument("--category", default="", help="filter sources CSV by category")
    parser.add_argument("--tournament-id", action="append", default=[], help="explicit tnr ID; repeatable")
    parser.add_argument("--neighbor-window", type=int, default=0, help="also probe IDs within +/-N of each source")
    parser.add_argument("--max-events", type=int, default=0, help="0 = no limit")
    parser.add_argument("--overwrite", action="store_true", help="refetch even if files already exist")
    parser.add_argument("--workers", type=int, default=3, help="parallel download workers")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--private-root", type=pathlib.Path, help="private run directory for raw FIDE evidence")
    parser.add_argument(
        "--full-archive",
        action="store_true",
        help="also archive the complete tournament PGN under data/generated/chess-results-event-pgn/",
    )
    parser.add_argument(
        "--defer-status-rebuild",
        action="store_true",
        help="do not rewrite the derived PGN status index; cloud snapshot rebuild will regenerate it",
    )
    args = parser.parse_args()

    ids = selected_tournament_ids(
        args.sources, args.category, args.tournament_id,
        args.neighbor_window, args.max_events,
    )

    if not ids:
        print(json.dumps({"error": "no tournament IDs to fetch"}, ensure_ascii=False, indent=2))
        return 1

    mode = "显式批次" if args.tournament_id else "来源表队列"
    print(f"PGN 队列：{len(ids)} 场（{mode}）。", file=sys.stderr, flush=True)

    print(f"Loading registry + aliases …", file=sys.stderr)
    china_ids = load_china_fide_ids()
    names = load_name_index()
    print(
        f"Registry: {len(china_ids)} CHN FIDE IDs, "
        f"{len(names)} name aliases ready.",
        file=sys.stderr,
    )

    stats = {
        "events": len(ids),
        "eventsWithGames": 0,
        "eventsSkippedExisting": 0,
        "eventsEmpty": 0,
        "eventsError": 0,
        "eventsSourceUnavailable": 0,
        "games": 0,
        "gamesAssigned": 0,
        "gamesUnassigned": 0,
        "playersWritten": 0,
        "errors": [],
    }
    outcomes: dict[str, dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                process_event,
                tid,
                china_ids,
                names,
                STATIC_PGN_ROOT / "chess-results",
                args.overwrite,
                args.dry_run,
                None,
                args.full_archive,
                args.private_root,
            ): tid
            for tid in ids
        }
        for future in as_completed(futures):
            tid = futures[future]
            try:
                res = future.result()
            except Exception as exc:
                stats["errors"].append(f"tnr{tid}: {exc}")
                stats["eventsError"] += 1
                outcomes[tid] = {"status": "fetch-failed", "errorCode": type(exc).__name__}
                continue

            status = res["status"]
            if status == "skipped_existing":
                stats["eventsSkippedExisting"] += 1
                outcomes[tid] = {"status": "archive-present"}
            elif status == "empty":
                stats["eventsEmpty"] += 1
                outcomes[tid] = {
                    "status": "empty-response",
                    "errorCode": "SOURCE_PGN_EMPTY",
                    "via": res.get("archiveSource") or "chess-results",
                    **({"fideEventID": res["fideEventID"]} if res.get("fideEventID") else {}),
                }
            elif status == "error":
                stats["eventsError"] += 1
                stats["errors"].append(f"tnr{tid}: {res['error']}")
                outcomes[tid] = {
                    "status": "fetch-failed",
                    "errorCode": source_error_code(res.get("error"), "SOURCE_PGN_FETCH_FAILED"),
                    "via": res.get("archiveSource") or "chess-results",
                    **({"fideEventID": res["fideEventID"]} if res.get("fideEventID") else {}),
                }
            elif status == "source_unavailable":
                stats["eventsSourceUnavailable"] += 1
                outcomes[tid] = {
                    "status": "not-published",
                    "errorCode": res["error"] or "SOURCE_PGN_NOT_PUBLISHED",
                    "via": res.get("archiveSource") or "chess-results",
                    **({"fideEventID": res["fideEventID"]} if res.get("fideEventID") else {}),
                }
            else:
                stats["eventsWithGames"] += 1
                outcomes[tid] = {
                    "status": "fetched",
                    "games": res["games"],
                    "via": res.get("archiveSource") or "chess-results",
                    **({"fideEventID": res["fideEventID"]} if res.get("fideEventID") else {}),
                }
                stats["games"] += res["games"]
                stats["gamesAssigned"] += res["assigned"]
                stats["gamesUnassigned"] += res["unassigned"]
                stats["playersWritten"] += res["players"]
                print(
                    f"tnr{tid}: {res['games']} games, {res['players']} CHN players, "
                    f"assigned={res['assigned']} unassigned={res['unassigned']}",
                    file=sys.stderr,
                )

    attempted_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    if not args.dry_run:
        for tid, outcome in outcomes.items():
            write_event_attempt(EVENT_ATTEMPT_ROOT, tid, attempted_at, outcome)
            record_stage_event(
                stage="pgn",
                status=str(outcome.get("status") or "unknown"),
                target_id=tid,
                error_code=str(outcome.get("errorCode") or ""),
                detail={
                    k: outcome[k]
                    for k in ("via", "fideEventID", "games")
                    if k in outcome
                } or None,
            )

    if not args.dry_run and not args.defer_status_rebuild:
        previous = _read_json(COLLECTION_STATUS)
        events = previous.get("events") if isinstance(previous.get("events"), dict) else {}
        for tid, outcome in outcomes.items():
            events[tid] = {"tournamentID": tid, "attemptedAt": attempted_at, **outcome}
        write_json(COLLECTION_STATUS, {
            "schemaVersion": 1,
            "updatedAt": attempted_at,
            "events": dict(sorted(events.items())),
        }, ensure_ascii=False, indent=2)

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    # A structured event is not eligible for a complete batch until its full
    # tournament archive exists.  Missing/unavailable PGN stays resumable.
    return 4 if stats["eventsEmpty"] or stats["eventsError"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
