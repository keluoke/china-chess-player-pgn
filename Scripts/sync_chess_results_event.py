#!/usr/bin/env python3
"""Fetch one or more Chess-Results events by tnr ID.

This is the user-facing entry point for pasted tnr links. Collection is a
persistent page-task pipeline: every successfully fetched page is written to
the private raw store *before* parsing, every parsed page is checkpointed,
and a failing target is isolated and recorded instead of aborting the batch.
Deterministic structure errors never trigger network retries; a parser update
replays the private raw pages offline (``--replay``) with zero source access.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import hashlib
import html
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable

from apply_aliases_to_registry import sanitize_person_name
from audit_parser_replay import assess_target_evidence
from evidence_store import EvidenceStore
from fetch_event_pgn import (
    EVENT_ATTEMPT_ROOT,
    EVENT_PGN_ARCHIVE,
    fide_event_id_for,
    pgn_source_eligibility,
    source_explicitly_omits_pgn,
)
from event_targeting import DISCOVERY_POOL
from request_telemetry import record_http_request, record_stage_event, telemetry_scope
from source_http import SourceHTTPError, fetch_bytes
from source_policy import (
    chess_results_release_policy,
    local_state_root,
    require_chess_results_publication,
)


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC_OUTPUT = ROOT / "data" / "generated" / "chess-results-event-details"
EVENT_QUEUE = ROOT / "data" / "generated" / "audit" / "domestic-event-queue.json"
CAPTURE_STATE = local_state_root() / "chess-results" / "capture-state.json"
USER_AGENT = "ChinaChessPlayerPGN/EventDetailSync"

# v9: v8 plus future-event queue gating, exact ``Date`` table parsing and
# semantic empty-pairing detection. Scheduled events no longer consume source
# requests or become false parser-layout quarantines before their end date.
# Bumping the version releases affected targets for one evidence-backed retry;
# cached starting-rank pages are replayed locally before any missing page is
# requested.
PARSER_VERSION = "chess-results-v9"
TOURNAMENT_DETAILS_ART = -1
QUARANTINE_DAYS = 7
STRUCTURE_QUARANTINE_THRESHOLD = 2

# Deterministic structure error codes: retrying the same page over the network
# is pointless; they need a parser update (offline replay) or human review.
STRUCTURAL_ERROR_CODES = {
    "EVENT_EMPTY",
    "PAIRINGS_NOT_PUBLISHED",
    "TEAM_FORMAT_UNSUPPORTED",
    "EVENT_FORMAT_UNSUPPORTED",
    "PARSER_LAYOUT_CHANGED",
    "ROUND_COUNT_UNKNOWN",
    "VALIDATION_REGRESSION",
    "PAIRING_REFS_MISSING",
    "PAIRING_REFS_OUTSIDE_ROSTER",
}


class EventCaptureError(RuntimeError):
    """A structured per-target failure that never aborts the whole batch."""

    def __init__(self, code: str, message: str, *, failed_page: str | None = None, structural: bool = True):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.failed_page = failed_page
        self.structural = structural


def clean(value: Any) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split()).strip()


def normalized_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean(value).casefold())


def normalized_pairing_name(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", clean(value).casefold())


NON_PLAYER_PAIRING_NAMES = {"bye", "notpaired"}


@dataclass
class Cell:
    text: str
    links: list[str] = field(default_factory=list)


class TableParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.tables: list[list[list[Cell]]] = []
        self.h2s: list[str] = []
        self.h3s: list[str] = []
        self.links: list[str] = []
        self.text_parts: list[str] = []
        self._table: list[list[Cell]] | None = None
        self._row: list[Cell] | None = None
        self._cell_text: list[str] | None = None
        self._cell_links: list[str] = []
        self._h2: list[str] | None = None
        self._h3: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell_text = []
            self._cell_links = []
        elif tag == "a" and values.get("href"):
            absolute = urllib.parse.urljoin(self.base_url, html.unescape(values["href"]))
            self.links.append(absolute)
            if self._cell_text is not None:
                self._cell_links.append(absolute)
        elif tag == "h2":
            self._h2 = []
        elif tag == "h3":
            self._h3 = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell_text is not None and self._row is not None:
            self._row.append(Cell(clean(" ".join(self._cell_text)), list(self._cell_links)))
            self._cell_text = None
            self._cell_links = []
        elif tag == "tr" and self._row is not None and self._table is not None:
            if any(cell.text for cell in self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None
        elif tag == "h2" and self._h2 is not None:
            value = clean(" ".join(self._h2))
            if value:
                self.h2s.append(value)
            self._h2 = None
        elif tag == "h3" and self._h3 is not None:
            value = clean(" ".join(self._h3))
            if value:
                self.h3s.append(value)
            self._h3 = None

    def handle_data(self, data: str) -> None:
        if clean(data):
            self.text_parts.append(data)
        if self._cell_text is not None:
            self._cell_text.append(data)
        if self._h2 is not None:
            self._h2.append(data)
        if self._h3 is not None:
            self._h3.append(data)


def parse_html(body: str, base_url: str) -> TableParser:
    parser = TableParser(base_url)
    parser.feed(body)
    return parser


FIDE_EVENT_URL_RE = re.compile(
    r"^https://ratings\.fide\.com/tournament_information\.phtml\?event=(\d+)$",
    re.IGNORECASE,
)


def extract_fide_event_id(*parsers: TableParser) -> str:
    """Return the one unambiguous FIDE event ID linked by Chess-Results.

    The ID is a cross-source join key, not permission to assume that a PGN
    exists. Multiple conflicting IDs fail closed and leave the supplement
    disabled for that event.
    """
    event_ids = {
        match.group(1)
        for parser in parsers
        for link in parser.links
        if (match := FIDE_EVENT_URL_RE.fullmatch(link))
    }
    return next(iter(event_ids)) if len(event_ids) == 1 else ""


DATE_TOKEN = r"(?:20\d{2}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]20\d{2})"


def normalize_event_date(value: str) -> str:
    numbers = [int(part) for part in re.split(r"[./-]", clean(value))]
    if len(numbers) != 3:
        return ""
    if numbers[0] >= 1900:
        year, month, day = numbers
    else:
        day, month, year = numbers
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return ""


def extract_event_dates(*parsers: TableParser) -> tuple[str, str]:
    """Extract only explicitly labelled event dates, never upload timestamps."""
    for parser in parsers:
        for table in parser.tables:
            for row in table:
                if len(row) < 2:
                    continue
                label = clean(row[0].text).casefold().rstrip(":：")
                if label not in {"date", "tournament date", "event date", "赛事日期", "比赛日期"}:
                    continue
                value = clean(row[1].text)
                range_match = re.fullmatch(
                    rf"({DATE_TOKEN})\s*(?:to|until|[-–—至])\s*({DATE_TOKEN})",
                    value,
                    re.IGNORECASE,
                )
                if range_match:
                    return normalize_event_date(range_match.group(1)), normalize_event_date(range_match.group(2))
                if re.fullmatch(DATE_TOKEN, value):
                    normalized = normalize_event_date(value)
                    return normalized, normalized

    text = clean(" ".join(part for parser in parsers for part in parser.text_parts))
    range_match = re.search(
        rf"(?:tournament\s+dates?|event\s+dates?|赛事日期|比赛日期)\s*[:：]?\s*"
        rf"({DATE_TOKEN})\s*(?:to|until|[-–—至])\s*({DATE_TOKEN})",
        text,
        re.IGNORECASE,
    )
    if range_match:
        return normalize_event_date(range_match.group(1)), normalize_event_date(range_match.group(2))

    def labelled(labels: str) -> str:
        match = re.search(rf"(?:{labels})\s*[:：]?\s*({DATE_TOKEN})", text, re.IGNORECASE)
        return normalize_event_date(match.group(1)) if match else ""

    date_begin = labelled(r"start\s+date|date\s+begin|begin|beginn|开始日期")
    date_end = labelled(r"end\s+date|date\s+end|ende|结束日期")
    single = labelled(r"tournament\s+date|event\s+date|赛事日期|比赛日期")
    return date_begin or single, date_end or single

ROUND_DATE_RE = re.compile(rf"\bRound\s+(\d{{1,2}})\s+on\s+({DATE_TOKEN})(?![\d./-])", re.IGNORECASE)


def round_date_range(expected_rounds: int, round_pages: list[TableParser]) -> tuple[str, str]:
    """Use the complete, chronological schedule of the parsed round pages only."""
    dates: dict[int, set[str]] = {}
    for parser in round_pages:
        for match in ROUND_DATE_RE.finditer(clean(" ".join(parser.text_parts))):
            number = int(match.group(1))
            if 1 <= number <= expected_rounds:
                dates.setdefault(number, set()).add(normalize_event_date(match.group(2)))
    ordered = []
    for number in range(1, expected_rounds + 1):
        values = dates.get(number, set())
        if len(values) != 1 or "" in values:
            return "", ""
        ordered.append(next(iter(values)))
    if not ordered or ordered != sorted(ordered):
        return "", ""
    return ordered[0], ordered[-1]



def page_url(tournament_id: str, art: int, round_no: int | None) -> str:
    if art == TOURNAMENT_DETAILS_ART:
        params = {"lan": "1", "art": "0", "turdet": "YES"}
        return f"https://chess-results.com/tnr{tournament_id}.aspx?{urllib.parse.urlencode(params)}"
    # zeilen=99999 disables Swiss-Manager pagination: without it, player lists
    # and standings of large events silently truncate at ~150 rows while round
    # pages still show every board (the tnr1213322 lesson). The alias collector
    # already used it; the event collector must stay in sync.
    params = {"lan": "1", "art": str(art), "zeilen": "99999"}
    if round_no is not None:
        params["rd"] = str(round_no)
    return f"https://chess-results.com/tnr{tournament_id}.aspx?{urllib.parse.urlencode(params)}"


# --- private per-page raw store ---------------------------------------------


class PageStore:
    """Atomic per-page raw persistence with resume across runs.

    Every HTTP-successful body is saved *before* parsing so a parser failure
    always leaves offline-reproducible evidence. ``extra_roots`` point at the
    raw directories of previous runs; cached pages are copied forward so the
    current run directory stays self-contained and no successful page is ever
    re-requested.
    """

    def __init__(
        self,
        root: pathlib.Path | None,
        extra_roots: list[pathlib.Path],
        *,
        offline: bool = False,
        reuse_cache: bool = True,
        max_age_seconds: int | None = None,
        failed_page: str | None = None,
        evidence_store: EvidenceStore | None = None,
        retention_class: str = "live-intermediate",
    ):
        self.root = root
        self.reuse_cache = reuse_cache
        self.extra_roots = [path for path in extra_roots if path and path.is_dir()] if reuse_cache else []
        self.offline = offline
        self.max_age_seconds = max_age_seconds
        self.failed_page = failed_page
        self.evidence_store = evidence_store
        self.retention_class = retention_class

    def _meta_path(self, root: pathlib.Path, tournament_id: str) -> pathlib.Path:
        return root / f"tnr{tournament_id}" / "pages.json"

    def _read_meta(self, root: pathlib.Path, tournament_id: str) -> dict[str, Any]:
        try:
            payload = json.loads(self._meta_path(root, tournament_id).read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def load(self, tournament_id: str, kind: str, expected_request_url: str | None = None) -> tuple[str, str] | None:
        roots = ([self.root] if self.root else []) + self.extra_roots
        for root in roots:
            target = root / f"tnr{tournament_id}" / f"{kind}.html.gz"
            if not target.is_file():
                continue
            meta = self._read_meta(root, tournament_id).get(kind) or {}
            if expected_request_url and str(meta.get("requestURL") or "") != expected_request_url:
                # The cached page was fetched with different request
                # parameters (e.g. before zeilen=99999 disabled pagination):
                # a truncated page must never satisfy a resume.
                continue
            try:
                body = gzip.decompress(target.read_bytes()).decode("utf-8", errors="replace")
            except (OSError, EOFError):
                continue
            raw = body.encode("utf-8")
            if meta.get("sha256") != hashlib.sha256(raw).hexdigest() or meta.get("bytes") != len(raw):
                if self.offline:
                    raise EventCaptureError("PAGE_CACHE_CORRUPT", "本地缓存哈希不一致；原档保留，请在线检查更新。", failed_page=kind, structural=False)
                continue
            if not self.offline and self.max_age_seconds is not None:
                stamp = parse_timestamp(meta.get("fetchedAt"))
                ttl = min(self.max_age_seconds, 6 * 3600) if kind == self.failed_page else self.max_age_seconds
                if stamp is None or (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds() >= ttl:
                    continue
            url = str(meta.get("url") or page_url(tournament_id, 0, None))
            if self.root and root != self.root:
                self.save(tournament_id, kind, url, body, request_url=str(meta.get("requestURL") or ""), fetched_at=meta.get("fetchedAt"))
            if self.evidence_store is not None:
                record_http_request(
                    provider="chess-results",
                    url=expected_request_url or url,
                    method="GET",
                    purpose="event-detail-cache",
                    target_id=tournament_id,
                    cache_hit=True,
                    byte_count=len(raw),
                    outcome="cache-hit",
                    db_path=self.evidence_store.root.parent / "telemetry" / "telemetry.sqlite",
                )
            return body, url
        # Fallback to independent content-addressed evidence store when run
        # directories were rotated/pruned. Never read cache on --force-source.
        if self.evidence_store is not None and (self.offline or self.reuse_cache):
            try:
                stored = self.evidence_store.get_latest(
                    "chess-results-event",
                    tournament_id,
                    kind,
                    expected_request_url=None if self.offline else expected_request_url,
                    max_age_seconds=None if self.offline else self.max_age_seconds,
                )
            except Exception as exc:
                if self.offline:
                    raise EventCaptureError(
                        "PAGE_CACHE_CORRUPT",
                        f"证据仓校验失败：{exc}",
                        failed_page=kind,
                        structural=False,
                    ) from exc
                stored = None
            if stored is not None:
                body = stored["body"].decode("utf-8", errors="replace")
                url = stored["url"] or page_url(tournament_id, 0, None)
                if self.root:
                    self.save(
                        tournament_id,
                        kind,
                        url,
                        body,
                        request_url=stored["requestURL"],
                        fetched_at=stored["fetchedAt"],
                        persist_evidence=False,
                    )
                record_http_request(
                    provider="chess-results",
                    url=stored["requestURL"] or url,
                    method="GET",
                    purpose="event-evidence-store-cache",
                    target_id=tournament_id,
                    cache_hit=True,
                    byte_count=stored["bytes"],
                    outcome="cache-hit",
                    db_path=self.evidence_store.root.parent / "telemetry" / "telemetry.sqlite",
                )
                return body, url
        return None

    def save(
        self,
        tournament_id: str,
        kind: str,
        url: str,
        body: str,
        *,
        request_url: str = "",
        fetched_at: str | None = None,
        persist_evidence: bool = True,
    ) -> dict[str, Any]:
        content = body.encode("utf-8")
        effective_fetched = fetched_at or now_iso()
        effective_request = request_url or url
        entry = {
            "url": url,
            "requestURL": effective_request,
            "sha256": hashlib.sha256(content).hexdigest(),
            "bytes": len(content),
            "fetchedAt": effective_fetched,
        }
        if persist_evidence and self.evidence_store is not None:
            try:
                self.evidence_store.put(
                    source_type="chess-results-event",
                    target_id=tournament_id,
                    page_kind=kind,
                    body=content,
                    request_url=effective_request,
                    final_url=url,
                    fetched_at=effective_fetched,
                    parser_version=PARSER_VERSION,
                    run_id=self.root.parent.parent.name if self.root and len(self.root.parents) >= 2 else "",
                    retention_class=self.retention_class,
                )
            except Exception as exc:  # noqa: BLE001 - evidence mirror must not abort capture
                print(
                    f"WARNING: 证据仓写入失败 tnr{tournament_id}/{kind}: {type(exc).__name__}: {str(exc)[:180]}",
                    file=sys.stderr,
                )
                record_stage_event(
                    stage="capture",
                    status="evidence-warning",
                    target_id=tournament_id,
                    error_code="EVIDENCE_STORE_WRITE_FAILED",
                    detail={"pageKind": kind, "error": str(exc)[:180]},
                    db_path=self.evidence_store.root.parent / "telemetry" / "telemetry.sqlite",
                )
        if self.root is None:
            return entry
        root = self.root / f"tnr{tournament_id}"
        root.mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)
        target = root / f"{kind}.html.gz"
        tmp = root / f".{kind}.{os.getpid()}.tmp"
        with tmp.open("wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=9, mtime=0) as handle:
                handle.write(content)
        os.replace(tmp, target)
        target.chmod(0o600)
        meta = self._read_meta(self.root, tournament_id)
        meta[kind] = entry
        write_private_json(self._meta_path(self.root, tournament_id), meta)
        return entry


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


# --- page fetch --------------------------------------------------------------


def _extract_details_form(html_text: str, base_url: str) -> tuple[str, dict[str, str], str] | None:
    """Extract ASP.NET action URL, hidden fields, and cb_alleDetails submit label."""
    m_tag = re.search(r'<input\b[^>]*name=["\']cb_alleDetails["\'][^>]*>', html_text, re.I)
    if not m_tag:
        return None
    from html import unescape as _html_unescape
    from sync_static_pgn import FormParser
    parser = FormParser(base_url)
    parser.feed(html_text)
    action_url = parser.action_url or base_url
    fields = dict(parser.fields)
    if not fields.get("__VIEWSTATE") and not action_url:
        return None
    m_val = re.search(r'value=["\']([^"\']*)["\']', m_tag.group(0), re.I)
    btn_val = _html_unescape(m_val.group(1)) if m_val else "Show tournament details"
    return action_url, fields, btn_val


def expand_tournament_details_body(
    tournament_id: str,
    html_text: str,
    base_url: str,
    timeout: float,
    retries: int,
) -> tuple[str, str] | None:
    """POST cb_alleDetails to expand collapsed >5-day historical metadata (P2B-0A)."""
    extracted = _extract_details_form(html_text, base_url)
    if extracted is None:
        return None
    action_url, fields, btn_val = extracted
    fields["cb_alleDetails"] = btn_val
    body = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        action_url,
        data=body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Encoding": "identity",
            "Referer": base_url,
        },
        method="POST",
    )

    def validate(raw: bytes, _headers: Any) -> None:
        sample = raw[:20000].lower()
        if b"<html" not in sample and b"<table" not in sample:
            raise SourceHTTPError("SOURCE_UNEXPECTED_CONTENT_TYPE", f"tnr{tournament_id} 展开详情返回非 HTML。")

    raw, final_url, headers = fetch_bytes(
        request,
        timeout=timeout,
        retries=retries,
        expected_types=("text/html", "application/xhtml+xml"),
        validator=validate,
    )
    decoded = raw.decode(headers.get_content_charset() or "utf-8", errors="replace")
    if len(decoded) < 200 or ("<h2" not in decoded.lower() and "<table" not in decoded.lower()):
        return None
    return decoded, final_url


def fetch_page_body(tournament_id: str, art: int, round_no: int | None, timeout: float, retries: int) -> tuple[str, str]:
    url = page_url(tournament_id, art, round_no)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "identity"},
    )

    def validate(body: bytes, _headers: Any) -> None:
        sample = body[:20000].lower()
        if b"<html" not in sample and b"<table" not in sample:
            raise SourceHTTPError("SOURCE_UNEXPECTED_CONTENT_TYPE", f"tnr{tournament_id} 返回内容不像 HTML 页面。")

    raw, final_url, headers = fetch_bytes(
        request,
        timeout=timeout,
        retries=retries,
        expected_types=("text/html", "application/xhtml+xml"),
        validator=validate,
    )
    return raw.decode(headers.get_content_charset() or "utf-8", errors="replace"), final_url


# --- table parsing -----------------------------------------------------------


def find_table(parser: TableParser, required: set[str]) -> list[list[Cell]]:
    for table in parser.tables:
        if not table:
            continue
        headers = {normalized_header(cell.text) for cell in table[0]}
        if required.issubset(headers):
            return table
    return []


def data_row_count(parser: TableParser) -> int:
    return sum(max(0, len(table) - 1) for table in parser.tables)


def pairing_data_row_count(parser: TableParser) -> int:
    """Count rows only in a semantically recognizable pairing table.

    Chess-Results still renders navigation and tournament-detail tables when a
    requested round has not been published. Counting every table made those
    scheduled empty pages look like parser regressions.
    """
    for table in parser.tables:
        for header_index, row in enumerate(table):
            headers = {normalized_header(cell.text) for cell in row}
            has_sides = {"white", "black"}.issubset(headers)
            has_result = "result" in headers or "res" in headers
            has_board = bool(headers & {"bo", "board", "no"})
            if has_sides and has_result and has_board:
                return sum(1 for candidate in table[header_index + 1:] if any(cell.text for cell in candidate))
    return 0


def cell_map(table: list[list[Cell]], row: list[Cell]) -> dict[str, Cell]:
    headers = [normalized_header(cell.text) for cell in table[0]]
    result: dict[str, Cell] = {}
    for index, header in enumerate(headers):
        if header and index < len(row):
            result.setdefault(header, row[index])
    return result


def player_number(cell: Cell | None) -> str:
    if cell is None:
        return ""
    for link in cell.links:
        values = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        if values.get("snr"):
            return values["snr"][0]
    return ""


def find_player_table(parser: TableParser) -> list[list[Cell]]:
    # Domestic youth and master events often publish only ``No. / Name /
    # Club``.  The serial number is still a stable join key for standings and
    # pairings, so the absence of a FIDE ID/rating must not turn a perfectly
    # usable individual event into a false layout failure.
    for required in ({"name", "fideid"}, {"name", "rtg"}, {"name", "fed"}, {"no", "name"}, {"sno", "name"}):
        table = find_table(parser, required)
        if table:
            return table
    return []


def parse_players(parser: TableParser) -> dict[str, dict[str, str]]:
    table = find_player_table(parser)
    result: dict[str, dict[str, str]] = {}
    for row in table[1:]:
        values = cell_map(table, row)
        name_cell = values.get("name")
        number = clean((values.get("no") or values.get("sno") or Cell("")).text) or player_number(name_cell)
        if not number or name_cell is None:
            continue
        result[number] = {
            "playerNo": number,
            "name": name_cell.text,
            "chineseName": sanitize_person_name((values.get("typ") or values.get("gr") or Cell("")).text),
            "fideID": re.sub(r"\D", "", clean((values.get("fideid") or Cell("")).text)),
            "federation": clean((values.get("fed") or Cell("")).text),
            "rating": clean((values.get("rtg") or Cell("")).text),
            "club": clean((values.get("clubcity") or values.get("club") or Cell("")).text),
        }
    return result


def parse_standings(parser: TableParser, players: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    table = find_table(parser, {"rk", "name", "pts"})
    result: list[dict[str, Any]] = []
    for row in table[1:]:
        values = cell_map(table, row)
        number = clean((values.get("sno") or values.get("no") or Cell("")).text)
        name = clean((values.get("name") or Cell("")).text)
        if not number or not name:
            continue
        known = players.get(number, {})
        tie_breaks = [cell.text for key, cell in values.items() if key.startswith("tb") and cell.text]
        result.append({
            "rank": clean((values.get("rk") or Cell("")).text),
            "playerNo": number,
            "name": name,
            "chineseName": sanitize_person_name((values.get("gr") or Cell("")).text) or known.get("chineseName", ""),
            "fideID": known.get("fideID", ""),
            "federation": clean((values.get("fed") or Cell("")).text) or known.get("federation", ""),
            "rating": clean((values.get("rtg") or Cell("")).text) or known.get("rating", ""),
            "club": clean((values.get("clubcity") or Cell("")).text) or known.get("club", ""),
            "score": clean((values.get("pts") or Cell("")).text),
            "tieBreaks": tie_breaks,
        })
    return result


def parse_team_standings(parser: TableParser) -> list[dict[str, Any]]:
    """Parse the team ranking table exposed at ``art=0``.

    Team events use the same endpoint as an individual starting list, but the
    table is a final team ranking (``Rk. / SNo / Team / …``).  The individual
    roster lives at art=15/16 and must not be used as the denominator for the
    team ranking validation.
    """
    table = find_table(parser, {"rk", "team"})
    result: list[dict[str, Any]] = []
    for row in table[1:]:
        values = cell_map(table, row)
        # Some team crosstables omit a serial-number column entirely.  Their
        # displayed rank is the only stable row key available from the source.
        number = clean((values.get("sno") or values.get("no") or values.get("rk") or Cell("")).text)
        name = clean((values.get("team") or Cell("")).text)
        if not number or not name:
            continue
        tie_breaks = [cell.text for key, cell in values.items() if key.startswith("tb") and cell.text]
        result.append({
            "rank": clean((values.get("rk") or Cell("")).text),
            # ``playerNo`` remains the schema's stable standing-row key.  In
            # team events it is the source's team serial number, not a player
            # FIDE number.
            "playerNo": number,
            "name": name,
            "chineseName": "",
            "fideID": "",
            "federation": clean((values.get("fed") or Cell("")).text),
            "rating": clean((values.get("rtg") or Cell("")).text),
            "club": name,
            # Team pages commonly expose match points as TB1 instead of Pts.
            "score": clean((values.get("pts") or values.get("tb1") or Cell("")).text),
            "tieBreaks": tie_breaks,
        })
    return result


def roster_number_for_name(name: str, players: dict[str, dict[str, str]]) -> str:
    """Return a roster number only when the normalized name is unambiguous."""
    wanted = normalized_pairing_name(name)
    if not wanted or wanted in NON_PLAYER_PAIRING_NAMES:
        return ""
    matches = {
        number
        for number, player in players.items()
        if wanted in {
            normalized_pairing_name(player.get("name", "")),
            normalized_pairing_name(player.get("chineseName", "")),
        }
    }
    return next(iter(matches)) if len(matches) == 1 else ""


def pairing_side(number: str, name: str, chinese_name: str, players: dict[str, dict[str, str]]) -> dict[str, str]:
    if normalized_pairing_name(name) in NON_PLAYER_PAIRING_NAMES:
        number = ""
    number = number or roster_number_for_name(name, players)
    known = players.get(number, {})
    return {
        key: value for key, value in {
            "playerNo": number,
            "name": name,
            "chineseName": sanitize_person_name(chinese_name) or known.get("chineseName", ""),
            "fideID": known.get("fideID", ""),
        }.items() if value
    }


def _pairing_indices(headers: list[str]) -> dict[str, int] | None:
    """Semantic column mapping for pairing tables.

    Chess-Results repeats No./Gr/Pts headers on both sides of the board; a
    plain header dict loses the second side. We map columns by position
    relative to the White/Black/Result anchors instead of hard-coding column
    numbers, so shifted layouts (missing title column, extra tie-break) still
    parse.
    """
    def index_of(name: str) -> int:
        return headers.index(name) if name in headers else -1

    board = index_of("bo")
    white = index_of("white")
    black = index_of("black")
    result = index_of("result")
    if min(board, white, black, result) < 0 or not (board < white < result < black):
        return None
    numbers = [i for i, h in enumerate(headers) if h in {"no", "snr"}]
    grs = [i for i, h in enumerate(headers) if h in {"gr", "typ"}]
    return {
        "board": board,
        "white": white,
        "black": black,
        "result": result,
        "whiteNo": max([i for i in numbers if i < white], default=-1),
        "blackNo": min([i for i in numbers if i > black], default=-1),
        "whiteGr": next((i for i in grs if white < i < result), -1),
        "blackGr": next((i for i in grs if i > black), -1),
    }


def _parse_pairings_semantic(table: list[list[Cell]], players: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    headers = [normalized_header(cell.text) for cell in table[0]]
    indices = _pairing_indices(headers)
    if indices is None:
        return []

    def cell(row: list[Cell], index: int) -> Cell:
        return row[index] if 0 <= index < len(row) else Cell("")

    result: list[dict[str, Any]] = []
    for row in table[1:]:
        white_cell = cell(row, indices["white"])
        black_cell = cell(row, indices["black"])
        white_no = clean(cell(row, indices["whiteNo"]).text) or player_number(white_cell)
        black_no = clean(cell(row, indices["blackNo"]).text) or player_number(black_cell)
        if not clean(white_cell.text):
            continue
        pgn_cell = row[-1] if len(row) - 1 > max(indices["blackNo"], indices["black"]) else Cell("")
        pgn_url = pgn_cell.links[0] if pgn_cell.links else ""
        result.append({
            "board": clean(cell(row, indices["board"]).text),
            "white": pairing_side(white_no, clean(white_cell.text), clean(cell(row, indices["whiteGr"]).text), players),
            "black": pairing_side(black_no, clean(black_cell.text), clean(cell(row, indices["blackGr"]).text), players),
            "result": clean(cell(row, indices["result"]).text),
            "hasPGN": bool(pgn_cell.text or pgn_url),
            "pgnURL": pgn_url,
        })
    return result


def _parse_pairings_fixed(table: list[list[Cell]], players: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    """Legacy fixed-column layout, kept only as a verified fallback."""
    result: list[dict[str, Any]] = []
    for row in table[1:]:
        if len(row) < 12:
            continue
        white_no = clean(row[1].text)
        black_no = clean(row[11].text)
        pgn_cell = row[12] if len(row) > 12 else Cell("")
        pgn_url = pgn_cell.links[0] if pgn_cell.links else ""
        result.append({
            "board": clean(row[0].text),
            "white": pairing_side(white_no, clean(row[3].text), clean(row[4].text), players),
            "black": pairing_side(black_no, clean(row[9].text), clean(row[10].text), players),
            "result": clean(row[6].text),
            "hasPGN": bool(pgn_cell.text or pgn_url),
            "pgnURL": pgn_url,
        })
    boards = [item["board"] for item in result]
    digits = sum(1 for value in boards if value.isdigit())
    if not result or digits < max(1, len(result) // 2):
        return []
    return result


def parse_pairings(parser: TableParser, players: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    table = find_table(parser, {"bo", "white", "black", "result"})
    if not table:
        return []
    result = _parse_pairings_semantic(table, players)
    if result:
        return result
    return _parse_pairings_fixed(table, players)


def parse_team_pairings(
    parser: TableParser, team_numbers: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Parse a team-match pairing table without treating teams as players."""
    team_numbers = team_numbers or {}
    for table in parser.tables:
        if len(table) < 2:
            continue
        # Team pages can begin with a round caption, followed by the actual
        # header.  Recent pages also render a score as ``Res. : Res.`` rather
        # than a single Result cell.
        for header_index, header_row in enumerate(table[:-1]):
            headers = [normalized_header(cell.text) for cell in header_row]
            team_indices = [index for index, value in enumerate(headers) if value in {"team", "team1", "team2"}]
            if len(team_indices) < 2:
                continue
            result_index = headers.index("result") if "result" in headers else -1
            score_indices = [index for index, value in enumerate(headers) if value in {"result", "res"}]
            if result_index < 0 and len(score_indices) < 2:
                continue
            if result_index >= 0:
                left = max((index for index in team_indices if index < result_index), default=-1)
                right = min((index for index in team_indices if index > result_index), default=-1)
            else:
                # ``No. Team Team Res. : Res.`` names both teams before the
                # two component scores.
                left, right = team_indices[0], team_indices[1]
            if left < 0 or right < 0:
                continue
            board_index = next((index for index, value in enumerate(headers) if value in {"bo", "board", "no"}), -1)
            number_indices = [index for index, value in enumerate(headers) if value in {"no", "sno"}]
            pgn_index = next((index for index, value in enumerate(headers) if value == "pgn"), -1)

            def cell(row: list[Cell], index: int) -> Cell:
                return row[index] if 0 <= index < len(row) else Cell("")

            def side(row: list[Cell], team_index: int, before: bool) -> dict[str, str]:
                team_cell = cell(row, team_index)
                name = clean(team_cell.text)
                candidates = [index for index in number_indices if (index < team_index if before else index > team_index)]
                number_index = max(candidates) if before and candidates else min(candidates) if candidates else -1
                # A leading ``No.`` on team-match pages is normally the
                # match board, not a team serial.  Prefer the validated team
                # ranking mapping whenever it is available.
                number = team_numbers.get(name.casefold(), "") or clean(cell(row, number_index).text) or player_number(team_cell)
                value = {"name": name}
                if number:
                    value["playerNo"] = number
                return {key: val for key, val in value.items() if val}

            rows: list[dict[str, Any]] = []
            for row in table[header_index + 1:]:
                white, black = side(row, left, True), side(row, right, False)
                if not white.get("name") or not black.get("name"):
                    continue
                if result_index >= 0:
                    result = clean(cell(row, result_index).text)
                else:
                    scores = [clean(cell(row, index).text) for index in score_indices]
                    result = f"{scores[0]} - {scores[-1]}" if len(scores) >= 2 else ""
                pgn_cell = cell(row, pgn_index)
                pgn_url = pgn_cell.links[0] if pgn_cell.links else ""
                rows.append({
                    "board": clean(cell(row, board_index).text) if board_index >= 0 else str(len(rows) + 1),
                    "white": white,
                    "black": black,
                    "result": result,
                    "hasPGN": bool(pgn_url),
                    "pgnURL": pgn_url,
                })
            if rows:
                return rows
    return []


def embedded_round_tables(parser: TableParser) -> dict[int, list[list[Cell]]]:
    """Split legacy pages which put every round into a single HTML table.

    Older Chess-Results pages (notably some 2022 domestic events) ignore the
    ``rd`` query parameter and render repeated ``Round N on ...`` labels plus
    a header/data block inside one table.  ``find_table`` intentionally expects
    the first row to be a header, so it cannot consume this layout directly.
    """
    result: dict[int, list[list[Cell]]] = {}
    round_no: int | None = None
    header: list[Cell] | None = None
    rows: list[list[Cell]] = []
    marker = re.compile(r"\bround\s+(\d+)\b", re.IGNORECASE)
    for table in parser.tables:
        for row in table:
            label = clean(" ".join(cell.text for cell in row))
            matched = marker.search(label)
            if matched:
                if round_no is not None and header is not None and rows:
                    result.setdefault(round_no, [header, *rows])
                round_no, header, rows = int(matched.group(1)), None, []
                continue
            headers = {normalized_header(cell.text) for cell in row}
            if round_no is not None and {"bo", "white", "black", "result"}.issubset(headers):
                if header is not None and rows:
                    result.setdefault(round_no, [header, *rows])
                header, rows = row, []
                continue
            if round_no is not None and header is not None:
                rows.append(row)
        if round_no is not None and header is not None and rows:
            result.setdefault(round_no, [header, *rows])
        round_no, header, rows = None, None, []
    return result


def parse_pairings_for_round(
    parser: TableParser, players: dict[str, dict[str, str]], round_no: int
) -> list[dict[str, Any]]:
    """Parse the requested round, including legacy all-rounds-in-one pages."""
    table = embedded_round_tables(parser).get(round_no)
    if table:
        return _parse_pairings_semantic(table, players) or _parse_pairings_fixed(table, players)
    return parse_pairings(parser, players)


def looks_like_team_page(parser: TableParser) -> bool:
    for table in parser.tables:
        if not table:
            continue
        for row in table:
            headers = {normalized_header(cell.text) for cell in row}
            if ({"team", "result"}.issubset(headers) or {"team1", "team2"}.issubset(headers)
                    or ("team" in headers and "res" in headers)):
                return True
    return False


# --- round discovery ---------------------------------------------------------

ROUND_HEADING_PATTERNS = (
    re.compile(r"(?:after|nach)\s+(\d+)\s+round", re.IGNORECASE),
    re.compile(r"(?:rank|standing).*?after\s+round\s+(\d+)", re.IGNORECASE),
    re.compile(r"(?:round|runde|rd\.?)\s*(\d+)\s*(?:/|of|von)\s*(\d+)", re.IGNORECASE),
    re.compile(r"第\s*(\d+)\s*轮"),
)


def rounds_from_headings(parser: TableParser) -> int:
    for heading in parser.h2s:
        for pattern in ROUND_HEADING_PATTERNS:
            match = pattern.search(heading)
            if match:
                return int(match.groups()[-1])
    return 0


def extract_declared_rounds(*parsers: TableParser) -> int:
    """Parse explicit 'Number of rounds' metadata rows from detail/expanded pages (R27)."""
    for parser in parsers:
        for table in parser.tables:
            for row in table:
                if len(row) < 2:
                    continue
                label = clean(row[0].text).lower()
                if re.search(r"number\s+of\s+rounds|anzahl\s+runden|total\s+rounds|轮数", label):
                    m = re.search(r"\b(\d{1,2})\b", clean(row[1].text))
                    if m:
                        val = int(m.group(1))
                        if 1 <= val <= 30:
                            return val
    return 0


def discovered_pairing_rounds(pages: list[TableParser]) -> list[int]:
    """Return sorted unique round numbers linked via art=2/art=3 across all pages (R27)."""
    found: set[int] = set()
    for page in pages:
        for link in page.links:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
            if query.get("art", ["-"])[0] in {"2", "3"} and query.get("rd"):
                try:
                    val = int(query["rd"][0])
                    if 1 <= val <= 30:
                        found.add(val)
                except ValueError:
                    continue
    return sorted(found)


def _parse_score_num(value: Any) -> float | None:
    text = str(value or "").strip().replace("½", ".5").replace(",", ".").replace(" ", "")
    if not text:
        return None
    if text.startswith("."):
        text = "0" + text
    try:
        return float(text)
    except ValueError:
        return None


def _compute_standings_coverage(
    players: dict[str, dict[str, str]],
    standings: list[dict[str, Any]],
    round_rows: list[dict[str, Any]],
    standings_through: int | None,
    source_declared_rounds: int | None,
    standings_page: TableParser | None,
) -> dict[str, Any]:
    """Cross-round standings & result coverage check without fabricating scores (R35)."""
    max_round = max((int(r.get("round") or 0) for r in round_rows), default=0)
    st_map: dict[str, float] = {}
    for row in standings:
        pno = clean(row.get("playerNo"))
        sc = _parse_score_num(row.get("score"))
        if pno and sc is not None:
            st_map[pno] = sc

    min_decided: dict[str, float] = {str(pno): 0.0 for pno in players}
    paired_rounds: list[int] = []
    decided_result_rounds: list[int] = []
    fully_verified_rounds: list[int] = []
    unresolved_single_player_rounds: list[int] = []

    for rrow in sorted(round_rows, key=lambda x: int(x.get("round") or 0)):
        rno = int(rrow.get("round") or 0)
        plist = rrow.get("pairings") or []
        if plist:
            paired_rounds.append(rno)
        has_decided = False
        all_resolved = bool(plist)
        has_unresolved_single = False
        for pr in plist:
            w = pr.get("white") or {}
            b = pr.get("black") or {}
            wno = clean(w.get("playerNo"))
            bno = clean(b.get("playerNo"))
            wname = normalized_pairing_name(w.get("name", ""))
            bname = normalized_pairing_name(b.get("name", ""))
            raw_res = str(pr.get("result") or "").strip()
            norm_res = _norm_decided_result(raw_res)
            is_single = (bool(wno) ^ bool(bno)) or wname in NON_PLAYER_PAIRING_NAMES or bname in NON_PLAYER_PAIRING_NAMES
            if is_single:
                sval = _parse_score_num(raw_res)
                if sval is None:
                    # Empty bye/unpaired score (e.g. 1517391 R5 board 7 bye): unknown, never fabricated.
                    has_unresolved_single = True
                    all_resolved = False
                else:
                    target_no = wno or bno
                    if target_no in min_decided:
                        min_decided[target_no] += sval
                continue
            if norm_res in {"1-0", "+-"}:
                has_decided = True
                if wno in min_decided:
                    min_decided[wno] += 1.0
            elif norm_res in {"0-1", "-+"}:
                has_decided = True
                if bno in min_decided:
                    min_decided[bno] += 1.0
            elif norm_res in {"1/2-1/2", "0.5-0.5"}:
                has_decided = True
                if wno in min_decided:
                    min_decided[wno] += 0.5
                if bno in min_decided:
                    min_decided[bno] += 0.5
            else:
                all_resolved = False
        if has_decided:
            decided_result_rounds.append(rno)
        if has_unresolved_single:
            unresolved_single_player_rounds.append(rno)
        if all_resolved and has_decided:
            fully_verified_rounds.append(rno)

    mismatches: list[dict[str, Any]] = []
    for pno in sorted(min_decided):
        if pno in st_map and min_decided[pno] > st_map[pno] + 1e-6:
            mismatches.append({
                "playerNo": pno,
                "standingScore": st_map[pno],
                "minKnownScore": round(min_decided[pno], 2),
                "maxRound": max_round,
            })

    heading_lag = bool(standings_through and max_round > standings_through)
    standings_lagging = bool(heading_lag or mismatches)
    has_final_heading = bool(
        standings_page is not None
        and any(re.search(r"\bfinal\s+ranking\b", h, re.I) for h in standings_page.h2s)
    )
    target_final_round = max(max_round, int(source_declared_rounds or 0))
    official_finished = bool(
        has_final_heading
        and standings_through
        and standings_through >= target_final_round
        and not standings_lagging
    )
    if not standings:
        coverage = "unknown"
    elif standings_lagging:
        coverage = "partial-lagging"
    else:
        coverage = "complete"
    return {
        "pairedRounds": paired_rounds,
        "decidedResultRounds": decided_result_rounds,
        "fullyVerifiedRounds": fully_verified_rounds,
        "unresolvedSinglePlayerRounds": unresolved_single_player_rounds,
        "standingsThroughRound": standings_through,
        "standingsLagging": standings_lagging,
        "standingsCoverage": coverage,
        "standingsScoreMismatches": mismatches,
        "officialFinished": official_finished,
    }


def _round_page_matches_request(parser: TableParser, tid: str, round_no: int, url: str) -> tuple[bool, str]:
    """Validate that a fetched round page belongs to ``tid`` and matches ``round_no`` (R27)."""
    url_l = (url or "").lower()
    if tid and f"tnr{tid}" not in url_l and not any(f"tnr{tid}" in (lnk or "").lower() for lnk in parser.links):
        return False, "wrong-tournament-or-home-redirect"
    # If the page explicitly announces a round number in h2/h3 headings (excluding
    # "Round X/Y" progress ratios), enforce it.
    explicit_rds: set[int] = set()
    for h in (*parser.h2s, *parser.h3s):
        for m in re.finditer(r"\b(?:round|runde|rd\.?)\s*(\d{1,2})\b(?!\s*/\s*\d)", h, re.I):
            explicit_rds.add(int(m.group(1)))
    if explicit_rds and round_no not in explicit_rds:
        return False, f"round-mismatch:expected={round_no},seen={sorted(explicit_rds)}"
    return True, ""


def rounds_from_links(parser: TableParser) -> int:
    rds = discovered_pairing_rounds([parser])
    return rds[-1] if rds else 0


def discover_rounds(pages: list[TableParser], queue_rounds: int, max_rounds: int) -> tuple[int, dict[str, Any]]:
    """Cross-validate round count from headings, page links (incl. expanded), and queue metadata."""
    heading_rd = max((rounds_from_headings(page) for page in pages), default=0)
    link_rds = discovered_pairing_rounds(pages)
    declared_rd = extract_declared_rounds(*pages)
    candidates: dict[str, Any] = {
        "heading": heading_rd,
        "links": link_rds[-1] if link_rds else 0,
        "discoveredPairingRounds": link_rds,
        "sourceDeclaredRounds": declared_rd or None,
        "queue": max(0, int(queue_rounds or 0)),
    }
    valid = [value for value in (heading_rd, candidates["links"], candidates["queue"]) if 1 <= value <= 30]
    rounds = 0
    if valid:
        for value in (heading_rd, candidates["links"], candidates["queue"]):
            if 1 <= value <= 30:
                rounds = value
                break
    if max_rounds:
        rounds = min(rounds, max_rounds) if rounds else max_rounds
    return rounds, candidates


def team_crosstable_rounds(parser: TableParser) -> int:
    """Infer a round-robin team schedule from a source crosstable.

    These pages omit both round links and an "after N rounds" heading.  The
    numbered opponent columns are nevertheless complete source evidence: an
    N-team round robin has N such columns and N-1 rounds.
    """
    table = find_table(parser, {"rk", "team"})
    if not table:
        return 0
    opponent_columns = [
        cell.text for cell in table[0]
        if clean(cell.text).isdigit() and 1 <= int(clean(cell.text)) <= 100
    ]
    rounds = len(opponent_columns) - 1
    return rounds if 1 <= rounds <= 30 else 0


# --- per-target collection ---------------------------------------------------


@dataclass
class CollectOptions:
    timeout: float = 30
    retries: int = 2
    delay: float = 1.0
    max_rounds: int = 0
    offline: bool = False


class EventCollector:
    """Persistent page-task collection for a single tournament."""

    def __init__(
        self,
        tournament_id: str,
        options: CollectOptions,
        store: PageStore,
        queue_rounds: int = 0,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.tid = tournament_id
        self.options = options
        self.store = store
        self.queue_rounds = queue_rounds
        self.progress = progress or (lambda _payload: None)
        self.pages_fetched = 0
        self.pages_parsed = 0
        self.pages_cached = 0
        self.pages_expected = 0
        self.snapshots: list[dict[str, Any]] = []
        self.title = f"tnr{tournament_id}"
        self._last_raw_html = ""

    def report(self, stage: str, **extra: Any) -> None:
        self.progress({
            "tournamentID": self.tid,
            "stage": stage,
            "title": self.title,
            "pagesExpected": self.pages_expected,
            "pagesFetched": self.pages_fetched,
            "pagesParsed": self.pages_parsed,
            "pagesCached": self.pages_cached,
            "updatedAt": now_iso(),
            **extra,
        })

    def page(self, kind: str, art: int, round_no: int | None = None) -> tuple[TableParser, str, bool]:
        expected_url = page_url(self.tid, art, round_no)
        # Offline replay accepts whatever raw evidence exists; online resume
        # requires the cached page to match today's request parameters so
        # pre-zeilen truncated pages are refetched instead of reused.
        cached = self.store.load(self.tid, kind, None if self.options.offline else expected_url)
        if cached is not None:
            body, url = cached
            self.pages_cached += 1
            body_bytes = body.encode("utf-8")
            if not any(s.get("kind") == kind for s in self.snapshots):
                self.snapshots.append({
                    "kind": kind, "url": url,
                    "sha256": hashlib.sha256(body_bytes).hexdigest(),
                    "bytes": len(body_bytes),
                    "cached": True,
                    "localPrivatePath": f"raw/chess-results/tnr{self.tid}/{kind}.html.gz",
                })
        elif self.options.offline:
            raise EventCaptureError(
                "PAGE_CACHE_MISS",
                f"tnr{self.tid} 离线重放缺少页面 {kind}；请先在线补齐缺页。",
                failed_page=kind,
                structural=False,
            )
        else:
            if self.pages_fetched:
                time.sleep(self.options.delay)
            with telemetry_scope(purpose=f"event-detail:{kind}", target_id=self.tid):
                body, url = fetch_page_body(self.tid, art, round_no, self.options.timeout, self.options.retries)
            # Persist raw evidence *before* parsing: parser failures must be
            # reproducible offline and interrupted runs resume page-by-page.
            entry = self.store.save(self.tid, kind, url, body, request_url=expected_url)
            self.pages_fetched += 1
            self.snapshots.append({
                "kind": kind, "url": url,
                "sha256": entry["sha256"], "bytes": entry["bytes"],
                "localPrivatePath": f"raw/chess-results/tnr{self.tid}/{kind}.html.gz",
            })
        self._last_raw_html = body
        parser = parse_html(body, url)
        self.report("fetching", currentPage=kind)
        return parser, url, cached is not None

    def collect(self) -> dict[str, Any]:
        fetched_at = now_iso()
        self.pages_expected = 3
        self.report("probing")

        # 1. players / format probe: art=0 individual, art=15/16 team lists.
        event_format = "individual-swiss"
        players_page, players_url, _ = self.page("starting-rank", 0)
        team_rankings_page, team_rankings_url = players_page, players_url
        players = parse_players(players_page)
        if not players:
            for art in (15, 16):
                probe_page, probe_url, _ = self.page(f"player-list-art{art}", art)
                probe_players = parse_players(probe_page)
                if probe_players:
                    event_format = "team"
                    players, players_page, players_url = probe_players, probe_page, probe_url
                    break
            else:
                if data_row_count(players_page) < 2:
                    raise EventCaptureError(
                        "EVENT_EMPTY", f"tnr{self.tid} 起始名单为空或赛事未建立。", failed_page="starting-rank"
                    )
                raise EventCaptureError(
                    "PARSER_LAYOUT_CHANGED",
                    f"tnr{self.tid} 起始页有数据表但无法识别棋手名单。",
                    failed_page="starting-rank",
                )
        if not (2 <= len(players) <= 5000):
            raise EventCaptureError(
                "PARSER_LAYOUT_CHANGED", f"tnr{self.tid} 起始名单人数异常：{len(players)}", failed_page="starting-rank"
            )

        # 2. standings.
        standings_page, standings_url, _ = self.page("standings", 1)
        if event_format == "team":
            standings_page, standings_url = team_rankings_page, team_rankings_url
            standings = parse_team_standings(standings_page)
            team_numbers = {
                clean(item.get("name") or "").casefold(): str(item.get("playerNo") or "")
                for item in standings
            }
        else:
            standings = parse_standings(standings_page, players)
            team_numbers = {}
        if not standings:
            if data_row_count(standings_page) < 2:
                raise EventCaptureError(
                    "EVENT_EMPTY", f"tnr{self.tid} 排名页为空。", failed_page="standings"
                )
            raise EventCaptureError(
                "PARSER_LAYOUT_CHANGED", f"tnr{self.tid} 排名页无法解析。", failed_page="standings"
            )
        if event_format != "team" and len(standings) < max(1, int(len(players) * 0.5)):
            raise EventCaptureError(
                "VALIDATION_REGRESSION",
                f"tnr{self.tid} 排名行异常：players={len(players)} standings={len(standings)}",
                failed_page="standings",
            )
        # 3. Independent tournament details.  This canonical-host request is
        # mandatory even when another page happens to expose a FIDE link: the
        # normal pages vary by serving node, while ``turdet=YES`` is the stable
        # metadata contract.  PageStore persists it before parsing and a
        # network failure remains retryable rather than becoming a false
        # "no FIDE Event ID" verdict.
        tournament_details_page, tournament_details_url, details_cached = self.page(
            "tournament-details", TOURNAMENT_DETAILS_ART
        )
        details_raw_html = self._last_raw_html
        self.pages_parsed += 3
        self.title = (
            standings_page.h2s[0] if standings_page.h2s
            else players_page.h2s[0] if players_page.h2s
            else f"tnr{self.tid}"
        )
        date_begin, date_end = extract_event_dates(
            tournament_details_page, players_page, standings_page
        )
        fide_event_id = extract_fide_event_id(tournament_details_page)
        # P2B-0A: Historical (>5d) Chess-Results pages collapse metadata behind
        # cb_alleDetails. Expand cleanly when fideEventID or dateBegin is hidden.
        exp_parser: TableParser | None = None
        details_expanded_cached = self.store.load(self.tid, "tournament-details-expanded", None)
        if details_expanded_cached is not None and (not fide_event_id or not date_begin):
            exp_body, exp_url = details_expanded_cached
            exp_parser = parse_html(exp_body, exp_url)
            exp_fid = extract_fide_event_id(exp_parser)
            exp_db, exp_de = extract_event_dates(exp_parser)
            if exp_fid and not fide_event_id:
                fide_event_id = exp_fid
            if exp_db and not date_begin:
                date_begin, date_end = exp_db, (exp_de or date_end)
        elif details_expanded_cached is not None:
            exp_body, exp_url = details_expanded_cached
            exp_parser = parse_html(exp_body, exp_url)
        elif (
            not self.options.offline
            and (not fide_event_id or not date_begin)
            and re.search(r'name=["\']cb_alleDetails["\']', details_raw_html, re.I)
        ):
            def _try_expand_details(raw_html: str, req_url: str) -> tuple[str, str, TableParser, str, str, str] | None:
                if self.pages_fetched:
                    time.sleep(self.options.delay)
                with telemetry_scope(purpose="event-detail:tournament-details-expand", target_id=self.tid):
                    expanded = expand_tournament_details_body(
                        self.tid, raw_html, req_url,
                        self.options.timeout, self.options.retries,
                    )
                if expanded is None:
                    return None
                exp_body, exp_url = expanded
                exp_entry = self.store.save(
                    self.tid, "tournament-details-expanded", exp_url, exp_body,
                    request_url=req_url,
                )
                self.pages_fetched += 1
                self.snapshots.append({
                    "kind": "tournament-details-expanded", "url": exp_url,
                    "sha256": exp_entry["sha256"], "bytes": exp_entry["bytes"],
                    "localPrivatePath": f"raw/chess-results/tnr{self.tid}/tournament-details-expanded.html.gz",
                })
                ep = parse_html(exp_body, exp_url)
                exp_fid = extract_fide_event_id(ep)
                exp_db, exp_de = extract_event_dates(ep)
                return exp_body, exp_url, ep, exp_fid, exp_db, exp_de

            try:
                exp_res = _try_expand_details(details_raw_html, tournament_details_url)
                exp_parser = exp_res[2] if exp_res else None
                exp_fid = exp_res[3] if exp_res else ""
                exp_db = exp_res[4] if exp_res else ""
                exp_de = exp_res[5] if exp_res else ""
                # If the cached details page had a stale ASP.NET __VIEWSTATE,
                # fetch one fresh tournament-details page and retry expand once.
                if details_cached and (not exp_res or (not exp_fid and not exp_db)):
                    if self.pages_fetched:
                        time.sleep(self.options.delay)
                    fresh_req_url = page_url(self.tid, TOURNAMENT_DETAILS_ART, None)
                    with telemetry_scope(purpose="event-detail:tournament-details-refresh", target_id=self.tid):
                        fresh_body, fresh_url = fetch_page_body(
                            self.tid, TOURNAMENT_DETAILS_ART, None,
                            self.options.timeout, self.options.retries,
                        )
                    fresh_entry = self.store.save(
                        self.tid, "tournament-details", fresh_url, fresh_body,
                        request_url=fresh_req_url,
                    )
                    self.pages_fetched += 1
                    self.snapshots.append({
                        "kind": "tournament-details", "url": fresh_url,
                        "sha256": fresh_entry["sha256"], "bytes": fresh_entry["bytes"],
                        "localPrivatePath": f"raw/chess-results/tnr{self.tid}/tournament-details.html.gz",
                    })
                    if re.search(r'name=["\']cb_alleDetails["\']', fresh_body, re.I):
                        exp_res = _try_expand_details(fresh_body, fresh_url)
                        exp_parser = exp_res[2] if exp_res else exp_parser
                        exp_fid = exp_res[3] if exp_res else ""
                        exp_db = exp_res[4] if exp_res else ""
                        exp_de = exp_res[5] if exp_res else ""
                    else:
                        fp = parse_html(fresh_body, fresh_url)
                        exp_parser = fp
                        exp_fid = extract_fide_event_id(fp)
                        exp_db, exp_de = extract_event_dates(fp)
                if exp_fid:
                    fide_event_id = exp_fid
                if exp_db and not date_begin:
                    date_begin, date_end = exp_db, (exp_de or date_end)
            except SourceHTTPError as exp_exc:
                print(f"WARNING: tnr{self.tid} cb_alleDetails 展开失败（保留未展开页）：{exp_exc}", file=sys.stderr)

        # 4. rounds: separate evidence sources including expanded details (R27).
        all_meta_pages = [standings_page, players_page, tournament_details_page]
        if exp_parser is not None:
            all_meta_pages.append(exp_parser)
        rounds, round_candidates = discover_rounds(
            all_meta_pages, self.queue_rounds, self.options.max_rounds
        )
        source_declared_rounds = round_candidates.get("sourceDeclaredRounds")
        discovered_rds = list(round_candidates.get("discoveredPairingRounds") or [])
        standings_through = int(round_candidates.get("heading") or 0) or None
        empty_or_unplayed_rounds: list[int] = []
        round_conflicts: list[str] = []
        if event_format == "team" and not rounds:
            crosstable_rounds = team_crosstable_rounds(standings_page)
            round_candidates["teamCrosstable"] = crosstable_rounds
            rounds = crosstable_rounds
        status = "complete"
        error_code = ""
        failed_page = ""
        round_rows: list[dict[str, Any]] = []
        dated_round_pages: list[TableParser] = []
        if not rounds:
            status, error_code = "partial", "ROUND_COUNT_UNKNOWN"
        else:
            self.pages_expected = 3 + rounds
            self.report("rounds", rounds=rounds)
            all_rounds_page: TableParser | None = None
            all_rounds_url = ""
            for round_no in range(1, rounds + 1):
                kind = f"round-{round_no}"
                if all_rounds_page is None:
                    round_page, round_url, _ = self.page(kind, 2, round_no)
                    embedded = embedded_round_tables(round_page)
                    if all(number in embedded for number in range(1, rounds + 1)):
                        all_rounds_page, all_rounds_url = round_page, round_url
                        self.pages_expected = 4
                        self.report("rounds", rounds=rounds, legacyCombinedRounds=True)
                else:
                    round_page, round_url = all_rounds_page, all_rounds_url
                req_ok, req_reason = _round_page_matches_request(round_page, self.tid, round_no, round_url)
                if not req_ok:
                    round_conflicts.append(f"round-{round_no}:{req_reason}")
                    failed_page = kind
                    status, error_code = "partial", "ROUND_PAGE_MISMATCH"
                    break
                pairings = (
                    parse_team_pairings(round_page, team_numbers)
                    if event_format == "team"
                    else parse_pairings_for_round(round_page, players, round_no)
                )
                if not pairings:
                    failed_page = kind
                    if looks_like_team_page(round_page):
                        status, error_code = "partial", "TEAM_FORMAT_UNSUPPORTED"
                        event_format = "team"
                    elif pairing_data_row_count(round_page) == 0:
                        status, error_code = "partial", "PAIRINGS_NOT_PUBLISHED"
                    else:
                        status, error_code = "partial", "PARSER_LAYOUT_CHANGED"
                    break
                unknown_refs = sorted({
                    side.get("playerNo")
                    for pairing in pairings
                    for side in (pairing.get("white") or {}, pairing.get("black") or {})
                    if side.get("playerNo")
                } - set(players))
                if unknown_refs and event_format != "team":
                    raise EventCaptureError(
                        "PAIRING_REFS_OUTSIDE_ROSTER",
                        f"tnr{self.tid} 第 {round_no} 轮有 {len(unknown_refs)} 个名单外编号"
                        f"（如 {', '.join(unknown_refs[:8])}）；疑似名单分页截断，禁止作为完整赛事保存。",
                        failed_page=kind,
                    )
                missing_refs = sorted({
                    clean(side.get("name"))
                    for pairing in pairings
                    for side in (pairing.get("white") or {}, pairing.get("black") or {})
                    if (
                        not side.get("playerNo")
                        and normalized_pairing_name(side.get("name", "")) not in NON_PLAYER_PAIRING_NAMES
                    )
                })
                if missing_refs and event_format != "team":
                    raise EventCaptureError(
                        "PAIRING_REFS_MISSING",
                        f"tnr{self.tid} 第 {round_no} 轮有 {len(missing_refs)} 个对阵方无法唯一回查名单"
                        f"（如 {', '.join(missing_refs[:8])}）；禁止作为完整赛事保存。",
                        failed_page=kind,
                    )
                self.pages_parsed += 1
                if not date_begin and not date_end and round_page not in dated_round_pages:
                    dated_round_pages.append(round_page)
                round_rows.append({"round": round_no, "sourceURL": round_url, "pairings": pairings})

            # R27/R35: Probe extra linked/declared round(s) beyond standings heading
            # without fabricating results or discarding verified R1..R_n.
            # For ongoing events, ONLY probe explicitly linked rounds (discovered_rds) —
            # never speculatively hit unlinked future rounds (e.g. 1475608 R6..R9).
            today_iso = dt.date.today().isoformat()
            is_ongoing_event = bool(date_end and date_end > today_iso)
            probe_errors: list[str] = []
            extra_targets: list[int] = []
            if status == "complete" and not self.options.max_rounds and event_format != "team":
                if is_ongoing_event:
                    extra_targets = sorted(r for r in discovered_rds if r > rounds and r <= 30)
                else:
                    max_cand = max(
                        [r for r in discovered_rds if r > rounds]
                        + ([source_declared_rounds] if source_declared_rounds and source_declared_rounds > rounds else []),
                        default=rounds,
                    )
                    for extra_no in range(rounds + 1, min(max_cand, 30) + 1):
                        if extra_no in discovered_rds or (source_declared_rounds and extra_no <= source_declared_rounds):
                            extra_targets.append(extra_no)
            for extra_no in extra_targets:
                ekind = f"round-{extra_no}"
                # Never hit network in offline mode for speculative extra rounds.
                if self.options.offline and self.store.load(self.tid, ekind, None) is None:
                    msg = f"round-{extra_no}:unprobed-offline"
                    probe_errors.append(msg)
                    round_conflicts.append(msg)
                    continue
                try:
                    ep, eurl, _ = self.page(ekind, 2, extra_no)
                except SourceHTTPError as eexc:
                    msg = f"round-{extra_no}:fetch-error:{eexc.code}"
                    probe_errors.append(msg)
                    round_conflicts.append(msg)
                    continue
                req_ok, req_reason = _round_page_matches_request(ep, self.tid, extra_no, eurl)
                if not req_ok:
                    # R35: Wrong tournament / home redirect / wrong round MUST go to
                    # probeErrors + conflicts, NEVER into emptyOrUnplayedRounds!
                    msg = f"round-{extra_no}:{req_reason}"
                    probe_errors.append(msg)
                    round_conflicts.append(msg)
                    continue
                ep_pairings = parse_pairings_for_round(ep, players, extra_no)
                if not ep_pairings:
                    empty_or_unplayed_rounds.append(extra_no)
                    round_conflicts.append(f"round-{extra_no}:empty-or-unplayed")
                    continue
                # Distinguish real decided games from empty/pre-paired tables.
                has_decided = any(_is_decided_result(p.get("result")) for p in ep_pairings)
                if not has_decided:
                    empty_or_unplayed_rounds.append(extra_no)
                    round_conflicts.append(f"round-{extra_no}:paired-only-no-public-results")
                    continue
                # R35: Reuse full roster & missing-ref checks on extra rounds.
                unk = sorted({
                    side.get("playerNo")
                    for pairing in ep_pairings
                    for side in (pairing.get("white") or {}, pairing.get("black") or {})
                    if side.get("playerNo")
                } - set(players))
                if unk:
                    msg = f"round-{extra_no}:refs-outside-roster:{len(unk)}"
                    probe_errors.append(msg)
                    round_conflicts.append(msg)
                    continue
                miss = sorted({
                    clean(side.get("name"))
                    for pairing in ep_pairings
                    for side in (pairing.get("white") or {}, pairing.get("black") or {})
                    if (
                        not side.get("playerNo")
                        and normalized_pairing_name(side.get("name", "")) not in NON_PLAYER_PAIRING_NAMES
                    )
                })
                if miss:
                    msg = f"round-{extra_no}:refs-missing:{len(miss)}"
                    probe_errors.append(msg)
                    round_conflicts.append(msg)
                    continue
                self.pages_parsed += 1
                round_rows.append({"round": extra_no, "sourceURL": eurl, "pairings": ep_pairings})
                rounds = extra_no
        if status == "complete" and not date_begin and not date_end:
            date_begin, date_end = round_date_range(rounds, dated_round_pages)
        if status == "partial" and not round_rows:
            event_format = event_format if event_format == "team" else "standings-only"

        cov = _compute_standings_coverage(
            players, standings, round_rows, standings_through, source_declared_rounds, standings_page
        )
        verified_result_rounds = list(cov["decidedResultRounds"])
        interior_missing = [
            i for i in range(1, max(verified_result_rounds or [0]) + 1)
            if i not in {int(r["round"]) for r in round_rows}
        ]
        if interior_missing:
            round_conflicts.append(f"interior-missing:{interior_missing}")
        if cov["standingsLagging"]:
            round_conflicts.append(
                f"standings-lagging:through={cov['standingsThroughRound']},mismatched={len(cov['standingsScoreMismatches'])}"
            )
        if cov["unresolvedSinglePlayerRounds"]:
            round_conflicts.append(f"unresolved-single-player-score:{cov['unresolvedSinglePlayerRounds']}")
        ev_digest = hashlib.sha256(
            json.dumps(
                sorted((s.get("kind"), s.get("sha256")) for s in self.snapshots),
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest() if self.snapshots else None
        round_evidence = {
            "sourceDeclaredRounds": source_declared_rounds,
            "poolPlannedRounds": self.queue_rounds or None,
            "discoveredPairingRounds": discovered_rds,
            "pairedRounds": cov["pairedRounds"],
            "decidedResultRounds": cov["decidedResultRounds"],
            "fullyVerifiedRounds": cov["fullyVerifiedRounds"],
            "verifiedResultRounds": verified_result_rounds,
            "standingsThroughRound": cov["standingsThroughRound"],
            "standingsLagging": cov["standingsLagging"],
            "standingsCoverage": cov["standingsCoverage"],
            "standingsScoreMismatches": cov["standingsScoreMismatches"],
            "unresolvedSinglePlayerRounds": cov["unresolvedSinglePlayerRounds"],
            "officialFinished": cov["officialFinished"],
            "emptyOrUnplayedRounds": sorted(set(empty_or_unplayed_rounds)),
            "probeErrors": probe_errors if "probe_errors" in locals() else [],
            "conflicts": round_conflicts,
            "evidenceMeta": {
                "pageKinds": sorted({str(s.get("kind") or "") for s in self.snapshots if s.get("kind")}),
                "evidenceSha256": ev_digest,
                "observedAt": fetched_at,
            },
        }

        payload = {
            "schemaVersion": 2,
            "parserVersion": PARSER_VERSION,
            "fetchedAt": fetched_at,
            "source": "Chess-Results",
            "tournamentID": self.tid,
            "sourceName": self.title,
            "dateBegin": date_begin or None,
            "dateEnd": date_end or None,
            "fideEventID": fide_event_id or None,
            "sourceRefs": [{"source": "Chess-Results", "tournamentID": self.tid, "url": standings_url}],
            "coverageScope": "domestic-full",
            "format": event_format,
            "captureStatus": status,
            "captureErrorCode": error_code or None,
            "failedPage": failed_page or None,
            "roundCount": rounds,
            "roundCandidates": round_candidates,
            "roundEvidence": round_evidence,
            "players": list(players.values()),
            "standings": standings,
            "rounds": round_rows,
            "evidence": {"startingRankURL": players_url, "standingsURL": standings_url},
            "sourceSnapshots": self.snapshots,
        }
        self.report("done", status=status, errorCode=error_code or None)
        return payload


# --- cloud merge --------------------------------------------------------------

# Keys that describe this capture run rather than the event itself; they never
# justify re-publishing an otherwise identical payload.
_MERGE_VOLATILE_KEYS = {"fetchedAt", "evidence", "sourceSnapshots", "releasePolicy"}
# Event-content collections: a fresh capture that came back empty (e.g. a
# standings-only partial) must never erase fuller data already published.
_MERGE_LIST_KEYS = ("players", "standings", "rounds")


def _normalize_comparable_url(url: Any) -> Any:
    """Normalize only verified Chess-Results mirror nodes and volatile SNode (R22)."""
    if not isinstance(url, str) or not url:
        return url
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").lower()
    if not re.fullmatch(r"(?:s[1-9]\.)?chess-results\.com", host):
        return url
    norm_host = "chess-results.com"
    q_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() != "snode"
    ]
    netloc = f"{norm_host}:{parsed.port}" if parsed.port else norm_host
    return urllib.parse.urlunparse((
        parsed.scheme.lower(),
        netloc,
        parsed.path,
        parsed.params,
        urllib.parse.urlencode(q_pairs),
        parsed.fragment,
    ))


def _merge_comparable(payload: dict[str, Any]) -> dict[str, Any]:
    comp: dict[str, Any] = {}
    for k, v in payload.items():
        if k in _MERGE_VOLATILE_KEYS:
            continue
        if k == "sourceRefs" and isinstance(v, list):
            comp[k] = [
                {**ref, "url": _normalize_comparable_url(ref.get("url"))} if isinstance(ref, dict) else ref
                for ref in v
            ]
        elif k == "rounds" and isinstance(v, list):
            norm_rounds = []
            for rnd in v:
                if isinstance(rnd, dict):
                    nr = {**rnd, "sourceURL": _normalize_comparable_url(rnd.get("sourceURL"))}
                    if isinstance(rnd.get("pairings"), list):
                        nr["pairings"] = [
                            {**pr, "pgnURL": _normalize_comparable_url(pr.get("pgnURL"))}
                            if isinstance(pr, dict) and pr.get("pgnURL")
                            else pr
                            for pr in rnd["pairings"]
                        ]
                    norm_rounds.append(nr)
                else:
                    norm_rounds.append(rnd)
            comp[k] = norm_rounds
        elif k == "evidence" and isinstance(v, dict):
            comp[k] = {
                ek: _normalize_comparable_url(ev) if ek.endswith("URL") else ev
                for ek, ev in v.items()
            }
        elif k == "roundEvidence" and isinstance(v, dict):
            # R36: Exclude ONLY volatile observation metadata (observedAt, evidenceSha256, pageKinds);
            # ALL business round/standings/conflict fields remain strictly compared!
            comp[k] = {rk: rv for rk, rv in v.items() if rk != "evidenceMeta"}
        else:
            comp[k] = v
    return comp


def _canonical_event_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(_merge_comparable(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _norm_decided_result(value: Any) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip()).replace("½", "1/2").lower()
    if text in {"+:-", "+-", "+"}:
        return "+-"
    if text in {"-:+", "-+", "-"}:
        return "-+"
    return text


def _norm_single_result(value: Any) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip()).replace("½", "1/2").lower()
    if text in {"0.5", "1/2", "1/2-1/2", "½-½"}:
        return "1/2"
    if text in {"1", "1-0", "+"}:
        return "1" if text != "+" else "+"
    if text in {"0", "0-1", "-"}:
        return "0" if text != "-" else "-"
    return text


def _single_label(pair: dict[str, Any]) -> str:
    w = pair.get("white") or {}
    b = pair.get("black") or {}
    empty = b if str(w.get("playerNo") or "") else w
    return clean(str(empty.get("name") or "")).lower()


def _diff_identity_key(diff: dict[str, Any]) -> tuple[str, str]:
    kind = str(diff.get("kind") or "")
    if "round" in diff and "pair" in diff:
        return (kind, f"r{diff['round']}:{','.join(map(str, diff['pair']))}")
    if "round" in diff and "playerNo" in diff:
        return (kind, f"r{diff['round']}:p:{diff['playerNo']}")
    if "playerNo" in diff:
        return (kind, f"p:{diff['playerNo']}")
    if "round" in diff:
        return (kind, f"r{diff['round']}")
    return (kind, "")


def _diff_signature(diff: dict[str, Any]) -> tuple[str, str, str, str]:
    """Exact 1-to-1 signature binding kind, path/key, old value, and new value (R28)."""
    kind, key = _diff_identity_key(diff)
    old_val = json.dumps(diff.get("existing", diff.get("old")), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    new_val = json.dumps(diff.get("fresh", diff.get("new")), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return (kind, key, old_val, new_val)


def _validate_reviewed_revision(
    existing: dict[str, Any],
    fresh: dict[str, Any],
    regressions: list[dict[str, Any]],
    reviewed_revision: dict[str, Any],
) -> None:
    """Validate scoped reviewed-revision proof against baseline, target, and exact diffs (R28)."""
    if not isinstance(reviewed_revision, dict):
        raise EventCaptureError("REVIEWED_REVISION_PROOF_REQUIRED", "修订证明必须为非空 JSON 对象。", failed_page="merge", structural=True)
    req_tid = clean(str(reviewed_revision.get("tournamentID") or ""))
    ex_tid = clean(str(existing.get("tournamentID") or ""))
    if not req_tid or req_tid != ex_tid:
        raise EventCaptureError("REVIEWED_REVISION_INVALID", f"修订证明赛事 ID 不匹配：{req_tid!r} != {ex_tid!r}", failed_page="merge", structural=True)
    if not clean(str(reviewed_revision.get("reason") or "")) or not clean(str(reviewed_revision.get("reviewedBy") or "")):
        raise EventCaptureError("REVIEWED_REVISION_INVALID", "修订证明缺少 reason 或 reviewedBy。", failed_page="merge", structural=True)
    source_ev = reviewed_revision.get("sourceEvidence")
    if not source_ev or (isinstance(source_ev, str) and not clean(source_ev)):
        raise EventCaptureError("REVIEWED_REVISION_INVALID", "修订证明缺少 sourceEvidence 来源证据引用/哈希。", failed_page="merge", structural=True)
    expected_base = clean(str(reviewed_revision.get("baselineSha256") or "")).lower()
    actual_base = _canonical_event_sha256(existing)
    if not expected_base or expected_base != actual_base:
        raise EventCaptureError(
            "REVIEWED_REVISION_BASELINE_DRIFT",
            f"修订证明基线 SHA 已漂移（expected={expected_base[:12]}, actual={actual_base[:12]}）。",
            failed_page="merge",
            structural=True,
        )
    expected_target = clean(str(reviewed_revision.get("targetSha256") or "")).lower()
    actual_target = _canonical_event_sha256(fresh)
    if not expected_target or expected_target != actual_target:
        raise EventCaptureError(
            "REVIEWED_REVISION_TARGET_DRIFT",
            f"修订证明目标 SHA 不匹配或已漂移（expected={expected_target[:12]}, actual={actual_target[:12]}）。",
            failed_page="merge",
            structural=True,
        )
    approved = reviewed_revision.get("approvedDiffs")
    if not isinstance(approved, list) or not approved:
        raise EventCaptureError("REVIEWED_REVISION_INVALID", "修订证明缺少 approvedDiffs 列表。", failed_page="merge", structural=True)

    def _approved_sig(item: dict[str, Any]) -> tuple[str, str, str, str]:
        kind = str(item.get("kind") or "")
        key = str(item.get("key") or "")
        old_val = json.dumps(item.get("existing", item.get("old")), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        new_val = json.dumps(item.get("fresh", item.get("new")), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return (kind, key, old_val, new_val)

    approved_sigs = [_approved_sig(item) for item in approved if isinstance(item, dict)]
    actual_sigs = [_diff_signature(d) for d in regressions]
    if sorted(approved_sigs) != sorted(actual_sigs):
        approved_set = set(approved_sigs)
        unapproved = [d for d in regressions if _diff_signature(d) not in approved_set]
        sample = unapproved[0] if unapproved else regressions[0]
        raise EventCaptureError(
            "REVIEWED_REVISION_EXTRA_DIFF",
            f"修订差异与批准清单未精确 1:1 匹配（approved={len(approved_sigs)}, actual={len(actual_sigs)}, 首项差异：{sample}）。",
            failed_page="merge",
            structural=True,
        )


def _is_decided_result(value: Any) -> bool:
    text = re.sub(r"\s+", "", str(value or "").strip()).replace("½", "1/2")
    if not text or text in {"*", "?", "-", "--"}:
        return False
    return bool(re.match(r"^(?:1-0|0-1|1/2-1/2|\+|--|\+\-|\-\+)", text, re.I))


def check_event_regression(existing: dict[str, Any], fresh: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect ALL silent shrinkages, replacements, or downgrades (R28: never truncate)."""
    if not isinstance(existing, dict) or existing.get("captureStatus", "complete") != "complete":
        return []
    regressions: list[dict[str, Any]] = []
    # 1. Players / identity shrinkage
    ex_players = {str(p.get("playerNo") or ""): p for p in (existing.get("players") or []) if p.get("playerNo")}
    fr_players = {str(p.get("playerNo") or ""): p for p in (fresh.get("players") or []) if p.get("playerNo")}
    if len(fr_players) < len(ex_players):
        regressions.append({"kind": "player-count-shrink", "existing": len(ex_players), "fresh": len(fr_players)})
    missing_players = sorted(set(ex_players) - set(fr_players))
    if missing_players:
        regressions.append({"kind": "player-missing", "count": len(missing_players), "existing": missing_players, "fresh": []})
    for pno, ep in sorted(ex_players.items()):
        fp = fr_players.get(pno)
        if not fp:
            continue
        efid = re.sub(r"\D", "", str(ep.get("fideID") or ""))
        ffid = re.sub(r"\D", "", str(fp.get("fideID") or ""))
        if re.fullmatch(r"\d{5,10}", efid):
            if not ffid:
                regressions.append({"kind": "fide-id-lost", "playerNo": pno, "existing": efid, "fresh": ""})
            elif ffid != efid:
                regressions.append({"kind": "fide-id-changed", "playerNo": pno, "existing": efid, "fresh": ffid})
    # 2. Standings shrinkage
    ex_st = {str(s.get("playerNo") or "") for s in (existing.get("standings") or []) if s.get("playerNo")}
    fr_st = {str(s.get("playerNo") or "") for s in (fresh.get("standings") or []) if s.get("playerNo")}
    if len(fresh.get("standings") or []) < len(existing.get("standings") or []):
        regressions.append({"kind": "standings-count-shrink", "existing": len(existing.get("standings") or []), "fresh": len(fresh.get("standings") or [])})
    missing_st = sorted(ex_st - fr_st)
    if missing_st:
        regressions.append({"kind": "standing-player-missing", "count": len(missing_st), "existing": missing_st, "fresh": []})
    # 3. FIDE Event ID loss or change
    ex_fev = clean(str(existing.get("fideEventID") or ""))
    fr_fev = clean(str(fresh.get("fideEventID") or ""))
    if ex_fev:
        if not fr_fev:
            regressions.append({"kind": "fide-event-id-lost", "existing": ex_fev, "fresh": ""})
        elif fr_fev != ex_fev:
            regressions.append({"kind": "fide-event-id-changed", "existing": ex_fev, "fresh": fr_fev})
    # 4. Rounds / pairings / decided results / boards / single-player / PGN loss
    ex_rounds = {int(r["round"]): r for r in (existing.get("rounds") or []) if str(r.get("round", "")).isdigit()}
    fr_rounds = {int(r["round"]): r for r in (fresh.get("rounds") or []) if str(r.get("round", "")).isdigit()}
    missing_rounds = sorted(set(ex_rounds) - set(fr_rounds))
    if missing_rounds:
        regressions.append({"kind": "round-missing", "existing": missing_rounds, "fresh": []})
    for rno, er in sorted(ex_rounds.items()):
        fr = fr_rounds.get(rno)
        if not fr:
            continue
        ep_list = er.get("pairings") or []
        fp_list = fr.get("pairings") or []
        if len(fp_list) < len(ep_list):
            regressions.append({"kind": "pairing-count-shrink", "round": rno, "existing": len(ep_list), "fresh": len(fp_list)})

        def _pkey(pair: dict[str, Any]) -> tuple[str, str]:
            return (
                str((pair.get("white") or {}).get("playerNo") or ""),
                str((pair.get("black") or {}).get("playerNo") or ""),
            )

        ep_map = {_pkey(p): p for p in ep_list if all(_pkey(p))}
        fp_map = {_pkey(p): p for p in fp_list if all(_pkey(p))}
        missing_pairs = sorted(set(ep_map) - set(fp_map))
        if missing_pairs:
            regressions.append({"kind": "pairing-missing-or-replaced", "round": rno, "count": len(missing_pairs), "existing": [list(x) for x in missing_pairs], "fresh": []})
        for pk, epair in sorted(ep_map.items()):
            fpair = fp_map.get(pk)
            if not fpair:
                continue
            eres = epair.get("result")
            fres = fpair.get("result")
            if _is_decided_result(eres):
                if not _is_decided_result(fres):
                    regressions.append({"kind": "result-downgrade", "round": rno, "pair": list(pk), "existing": eres, "fresh": fres})
                elif _norm_decided_result(eres) != _norm_decided_result(fres):
                    regressions.append({"kind": "result-reversed-or-changed", "round": rno, "pair": list(pk), "existing": eres, "fresh": fres})
            eb = clean(str(epair.get("board") or ""))
            fb = clean(str(fpair.get("board") or ""))
            if eb and eb != fb:
                regressions.append({"kind": "board-changed", "round": rno, "pair": list(pk), "existing": eb, "fresh": fb})
            if (bool(epair.get("hasPGN")) and not bool(fpair.get("hasPGN"))) or (
                clean(epair.get("pgnURL") or "") and not clean(fpair.get("pgnURL") or "")
            ):
                regressions.append({"kind": "pgn-link-lost", "round": rno, "pair": list(pk), "existing": epair.get("pgnURL") or True, "fresh": fpair.get("pgnURL") or False})

        # Single-player / bye / forfeit records with dedicated semantics (R28)
        fresh_two_players: dict[str, tuple[str, str]] = {}
        for pk in fp_map:
            fresh_two_players[pk[0]] = pk
            fresh_two_players[pk[1]] = pk

        def _single_key(pair: dict[str, Any]) -> str | None:
            w = str((pair.get("white") or {}).get("playerNo") or "")
            b = str((pair.get("black") or {}).get("playerNo") or "")
            if bool(w) ^ bool(b):
                return w or b
            return None

        ex_singles = {sk: p for p in ep_list if (sk := _single_key(p))}
        fr_singles = {sk: p for p in fp_list if (sk := _single_key(p))}
        for sk, epair in sorted(ex_singles.items()):
            fpair = fr_singles.get(sk)
            if fpair is None:
                # Allow single -> two-player fill only when opponent is a valid rostered player.
                pk_new = fresh_two_players.get(sk)
                if pk_new and all(p in fr_players for p in pk_new):
                    elbl = _single_label(epair)
                    if elbl in {"bye", "not paired", "", "-"} and not _norm_single_result(epair.get("result")):
                        continue
                    # Even if bye had a provisional mark (e.g. ½ / not paired), allow only when real opponent exists
                    if elbl in {"not paired", "bye"}:
                        continue
                regressions.append({"kind": "single-player-record-missing-or-replaced", "round": rno, "playerNo": sk, "existing": epair.get("result"), "fresh": None})
            else:
                er_norm = _norm_single_result(epair.get("result"))
                fr_norm = _norm_single_result(fpair.get("result"))
                if er_norm and er_norm not in {"*", "?", ""} and er_norm != fr_norm:
                    regressions.append({"kind": "single-player-result-changed", "round": rno, "playerNo": sk, "existing": epair.get("result"), "fresh": fpair.get("result")})
                elbl = _single_label(epair)
                flbl = _single_label(fpair)
                if elbl and flbl and elbl != flbl:
                    regressions.append({"kind": "single-player-label-changed", "round": rno, "playerNo": sk, "existing": elbl, "fresh": flbl})
                eb = clean(str(epair.get("board") or ""))
                fb = clean(str(fpair.get("board") or ""))
                if eb and eb != fb:
                    regressions.append({"kind": "board-changed", "round": rno, "playerNo": sk, "existing": eb, "fresh": fb})
    return regressions


def merge_event_payload(
    existing: dict[str, Any] | None,
    fresh: dict[str, Any],
    *,
    allow_reviewed_revision: bool = False,
    reviewed_revision: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Merge a freshly cleaned capture with the already-published copy.

    R28: Bare ``allow_reviewed_revision=True`` without a verified
    ``reviewed_revision`` proof dict is always rejected.
    """
    if not isinstance(existing, dict) or not existing:
        return fresh, True
    merged = dict(existing)
    offline_evidence = "sourceSnapshots" in fresh and not fresh["sourceSnapshots"] and bool(existing.get("sourceSnapshots"))
    for key, value in fresh.items():
        if offline_evidence and key in {"fetchedAt", "sourceSnapshots"}:
            continue
        if key in _MERGE_LIST_KEYS and not value and existing.get(key):
            continue
        merged[key] = value
    regressions = check_event_regression(existing, merged)
    if regressions:
        if reviewed_revision is not None:
            _validate_reviewed_revision(existing, merged, regressions, reviewed_revision)
        elif allow_reviewed_revision:
            raise EventCaptureError(
                "REVIEWED_REVISION_PROOF_REQUIRED",
                "禁止使用裸 allow_reviewed_revision=True；必须提供完整的 reviewed_revision 证明。",
                failed_page="merge",
                structural=True,
            )
        else:
            raise EventCaptureError(
                "EVENT_DATA_REGRESSION",
                f"拒绝覆盖更完整已发布赛事数据（{len(regressions)} 项退化，首项：{regressions[0]}）。",
                failed_page="merge",
                structural=True,
            )
    changed = _merge_comparable(merged) != _merge_comparable(existing)
    return merged, changed


# --- private state -----------------------------------------------------------


def write_private_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    path.chmod(0o600)


def load_capture_state() -> dict[str, Any]:
    try:
        payload = json.loads(CAPTURE_STATE.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return {"schemaVersion": 2, "events": {}}
    except (OSError, json.JSONDecodeError):
        return {"schemaVersion": 2, "events": {}}
    events = payload.get("events") or {}
    for entry in events.values():
        if isinstance(entry, dict) and "status" not in entry:
            # v1 entries were success-only checkpoints.
            entry["status"] = "complete"
    payload["schemaVersion"] = 2
    payload["events"] = events
    return payload


def write_capture_state(payload: dict[str, Any]) -> None:
    CAPTURE_STATE.parent.mkdir(parents=True, exist_ok=True)
    CAPTURE_STATE.parent.chmod(0o700)
    write_private_json(CAPTURE_STATE, payload)


def parse_timestamp(value: Any) -> dt.datetime | None:
    try:
        stamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp.astimezone(dt.timezone.utc)


def check_event_calendar(payload, today):
    start = parse_timestamp(payload.get("dateBegin"))
    if start and start.date() > today and payload.get("rounds"):
        raise EventCaptureError("FUTURE_RESULTS", "开赛日期晚于当前日期，已有赛果须核实。",
                                failed_page="metadata", structural=True)


def cache_max_age(entry: dict[str, Any]) -> int | None:
    """Only final results older than the correction window are immutable."""
    end = parse_timestamp(str(entry.get("dateEnd") or ""))
    if (entry.get("status") == "complete" and end
            and end < dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=14)):
        return None
    return 24 * 3600


def should_skip_target(entry: dict[str, Any], refresh_days: int) -> str:
    """Return a skip reason for queue scheduling, or '' to attempt the target."""
    if not entry:
        return ""
    status = entry.get("status") or "complete"
    now = dt.datetime.now(dt.timezone.utc)
    if status == "complete":
        if entry.get("parserVersion") and entry["parserVersion"] != PARSER_VERSION:
            return ""
        if cache_max_age(entry) is None:
            return "historical-complete"
        stamp = parse_timestamp(entry.get("lastSourceCheckAt") or entry.get("capturedAt"))
        if stamp and refresh_days > 0 and stamp >= now - dt.timedelta(days=min(refresh_days, 1)):
            return "recently-captured"
        return ""
    if status in {"quarantined", "retry-wait"}:
        stamp = parse_timestamp(entry.get("nextRetryAt"))
        if stamp and stamp > now and entry.get("parserVersion") == PARSER_VERSION:
            return status
        return ""
    if status == "unsupported" and entry.get("parserVersion") == PARSER_VERSION:
        return "needs-parser"
    return ""


def queue_item_skip_reason(
    item: dict[str, Any],
    today: dt.date | None = None,
    *,
    capture_entry: dict[str, Any] | None = None,
    evidence_hint: dict[str, Any] | None = None,
) -> str:
    """Return a queue-only schedule gate without affecting explicit TNR runs.

    R19: Ongoing events whose start date has arrived (or that already have
    observed rounds without a conflicting future start date) are NOT skipped
    merely because ``dateEnd`` is still in the future.
    """
    ref_today = today or dt.date.today()
    value = clean(item.get("dateEnd") or item.get("endDate") or item.get("date"))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return ""
    try:
        event_end = dt.date.fromisoformat(value)
    except ValueError:
        return ""
    if event_end <= ref_today:
        return ""
    cap = capture_entry or {}
    hint = evidence_hint or {}
    start_raw = clean(str(cap.get("dateBegin") or hint.get("dateBegin") or item.get("dateBegin") or ""))
    start_date: dt.date | None = None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start_raw[:10]):
        try:
            start_date = dt.date.fromisoformat(start_raw[:10])
        except ValueError:
            start_date = None
    observed_rounds = int(cap.get("rounds") or 0) or int(hint.get("observedRounds") or 0)
    if start_date is not None and start_date > ref_today:
        return "calendar-conflict" if observed_rounds > 0 else "event-not-due"
    if start_date is not None and start_date <= ref_today:
        return ""
    if observed_rounds > 0:
        return ""
    return "event-not-due"


def queue_targets(limit: int, refresh_days: int) -> list[str]:
    if not EVENT_QUEUE.exists():
        raise SystemExit("赛事线索队列不存在；请先在社区/人工数据变更后离线重建队列。")
    from event_targeting import merged_target_items

    capture_state = load_capture_state().get("events") or {}
    targets = []
    for item in merged_target_items(queue_path=EVENT_QUEUE, pool_path=DISCOVERY_POOL):
        if item.get("nextAction") not in {"capture-event", "refresh-snapshot"}:
            continue
        if queue_item_skip_reason(item):
            continue
        tournament = clean(item.get("tournamentID"))
        if not tournament:
            continue
        entry = capture_state.get(tournament) or {}
        if should_skip_target(entry, refresh_days):
            continue
        targets.append(tournament)
    return targets[:limit]


def queue_rounds_metadata() -> dict[str, int]:
    from event_targeting import merged_target_items

    result: dict[str, int] = {}
    for item in merged_target_items(queue_path=EVENT_QUEUE, pool_path=DISCOVERY_POOL):
        tournament = clean(item.get("tournamentID"))
        rounds = item.get("capturedRounds") or item.get("rounds") or 0
        if tournament and isinstance(rounds, int) and rounds > 0:
            result[tournament] = rounds
    return result


def record_target_result(
    events: dict[str, Any],
    tournament_id: str,
    *,
    status: str,
    error_code: str = "",
    failed_page: str = "",
    structural: bool = False,
    private_root: pathlib.Path | None = None,
    payload: dict[str, Any] | None = None,
    collector: EventCollector | None = None,
) -> dict[str, Any]:
    entry = events.get(tournament_id)
    entry = dict(entry) if isinstance(entry, dict) else {}
    now = dt.datetime.now(dt.timezone.utc)
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    entry["parserVersion"] = PARSER_VERSION
    entry["updatedAt"] = now_iso()
    if private_root is not None:
        entry["runPrivateRoot"] = str(private_root)
    if collector is not None:
        entry["pagesExpected"] = collector.pages_expected
        entry["pagesFetched"] = collector.pages_fetched + collector.pages_cached
        entry["pagesParsed"] = collector.pages_parsed
    if payload is not None:
        re_ev = payload.get("roundEvidence") if isinstance(payload.get("roundEvidence"), dict) else {}
        entry.update({
            "capturedAt": payload.get("fetchedAt") or now_iso(),
            "players": len(payload.get("players", [])),
            "rounds": len(payload.get("rounds", [])),
            "sourceDeclaredRounds": re_ev.get("sourceDeclaredRounds"),
            "poolPlannedRounds": re_ev.get("poolPlannedRounds"),
            "standingsThroughRound": re_ev.get("standingsThroughRound"),
            "verifiedResultRounds": re_ev.get("verifiedResultRounds"),
            "emptyOrUnplayedRounds": re_ev.get("emptyOrUnplayedRounds"),
            "roundEvidence": re_ev or None,
            "standings": len(payload.get("standings", [])),
            "dateBegin": payload.get("dateBegin"),
            "dateEnd": payload.get("dateEnd"),
            "format": payload.get("format"),
            "releasePolicy": payload.get("releasePolicy") or chess_results_release_policy(),
        })
        # R27: Do NOT write roundCount back as plannedRounds; keep poolPlannedRounds separate.
        if re_ev.get("poolPlannedRounds") is not None:
            entry["plannedRounds"] = int(re_ev["poolPlannedRounds"])
    if collector is not None and collector.pages_fetched:
        entry["lastSourceCheckAt"] = now_iso()
    if status == "complete":
        entry.update(status="complete", errorCode=None, failedPage=None, nextRetryAt=None, structureFailures=0)
        events[tournament_id] = entry
        return entry
    entry["errorCode"] = error_code or None
    entry["failedPage"] = failed_page or None
    if structural:
        failures = int(entry.get("structureFailures") or 0) + 1
        entry["structureFailures"] = failures
        if error_code in {"EVENT_EMPTY"} or failures >= STRUCTURE_QUARANTINE_THRESHOLD:
            entry["status"] = "quarantined"
            entry["nextRetryAt"] = (now + dt.timedelta(days=QUARANTINE_DAYS)).replace(microsecond=0).isoformat()
        elif status == "partial":
            entry["status"] = "partial"
            entry["nextRetryAt"] = None
        else:
            entry["status"] = "unsupported"
            entry["nextRetryAt"] = None
    else:
        entry["status"] = "retry-wait" if status == "failed" else status
        backoff_minutes = min(24 * 60, 30 * (2 ** max(0, entry["attempts"] - 1)))
        entry["nextRetryAt"] = (now + dt.timedelta(minutes=backoff_minutes)).replace(microsecond=0).isoformat()
    events[tournament_id] = entry
    return entry


def tournament_id(value: str) -> str:
    value = clean(value)
    if "://" in value:
        host = (urllib.parse.urlparse(value).hostname or "").lower()
        if not (host == "chess-results.com" or host.endswith(".chess-results.com")):
            return ""
    # Chess-Results has legacy four-digit TNRs (for example World Youth 2003
    # and 2004).  They are valid source identifiers, not malformed modern IDs.
    match = re.search(r"(?:tnr)?(\d{4,9})", value, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def run_command(args: list[str], *, allowed_returncodes: tuple[int, ...] = (0,)) -> int:
    """Run a local pipeline step, preserving documented partial outcomes."""
    completed = subprocess.run(args, cwd=ROOT, check=False)
    if completed.returncode not in allowed_returncodes:
        raise subprocess.CalledProcessError(completed.returncode, args)
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help="tnr ID or Chess-Results URL")
    parser.add_argument("--tournament-id", action="append", default=[])
    parser.add_argument("--from-queue", type=int, default=0, metavar="N", help="ingest the top N registered/demand-ranked event targets")
    parser.add_argument("--refresh-days", type=int, default=30, help="skip queue targets privately captured within N days")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--max-rounds", type=int, default=0)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--reviewed-revision-file",
        type=pathlib.Path,
        help="R20 人工核验修订证明 JSON（须含 tournamentID/baselineSha256/approvedDiffs/reason/reviewedBy，仅限单场）",
    )
    parser.add_argument(
        "--allow-reviewed-revision",
        action="store_true",
        help="已废弃：无 --reviewed-revision-file 证明文件时一律拒绝（R20）",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-updates", action="store_true", help="检查源站最新页面，不复用旧页")
    modes.add_argument("--pgn-only", action="store_true", help="只补已有完整赛事的棋谱，不抓赛事详情")
    parser.add_argument(
        "--force-source", action="store_true",
        help="force fresh event-page requests instead of reusing previous-run raw cache",
    )
    parser.add_argument("--no-players", action="store_true")
    parser.add_argument("--no-pgn", action="store_true")
    parser.add_argument("--no-rebuild", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--replay",
        action="store_true",
        help="offline re-parse from private raw pages only; zero source access",
    )
    parser.add_argument(
        "--parser-backfill",
        action="store_true",
        help="R30 parser-upgrade backfill: reuse valid cached pages, fetch only missing pages online",
    )
    parser.add_argument(
        "--private-root",
        type=pathlib.Path,
        help="repo 外的私有运行目录；默认写入本机应用数据目录",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="将清洗后的结构化赛事数据写入公开生成层，与已发布副本比对合并（完备性优先）",
    )
    parser.add_argument(
        "--authorized-publication",
        action="store_true",
        help="--publish 的旧别名",
    )
    args = parser.parse_args()
    if args.replay and (args.check_updates or args.pgn_only):
        raise SystemExit("离线重解析不能同时检查更新或补抓棋谱")
    if args.pgn_only and (args.force_source or args.overwrite or args.no_pgn):
        raise SystemExit("仅补棋谱不能强制刷新详情或禁用棋谱")
    if args.check_updates:
        args.force_source = True
        args.overwrite = True
    if args.replay:
        args.no_pgn = True  # Offline replay must never invoke a network PGN step.
    if args.force_source and args.replay:
        raise SystemExit("--force-source 与 --replay 不能同时使用")
    publish = args.publish or args.authorized_publication
    if args.allow_reviewed_revision and not args.reviewed_revision_file:
        raise SystemExit("REVIEWED_REVISION_PROOF_REQUIRED: 必须提供 --reviewed-revision-file 证明 JSON，禁止使用裸 --allow-reviewed-revision。")
    reviewed_revision_payload: dict[str, Any] | None = None
    if args.reviewed_revision_file:
        reviewed_revision_payload = json.loads(args.reviewed_revision_file.read_text(encoding="utf-8"))
        if not isinstance(reviewed_revision_payload, dict):
            raise SystemExit("REVIEWED_REVISION_INVALID: 修订证明 JSON 必须是对象。")
    if args.from_queue > 10:
        raise SystemExit("单次赛事队列最多 10 个目标；请拆分运行以保护访问预算。")
    if args.pgn_only and (not publish or args.from_queue):
        raise SystemExit("仅补棋谱需要显式赛事 ID 和发布模式")
    if publish:
        require_chess_results_publication()
    private_root = (
        args.private_root
        or (local_state_root() / "standalone" / f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}")
    ).resolve()
    try:
        private_root.relative_to(ROOT.resolve())
    except ValueError:
        pass
    else:
        raise SystemExit("COMPLIANCE_POLICY_BLOCKED: Chess-Results 私有运行目录必须位于 Git 仓库之外")
    if not args.dry_run:
        private_root.mkdir(parents=True, exist_ok=True)
        private_root.chmod(0o700)
    snapshot_output = private_root / "raw" / "chess-results"
    # Every capture is written to the private run first.  Publication is a
    # separate promotion step below and is allowed only for complete events;
    # a standings-only/partial retry must never overwrite or create a machine
    # release candidate under data/generated.
    output_root = private_root / "extracted" / "chess-results-event-details"
    queued_ids = queue_targets(args.from_queue, args.refresh_days) if args.from_queue > 0 else []
    ids = [tournament_id(value) for value in [*args.targets, *args.tournament_id, *queued_ids]]
    ids = list(dict.fromkeys(value for value in ids if value))
    if reviewed_revision_payload is not None and len(ids) > 1:
        raise SystemExit("REVIEWED_REVISION_BATCH_FORBIDDEN: 修订证明仅允许用于单场目标，禁止批量使用。")
    if not ids:
        if args.from_queue > 0:
            print(json.dumps({
                "events": [],
                "skippedFresh": True,
                "refreshDays": args.refresh_days,
                "releasePolicy": chess_results_release_policy(),
                "publicMutation": False,
            }, ensure_ascii=False, indent=2))
            return 0
        raise SystemExit("请提供至少一个 tnr ID 或 Chess-Results URL")

    capture_state = load_capture_state()
    captured_events = capture_state.setdefault("events", {})
    rounds_metadata = queue_rounds_metadata()
    options = CollectOptions(
        timeout=args.timeout, retries=args.retries, delay=args.delay,
        max_rounds=args.max_rounds, offline=args.replay,
    )
    progress_path = private_root / "progress.json"
    progress_state: dict[str, Any] = {"schemaVersion": 1, "targets": {}}

    def progress_writer(update: dict[str, Any]) -> None:
        progress_state["targets"][update.get("tournamentID", "?")] = update
        progress_state["updatedAt"] = now_iso()
        if not args.dry_run:
            write_private_json(progress_path, progress_state)

    # Structured per-target batch outcome. The panel consumes this file
    # directly instead of parsing logs, so a mixed batch renders as
    # "1 complete / 5 needs-parser" rather than one aggregated failure, and
    # off-queue pasted TNRs stay visible.
    result_path = private_root / "result.json"
    result_state: dict[str, Any] = {
        "schemaVersion": 1,
        "startedAt": now_iso(),
        "parserVersion": PARSER_VERSION,
        "replay": args.replay,
        "requested": list(ids),
        "targets": {},
        "summary": {},
        "postSteps": [],
    }

    def record_result(tid: str, **fields: Any) -> None:
        target = {**result_state["targets"].get(tid, {}), **fields, "updatedAt": now_iso()}
        result_state["targets"][tid] = target
        summary: dict[str, int] = {}
        for item in result_state["targets"].values():
            key = str(item.get("status") or "unknown")
            summary[key] = summary.get(key, 0) + 1
        result_state["summary"] = summary
        result_state["updatedAt"] = now_iso()
        if not args.dry_run:
            write_private_json(result_path, result_state)

    def checkpoint() -> None:
        if not args.dry_run:
            capture_state["updatedAt"] = now_iso()
            write_capture_state(capture_state)

    def run_post_step(
        step: str,
        command: list[str],
        *,
        allowed_returncodes: tuple[int, ...] = (0,),
    ) -> int | None:
        """Isolate post-processing so completed captures remain releasable."""
        try:
            return run_command(command, allowed_returncodes=allowed_returncodes)
        except subprocess.CalledProcessError as error:
            failure = {
                "step": step,
                "code": "POST_STEP_FAILED",
                "returnCode": error.returncode,
                "message": f"{step} 失败（exit {error.returncode}）；已完成赛事保持 complete。",
                "command": [str(value) for value in error.cmd],
                "updatedAt": now_iso(),
            }
            result_state["postSteps"].append(failure)
            result_state["updatedAt"] = now_iso()
            if not args.dry_run:
                write_private_json(result_path, result_state)
            print(
                f"WARNING: {failure['code']}: {failure['message']}",
                file=sys.stderr,
            )
            return None

    stats: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    budget_stopped = False
    pgn_targets: list[str] = []
    for tid in ids:
        entry = captured_events.get(tid) if isinstance(captured_events.get(tid), dict) else {}
        # Reuse raw pages from this run and from the previous attempt so a
        # resume never re-requests a page that already passed hash-checked
        # persistence.
        extra_roots: list[pathlib.Path] = []
        pgn_retry = entry.get("errorCode") == "PGN_COLLECTION_INCOMPLETE"
        previous_root = entry.get("runPrivateRoot") if entry else None
        if previous_root and not args.force_source:
            extra_roots.append(pathlib.Path(previous_root) / "raw" / "chess-results")
        parser_backfill = bool(getattr(args, "parser_backfill", False))
        # R30: NEVER auto-switch to offline mode just because capture-state has
        # a stale runPrivateRoot string! Auto-replay offline ONLY when canonical
        # assess_target_evidence() verifies every required local page exists.
        default_state = (local_state_root() / "chess-results" / "capture-state.json").resolve()
        ev_root = (
            local_state_root() / "evidence-store"
            if CAPTURE_STATE.resolve() == default_state
            else CAPTURE_STATE.resolve().parent / "evidence-store"
        )
        parser_upgrade = bool(
            entry
            and entry.get("status") == "complete"
            and entry.get("parserVersion") != PARSER_VERSION
            and not args.force_source
            and not args.check_updates
            and not parser_backfill
            and not args.replay
        )
        auto_parser_replay = False
        if parser_upgrade and previous_root:
            prev_path = pathlib.Path(previous_root)
            if prev_path.is_dir():
                ev_check = assess_target_evidence(tid, entry, prev_path.parent, ev_root)
                auto_parser_replay = ev_check.get("classification") == "complete-replayable"
        offline = bool(args.replay or auto_parser_replay)
        ev_store = EvidenceStore(ev_root) if not args.dry_run else None
        max_age = cache_max_age(entry)
        initial_retention = "live-intermediate" if max_age is not None or not entry.get("dateEnd") else "final-event"
        if initial_retention == "final-event":
            try:
                end_dt = dt.date.fromisoformat(str(entry.get("dateEnd") or "")[:10])
            except ValueError:
                end_dt = None
            if end_dt is None or (dt.date.today() - end_dt).days < 14:
                initial_retention = "live-intermediate"
        store = PageStore(
            None if args.dry_run else snapshot_output,
            extra_roots,
            offline=offline,
            reuse_cache=not args.force_source,
            max_age_seconds=max_age,
            failed_page=entry.get("failedPage"),
            evidence_store=ev_store,
            retention_class=initial_retention,
        )
        collector_options = dataclasses.replace(options, offline=offline)
        collector = EventCollector(
            tid, collector_options, store, queue_rounds=rounds_metadata.get(tid, 0), progress=progress_writer,
        )
        output = output_root / f"tnr{tid}.json"
        public_output = PUBLIC_OUTPUT / f"tnr{tid}.json"
        preview_output = output
        try:
            reusable_output = public_output if publish else output
            if args.pgn_only and not public_output.exists():
                raise EventCaptureError("PGN_REQUIRES_COMPLETE_EVENT", "请先采集完整赛事结果，再补棋谱。", structural=False)
            if (
                reusable_output.exists()
                and not args.overwrite
                and not parser_backfill
                and (not entry or entry.get("status") == "complete" or args.pgn_only or pgn_retry)
                and not args.force_source
                and tid not in queued_ids
                and not args.replay
                and not auto_parser_replay
            ):
                payload = json.loads(reusable_output.read_text(encoding="utf-8"))
                if publish:
                    check_event_calendar(payload, dt.date.today())
                if args.pgn_only and payload.get("captureStatus", "complete") != "complete":
                    raise EventCaptureError("PGN_REQUIRES_COMPLETE_EVENT", "赛事结果尚未完整，不能仅补棋谱。", structural=False)
                preview_output = reusable_output
            else:
                payload = collector.collect()
                if publish:
                    check_event_calendar(payload, dt.date.today())
                payload["releasePolicy"] = chess_results_release_policy()
                if not args.dry_run:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    write_private_json(output, payload)
                    if publish and (payload.get("captureStatus") or "complete") == "complete":
                        # Compare-and-merge against the already-published copy
                        # only after the private capture is known complete.
                        # Unchanged complete events are skipped and never
                        # re-enter the release manifest.
                        try:
                            existing = json.loads(public_output.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            existing = None
                        try:
                            published_payload, changed = merge_event_payload(
                                existing,
                                payload,
                                reviewed_revision=reviewed_revision_payload,
                            )
                        except EventCaptureError as reg_err:
                            diag_dir = private_root / "diagnostics"
                            diag_dir.mkdir(parents=True, exist_ok=True)
                            write_private_json(
                                diag_dir / f"tnr{tid}-regression.json",
                                {
                                    "tournamentID": tid,
                                    "errorCode": reg_err.code,
                                    "message": str(reg_err),
                                    "regressions": check_event_regression(existing, payload) if isinstance(existing, dict) else [],
                                    "candidateSummary": {
                                        "players": len(payload.get("players") or []),
                                        "standings": len(payload.get("standings") or []),
                                        "rounds": len(payload.get("rounds") or []),
                                        "fideEventID": payload.get("fideEventID"),
                                    },
                                    "recordedAt": now_iso(),
                                },
                            )
                            raise
                        if changed:
                            public_output.parent.mkdir(parents=True, exist_ok=True)
                            tmp = public_output.with_name(f".{public_output.name}.{os.getpid()}.tmp")
                            tmp.write_text(
                                json.dumps(published_payload, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8",
                            )
                            os.replace(tmp, public_output)
        except EventCaptureError as error:
            entry = record_target_result(
                captured_events, tid,
                status="partial" if error.code in {"PAGE_CACHE_MISS"} else "failed",
                error_code=error.code, failed_page=error.failed_page or "",
                structural=error.structural, private_root=private_root, collector=collector,
            )
            if ev_store is not None and error.structural:
                try:
                    ev_store.pin_conflict("chess-results-event", tid)
                except Exception as pin_exc:  # noqa: BLE001
                    print(f"WARNING: 证据仓冲突固定失败 tnr{tid}: {pin_exc}", file=sys.stderr)
            if not args.dry_run:
                record_stage_event(
                    stage="capture",
                    status=str(entry.get("status") or "failed"),
                    target_id=tid,
                    error_code=error.code,
                    db_path=ev_root.parent / "telemetry" / "telemetry.sqlite",
                )
            checkpoint()
            record_result(tid, status=entry.get("status"), errorCode=error.code,
                          failedPage=error.failed_page, title=collector.title,
                          pagesFetched=collector.pages_fetched + collector.pages_cached)
            failures.append({"tournamentID": tid, "errorCode": error.code, "failedPage": error.failed_page})
            print(f"WARNING: tnr{tid} 失败（{error.code}，页面 {error.failed_page or '-'}），已记录并继续下一个目标。", file=sys.stderr)
            continue
        except SourceHTTPError as error:
            entry = record_target_result(
                captured_events, tid, status="failed", error_code=error.code,
                structural=False, private_root=private_root, collector=collector,
            )
            if not args.dry_run:
                record_stage_event(
                    stage="capture",
                    status=str(entry.get("status") or "failed"),
                    target_id=tid,
                    error_code=error.code,
                    db_path=ev_root.parent / "telemetry" / "telemetry.sqlite",
                )
            checkpoint()
            record_result(tid, status=entry.get("status"), errorCode=error.code, title=collector.title)
            failures.append({"tournamentID": tid, "errorCode": error.code})
            if error.code in {"VISIT_BUDGET_EXHAUSTED", "SOURCE_CIRCUIT_OPEN"}:
                budget_stopped = True
                print(f"{error.code}: 全局配额/熔断生效，停止本批剩余目标。", file=sys.stderr)
                break
            print(f"WARNING: tnr{tid} 网络失败（{error.code}），已记录退避时间并继续下一个目标。", file=sys.stderr)
            continue
        except Exception as error:  # noqa: BLE001 - single-target isolation
            entry = record_target_result(
                captured_events, tid, status="failed", error_code="UNEXPECTED_FAILURE",
                structural=False, private_root=private_root, collector=collector,
            )
            if not args.dry_run:
                record_stage_event(
                    stage="capture",
                    status=str(entry.get("status") or "failed"),
                    target_id=tid,
                    error_code="UNEXPECTED_FAILURE",
                    db_path=ev_root.parent / "telemetry" / "telemetry.sqlite",
                )
            checkpoint()
            record_result(tid, status=entry.get("status"), errorCode="UNEXPECTED_FAILURE",
                          message=str(error)[:200], title=collector.title)
            failures.append({"tournamentID": tid, "errorCode": "UNEXPECTED_FAILURE", "message": str(error)[:200]})
            print(f"WARNING: tnr{tid} 意外失败：{error}；已记录并继续下一个目标。", file=sys.stderr)
            continue

        status = payload.get("captureStatus") or "complete"
        stats.append({
            "tournamentID": tid,
            "status": status,
            "format": payload.get("format"),
            "players": len(payload.get("players", [])),
            "rounds": len(payload.get("rounds", [])),
            "standings": len(payload.get("standings", [])),
            "cachedPages": collector.pages_cached,
        })
        record_result(
            tid, status=status, title=payload.get("sourceName"),
            format=payload.get("format"),
            errorCode=payload.get("captureErrorCode"), failedPage=payload.get("failedPage"),
            players=len(payload.get("players", [])), rounds=len(payload.get("rounds", [])),
            standings=len(payload.get("standings", [])), cachedPages=collector.pages_cached,
            preview=str(preview_output) if not args.dry_run else None,
        )
        if not offline and (collector.pages_fetched or args.pgn_only or pgn_retry or not entry):
            pgn_targets.append(tid)
        if not args.dry_run:
            checkpoint_root = private_root if collector.pages_fetched or collector.pages_cached else (pathlib.Path(previous_root) if previous_root else None)
            if status == "complete":
                record_target_result(
                    captured_events, tid, status="complete",
                    private_root=checkpoint_root, payload=payload, collector=collector,
                )
            else:
                record_target_result(
                    captured_events, tid, status="partial",
                    error_code=payload.get("captureErrorCode") or "",
                    failed_page=payload.get("failedPage") or "",
                    structural=True, private_root=checkpoint_root, payload=payload, collector=collector,
                )
            # Checkpoint each target immediately: a later failure never erases
            # earlier completed captures.
            if ev_store is not None:
                try:
                    if status == "complete":
                        end_raw = str(payload.get("dateEnd") or "")[:10]
                        try:
                            end_date_val = dt.date.fromisoformat(end_raw) if end_raw else None
                        except ValueError:
                            end_date_val = None
                        if end_date_val is not None and (dt.date.today() - end_date_val).days >= 14:
                            ev_store.promote_retention("chess-results-event", tid, "final-event")
                    else:
                        ev_store.pin_conflict("chess-results-event", tid)
                except Exception as ev_exc:  # noqa: BLE001
                    print(f"WARNING: 证据仓留存分类更新失败 tnr{tid}: {ev_exc}", file=sys.stderr)
            record_stage_event(
                stage="capture",
                status=status,
                target_id=tid,
                error_code=str(payload.get("captureErrorCode") or ""),
                db_path=ev_root.parent / "telemetry" / "telemetry.sqlite",
            )
            checkpoint()

    # Publication (--publish) fetches game PGN and optionally rebuilds derived
    # layers; without it, collection stays entirely in the private run area.
    # Manual/community data is never mutated in either mode.
    complete_ids = [item["tournamentID"] for item in stats if item.get("status") == "complete"]
    pgn_ids = [
        tid for tid in complete_ids
        if tid in pgn_targets and pgn_source_eligibility(
            tid,
            overwrite=args.overwrite,
            pgn_only=args.pgn_only,
            omits_pgn_fn=source_explicitly_omits_pgn,
        )["eligible"]
    ]
    if publish and not args.dry_run and not args.no_players and complete_ids:
        command = [
            sys.executable,
            "Scripts/sync_chess_results_starting_rank_aliases.py",
            "--only-explicit",
        ]
        for tid in complete_ids:
            command.extend(["--tournament-id", tid])
        aliases_returncode = run_post_step("starting-rank-aliases", command)
        if aliases_returncode is not None:
            run_post_step(
                "domestic-players",
                [sys.executable, "Scripts/sync_domestic_players.py"],
            )
    if publish and not args.dry_run and not args.no_pgn and pgn_ids:
        command = [sys.executable, "-u", "Scripts/fetch_event_pgn.py", "--workers", "1", "--full-archive"]
        command.extend(["--private-root", str(private_root)])
        if args.overwrite:
            command.append("--overwrite")
        if args.no_rebuild:
            command.append("--defer-status-rebuild")
        for tid in pgn_ids:
            command.extend(["--tournament-id", tid])
        # Exit 4 is fetch_event_pgn's documented partial outcome: event pages
        # may be complete while one PGN endpoint is temporarily unavailable.
        # Do not turn that into a false all-target collection failure.  Instead
        # mark only the event that still lacks an archive for normal retry.
        pgn_returncode = run_post_step(
            "event-pgn",
            command,
            allowed_returncodes=(0, 4),
        )
        if pgn_returncode == 4:
            for tid in pgn_ids:
                archive = EVENT_PGN_ARCHIVE / f"tnr{tid}.pgn"
                if archive.is_file():
                    continue
                if source_explicitly_omits_pgn(tid) and not fide_event_id_for(tid):
                    continue
                attempt_path = EVENT_ATTEMPT_ROOT / f"tnr{tid}.json"
                if attempt_path.is_file():
                    try:
                        attempt = json.loads(attempt_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        attempt = {}
                    if attempt.get("status") == "not-published":
                        continue
                record_target_result(
                    captured_events,
                    tid,
                    status="failed",
                    error_code="PGN_COLLECTION_INCOMPLETE",
                )
                failures.append({"tournamentID": tid, "errorCode": "PGN_COLLECTION_INCOMPLETE"})
            if ev_store is not None:
                try:
                    ev_store.pin_conflict("chess-results-event", tid)
                except Exception as pin_exc:  # noqa: BLE001
                    print(f"WARNING: 证据仓冲突固定失败 tnr{tid}: {pin_exc}", file=sys.stderr)
            checkpoint()
    if publish and not args.dry_run and not args.no_rebuild and complete_ids:
        # Collector, CI/cloud rebuild and manual ``reindex`` all call the same
        # orchestration API.  A local five-step subset used to create a warm-
        # build-only dependency graph and could leave facts/API on different
        # snapshots.
        run_post_step(
            "release-snapshot",
            [sys.executable, "Scripts/build_release_snapshot.py"],
        )

    print(json.dumps({
        "events": stats,
        "failures": failures,
        "budgetStopped": budget_stopped,
        "dryRun": args.dry_run,
        "replay": args.replay,
        "parserVersion": PARSER_VERSION,
        "releasePolicy": chess_results_release_policy(),
        "privateRoot": str(private_root),
        "publicMutation": bool(publish and not args.dry_run),
        "postSteps": result_state["postSteps"],
    }, ensure_ascii=False, indent=2))
    partial_batch = (
        bool(failures)
        or bool(result_state["postSteps"])
        or any(item.get("status") != "complete" for item in stats)
    )
    if failures and not stats:
        return 1
    if partial_batch:
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
