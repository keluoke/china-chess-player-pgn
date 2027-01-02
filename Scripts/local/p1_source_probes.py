#!/usr/bin/env python3
"""Controlled P1 source capability probe runner (D9 hard cap: 30 wire requests).

Strictly adheres to ChessDB v0.3 D9:
- Direct residential IP only (refuses proxy env vars for source traffic).
- Uses source_http shared pacing and circuit breaker.
- Persistent fail-closed wire budget at <local_state_root>/p1-validation/budget.json.
- Counts EVERY wire send: GET, POST, redirect hop, retry, and failure.
- Stores all raw responses in the independent private EvidenceStore.
- Never modifies public data, capture-state, or discovery pool.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import html
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPTS_ROOT))

from evidence_store import EvidenceStore  # noqa: E402
from request_telemetry import classify_url_kind, record_http_request  # noqa: E402
from source_http import (  # noqa: E402
    SourceHTTPError,
    _looks_blocked,
    provider_for_url,
    record_provider_result,
    reserve_provider_request,
    tls_context,
)
from source_policy import local_state_root, require_local_collector  # noqa: E402
from sync_static_pgn import FormParser, USER_AGENT, decode_response  # noqa: E402


MAX_WIRE_REQUESTS = 30
LIVE_EVENT_DEFAULT = "1475608"  # Rilton Cup 2026/2027 (ongoing to 2027-01-05)


class BudgetExhaustedError(RuntimeError):
    """Raised before issuing any wire request that would exceed the D9 cap."""


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def p1_root(override: pathlib.Path | None = None) -> pathlib.Path:
    root = (override if override is not None else local_state_root() / "p1-validation").resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


class WireBudget:
    """Persistent, fail-closed, cross-process-locked counter enforcing wire caps."""

    def __init__(
        self,
        root: pathlib.Path,
        max_requests: int = MAX_WIRE_REQUESTS,
        *,
        campaign: str = "round1",
    ):
        self.root = root
        self.campaign = campaign or "round1"
        if self.campaign == "round1":
            self.path = root / "budget.json"
            self.log_path = root / "probe-log.jsonl"
        else:
            safe_name = re.sub(r"[^a-z0-9_-]", "", self.campaign.lower()) or "custom"
            self.path = root / f"budget-{safe_name}.json"
            self.log_path = root / f"probe-log-{safe_name}.jsonl"
        self.lock_path = root / f".{self.path.name}.lock"
        self.max_requests = int(max_requests)
        with self._locked():
            self._load_or_init()

    @contextlib.contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load_or_init(self) -> dict[str, Any]:
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("maxRequests") != self.max_requests and int(data.get("maxRequests", self.max_requests)) < self.max_requests:
                # Never allow silently raising an existing cap.
                self.max_requests = int(data["maxRequests"])
            return data
        data = {
            "schemaVersion": 1,
            "campaign": f"chessdb-v0.3-p1-{self.campaign}",
            "maxRequests": self.max_requests,
            "used": 0,
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
        }
        self._save(data)
        return data

    def _save(self, data: dict[str, Any]) -> None:
        data["updatedAt"] = now_iso()
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @property
    def used(self) -> int:
        with self._locked():
            return int(self._load_or_init().get("used") or 0)

    @property
    def remaining(self) -> int:
        return max(0, self.max_requests - self.used)

    def reserve_one(self, label: str, hypothesis: str, method: str, url: str) -> int:
        with self._locked():
            data = self._load_or_init()
            used = int(data.get("used") or 0)
            if used >= self.max_requests:
                raise BudgetExhaustedError(
                    f"Wire budget ({self.campaign}) exhausted ({used}/{self.max_requests}) before {label} ({method} {classify_url_kind(url)})"
                )
            used += 1
            data["used"] = used
            self._save(data)
            return used

    def append_log(self, entry: dict[str, Any]) -> None:
        with self._locked():
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            try:
                os.chmod(self.log_path, 0o600)
            except OSError:
                pass

    def reconcile_external(self, external_id: str, count: int, label: str) -> dict[str, Any]:
        """Idempotently record wire requests spent by another entrypoint in the same campaign."""
        with self._locked():
            data = self._load_or_init()
            reconciled = data.setdefault("reconciledExternal", {})
            if external_id in reconciled:
                return {"added": 0, "used": int(data.get("used") or 0), "maxRequests": self.max_requests, "alreadyReconciled": True}
            n = max(0, int(count))
            used = int(data.get("used") or 0) + n
            data["used"] = used
            reconciled[external_id] = {"count": n, "label": label, "reconciledAt": now_iso()}
            self._save(data)
            return {"added": n, "used": used, "maxRequests": self.max_requests, "alreadyReconciled": False}


class _NoAutoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _strip_proxy_opener(handlers: list[Any]) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def wire_fetch(
    budget: WireBudget,
    *,
    label: str,
    hypothesis: str,
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 45.0,
    max_redirects: int = 3,
    evidence_store: EvidenceStore | None = None,
    source_type: str = "",
    target_id: str = "",
    page_kind: str = "",
    retention_class: str = "live-intermediate",
) -> dict[str, Any]:
    """Issue a single logical HTTP request while charging EVERY hop to WireBudget."""
    provider = provider_for_url(url)
    require_local_collector(provider)
    req_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    current_url = url
    current_method = method.upper()
    current_data = data
    hops = 0
    logical_id = uuid.uuid4().hex[:16]
    run_id = os.environ.get("CHINA_CHESS_TELEMETRY_RUN_ID", "").strip() or f"p1-{budget.campaign}"
    total_started = time.monotonic()

    while True:
        seq = budget.reserve_one(label, hypothesis, current_method, current_url)
        reserve_provider_request(provider)
        req = urllib.request.Request(
            current_url,
            data=current_data,
            headers=req_headers,
            method=current_method,
        )
        opener = _strip_proxy_opener([
            urllib.request.HTTPSHandler(context=tls_context()),
            _NoAutoRedirectHandler(),
        ])
        hop_started = time.monotonic()
        status_code: int | None = None
        location = ""
        body = b""
        resp_headers: dict[str, str] = {}
        err_code = ""
        outcome = "ok"

        try:
            with opener.open(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", None) or getattr(resp, "code", None)
                body = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                final_url = resp.geturl()
            if _looks_blocked(body):
                outcome = "blocked"
                err_code = "SOURCE_BLOCKED_OR_RATE_LIMITED"
                record_provider_result(provider, False)
            else:
                record_provider_result(provider, True)
        except urllib.error.HTTPError as err:
            status_code = err.code
            resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
            location = resp_headers.get("location", "")
            if status_code in {301, 302, 303, 307, 308} and location:
                outcome = "redirect"
                record_provider_result(provider, True)
            else:
                outcome = "http-error"
                err_code = f"HTTP_{status_code}"
                body = err.read() if hasattr(err, "read") else b""
                record_provider_result(provider, False)
                if status_code in {403, 429}:
                    err_code = "SOURCE_BLOCKED_OR_RATE_LIMITED"
        except Exception as exc:  # noqa: BLE001
            outcome = "error"
            err_code = type(exc).__name__
            record_provider_result(provider, False)

        elapsed_ms = int((time.monotonic() - hop_started) * 1000)
        parsed = urllib.parse.urlparse(current_url)
        sha256 = hashlib.sha256(body).hexdigest() if body else ""
        log_row = {
            "seq": seq,
            "ts": now_iso(),
            "label": label,
            "hypothesis": hypothesis,
            "method": current_method,
            "host": parsed.hostname,
            "urlKind": classify_url_kind(current_url),
            "statusCode": status_code,
            "redirectHop": hops,
            "bytes": len(body),
            "elapsedMs": elapsed_ms,
            "outcome": outcome,
            "errorCode": err_code or None,
            "sha256": sha256 or None,
        }
        budget.append_log(log_row)
        record_http_request(
            provider=provider,
            url=current_url,
            method=current_method,
            purpose=f"p1-probe:{hypothesis}:{label}",
            target_id=target_id,
            status_code=status_code,
            redirect_hops=0,
            byte_count=len(body),
            elapsed_ms=elapsed_ms,
            outcome=outcome,
            error_code=err_code,
            run_id=run_id,
            logical_id=logical_id,
            hop_index=hops,
        )

        if outcome == "redirect":
            hops += 1
            if hops > max_redirects:
                raise SourceHTTPError("TOO_MANY_REDIRECTS", f"{label} exceeded {max_redirects} redirects")
            current_url = urllib.parse.urljoin(current_url, location)
            if status_code in {301, 302, 303}:
                current_method = "GET"
                current_data = None
            req_headers["Referer"] = url
            continue

        if outcome == "blocked":
            raise SourceHTTPError("SOURCE_BLOCKED_OR_RATE_LIMITED", f"{label} blocked (HTTP {status_code})")

        if evidence_store is not None and body:
            evidence_store.put(
                source_type=source_type or "p1-probe",
                target_id=target_id or label,
                page_kind=page_kind or label,
                body=body,
                request_url=url,
                final_url=current_url,
                fetched_at=now_iso(),
                run_id="p1-validation",
                retention_class=retention_class,
                meta={"hypothesis": hypothesis, "label": label, "hops": hops, "statusCode": status_code},
            )

        return {
            "label": label,
            "hypothesis": hypothesis,
            "requestURL": url,
            "finalURL": current_url,
            "statusCode": status_code,
            "hops": hops,
            "body": body,
            "text": decode_response(body) if body else "",
            "headers": resp_headers,
            "sha256": sha256,
            "outcome": outcome,
            "errorCode": err_code,
            "totalElapsedMs": int((time.monotonic() - total_started) * 1000),
        }


def extract_form(html_text: str, base_url: str) -> dict[str, Any]:
    parser = FormParser(base_url)
    parser.feed(html_text)
    return {"base_url": base_url, "action_url": parser.action_url, "fields": dict(parser.fields)}


def extract_last_update(text: str) -> str:
    m = re.search(r"Last update\s+([0-9.:/ -]+)", text, re.I)
    return m.group(1).strip() if m else ""


def extract_tnr_links(text: str, own_tid: str = "") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for tid, label in re.findall(r'<a\b[^>]*href=["\'][^"\']*?tnr(\d+)\.aspx[^"\']*["\'][^>]*>(.*?)</a>', text, re.I | re.S):
        if tid == own_tid or tid in seen:
            continue
        seen.add(tid)
        clean_label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", label))).strip()
        out.append({"tnr": tid, "label": clean_label[:120]})
    return out


def extract_pgn_signals(text: str) -> dict[str, Any]:
    lower = text.lower()
    has_games_nav = bool(re.search(r">\s*(?:games|partien|pgn)\s*<", lower))
    has_pgn_href = bool(re.search(r'href=["\'][^"\']*(?:pgn|art=17|partiesuche)[^"\']*["\']', lower))
    has_excel_href = bool(re.search(r'href=["\'][^"\']*(?:excel|xlsx|art=28|export)[^"\']*["\']', lower))
    fide_ids = sorted(set(re.findall(r"ratings\.fide\.com/tournament_information\.phtml\?event=(\d+)", text, re.I)))
    has_cb_details = bool(re.search(r'name=["\']cb_alleDetails["\']', text, re.I))
    has_hidden_note = "older than 5 days" in lower
    return {
        "hasGamesNav": has_games_nav,
        "hasPgnHref": has_pgn_href,
        "hasExcelHref": has_excel_href,
        "fideEventIDs": fide_ids,
        "hasCbAlleDetails": has_cb_details,
        "has5DayCollapseNote": has_hidden_note,
    }


def extract_select_options(html_text: str) -> dict[str, list[dict[str, str]]]:
    result: dict[str, list[dict[str, str]]] = {}
    for name, body in re.findall(r'<select\b[^>]*name=["\']([^"\']+)["\'][^>]*>(.*?)</select>', html_text, re.I | re.S):
        opts = []
        for val, lbl in re.findall(r'<option\b[^>]*value=["\']([^"\']*)["\'][^>]*>(.*?)</option>', body, re.I | re.S):
            opts.append({"value": val, "label": html.unescape(re.sub(r"<[^>]+>", "", lbl)).strip()})
        if opts:
            result[name] = opts[:20]
    return result


def extract_input_names(html_text: str) -> list[str]:
    names = sorted(set(re.findall(r'<input\b[^>]*name=["\']([^"\']+)["\']', html_text, re.I)))
    return [n for n in names if not n.startswith("__")]


def parse_crosstable_summary(html_text: str, base_url: str, m3_json: dict[str, Any] | None = None) -> dict[str, Any]:
    """Delegate crosstable verification to Scripts/crosstable_verify.py (R09)."""
    from crosstable_verify import verify_crosstable

    return verify_crosstable(html_text, base_url, m3_json=m3_json)


def parse_starting_rank_diff(html_text: str, base_url: str, m3_json: dict[str, Any] | None = None) -> dict[str, Any]:
    from sync_chess_results_event import extract_event_dates, extract_fide_event_id, parse_html, parse_players

    parser = parse_html(html_text, base_url)
    players = parse_players(parser)
    d_begin, d_end = extract_event_dates(parser)
    fide_id = extract_fide_event_id(parser)
    summary: dict[str, Any] = {
        "parsedPlayers": len(players),
        "dateBegin": d_begin or None,
        "dateEnd": d_end or None,
        "fideEventID": fide_id or None,
        "lastUpdate": extract_last_update(html_text),
        "signals": extract_pgn_signals(html_text),
    }
    if m3_json:
        m3_players = {str(p.get("playerNo")): p for p in (m3_json.get("players") or [])}
        common = set(players) & set(m3_players)
        field_diffs = 0
        sample_diffs = []
        for no in sorted(common):
            for field in ("name", "fideID", "federation", "rating", "club"):
                a = str(players[no].get(field) or "")
                b = str(m3_players[no].get(field) or "")
                if a != b:
                    field_diffs += 1
                    if len(sample_diffs) < 5:
                        sample_diffs.append({"no": no, "field": field, "new": a, "m3": b})
        summary["m3Diff"] = {
            "m3Count": len(m3_players),
            "common": len(common),
            "onlyInNew": len(set(players) - set(m3_players)),
            "onlyInM3": len(set(m3_players) - set(players)),
            "fieldDiffs": field_diffs,
            "sampleDiffs": sample_diffs,
            "m3DateBegin": m3_json.get("dateBegin"),
            "m3DateEnd": m3_json.get("dateEnd"),
            "m3FideEventID": m3_json.get("fideEventID"),
        }
    return summary


def load_kimi_event(tid: str) -> dict[str, Any] | None:
    p = pathlib.Path(f"/Volumes/AI/coding/kimi/data/generated/chess-results-event-details/tnr{tid}.json")
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Run budgeted P1/Round-2 source capability probes.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--campaign", default="round1", help="Budget campaign name (round1 is immutable 30/30).")
    parser.add_argument("--max-requests", type=int, default=MAX_WIRE_REQUESTS)
    parser.add_argument("--large-tid", default="", help="Round 2 H08 large historical individual event TNR.")
    parser.add_argument("--team-tid", default="1489163", help="Round 2 H08 historical team event TNR.")
    parser.add_argument("--live-tid", default=LIVE_EVENT_DEFAULT, help="Round 2 H07 ongoing event TNR.")
    parser.add_argument("--keyword", default="棋协大师赛", help="Round 2 H03 TurnierSuche keyword.")
    parser.add_argument("--date-from", default="2026-12-04", help="B72h inclusive start date (YYYY-MM-DD).")
    parser.add_argument("--date-to", default="2027-01-02", help="B72h inclusive end date (YYYY-MM-DD).")
    parser.add_argument(
        "--step",
        choices=[
            "all", "h01", "events", "h08", "h06", "h03-forms", "h03", "live-t2", "h03-h06-finalize",
            "r2-h08", "r2-h03", "r2-1571719", "r2-h07",
            "b72h-domestic", "b72h-overseas",
        ],
        default="all",
    )
    args = parser.parse_args()

    # Refuse proxy env vars for source traffic
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(var, None)

    root = p1_root()
    campaign = args.campaign.strip() or "round1"
    budget = WireBudget(root, args.max_requests, campaign=campaign)
    ev_store = EvidenceStore()
    report_path = root / ("results.json" if campaign == "round1" else f"results-{re.sub(r'[^a-z0-9_-]', '', campaign.lower())}.json")
    results: dict[str, Any] = (
        json.loads(report_path.read_text(encoding="utf-8"))
        if report_path.exists()
        else {"schemaVersion": 1, "campaign": f"chessdb-v0.3-p1-{campaign}", "probes": {}}
    )

    def save_results() -> None:
        results["budgetUsed"] = budget.used
        results["budgetMax"] = budget.max_requests
        results["updatedAt"] = now_iso()
        tmp = report_path.with_name(f".{report_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, report_path)

    if args.dry_run:
        print(json.dumps({"budgetUsed": budget.used, "budgetRemaining": budget.remaining, "max": budget.max_requests}))
        return 0

    try:
        # ---- H01: CHN directory full capture (1 req) ----
        if args.step in {"all", "h01"} and "H01_chn_dir" not in results["probes"]:
            r = wire_fetch(
                budget, label="H01_chn_dir", hypothesis="H01",
                url="https://s3.chess-results.com/fed.aspx?lan=1&fed=CHN",
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="CHN", page_kind="fed-chn", retention_class="live-intermediate",
            )
            links = extract_tnr_links(r["text"])
            master_re = re.compile(r"棋协大师赛|\bCCA\s+Master\s+(?:Tournament|Championship)\b", re.I)
            pub_events_path = pathlib.Path("/Volumes/AI/coding/kimi/docs/data/index/public-events.json")
            pub_tnrs = set()
            if pub_events_path.is_file():
                pub_tnrs = {str(e.get("tournamentID")) for e in json.loads(pub_events_path.read_text()).get("events", []) if e.get("tournamentID")}
            cs_path = local_state_root() / "chess-results" / "capture-state.json"
            cs_tnrs = set()
            if cs_path.is_file():
                cs_tnrs = {k for k, v in json.loads(cs_path.read_text()).get("events", {}).items() if v.get("status") == "complete"}
            master_links = [x for x in links if master_re.search(x["label"])]
            non_master = [x for x in links if not master_re.search(x["label"])]
            results["probes"]["H01_chn_dir"] = {
                "statusCode": r["statusCode"],
                "hops": r["hops"],
                "bytes": len(r["body"]),
                "totalUniqueTNRs": len(links),
                "masterTNRs": len(master_links),
                "nonMasterTNRs": len(non_master),
                "newMasterNotInPublicOrCapture": sum(1 for x in master_links if x["tnr"] not in pub_tnrs and x["tnr"] not in cs_tnrs),
                "newNonMasterNotInPublicOrCapture": sum(1 for x in non_master if x["tnr"] not in pub_tnrs and x["tnr"] not in cs_tnrs),
                "inPublicEvents": sum(1 for x in links if x["tnr"] in pub_tnrs),
                "inCaptureComplete": sum(1 for x in links if x["tnr"] in cs_tnrs),
                "sampleNonMaster": non_master[:15],
                "sampleMaster": master_links[:10],
            }
            save_results()

        # ---- H02 + H04 + H05 + H06 + H07 on <5d large events & team & RR ----
        if args.step in {"all", "events"}:
            # tnr1571719: HK Open 2026 (<5d, 212p >150, multi-group, PGN, FIDE 473232)
            if "H04_1571719" not in results["probes"]:
                r = wire_fetch(
                    budget, label="H04_1571719_turdet", hypothesis="H04",
                    url="https://s3.chess-results.com/tnr1571719.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1571719", page_kind="turdet-zeilen99999", retention_class="final-event",
                )
                diff = parse_starting_rank_diff(r["text"], r["finalURL"], load_kimi_event("1571719"))
                siblings = extract_tnr_links(r["text"], own_tid="1571719")
                results["probes"]["H04_1571719"] = {"statusCode": r["statusCode"], "hops": r["hops"], "bytes": len(r["body"]), "diff": diff, "siblingCount": len(siblings), "siblings": siblings[:20]}
                save_results()

            if "H05_1571719" not in results["probes"]:
                r = wire_fetch(
                    budget, label="H05_1571719_art4", hypothesis="H05",
                    url="https://s3.chess-results.com/tnr1571719.aspx?lan=1&art=4&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1571719", page_kind="crosstable-art4", retention_class="final-event",
                )
                results["probes"]["H05_1571719"] = {"statusCode": r["statusCode"], "hops": r["hops"], "bytes": len(r["body"]), "crosstable": parse_crosstable_summary(r["text"], r["finalURL"], load_kimi_event("1571719"))}
                save_results()

            # tnr1571572: 2026 CCA Master Finals Open (<5d, 181p >150, multi-group)
            if "H04_1571572" not in results["probes"]:
                r = wire_fetch(
                    budget, label="H04_1571572_turdet", hypothesis="H04",
                    url="https://s3.chess-results.com/tnr1571572.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1571572", page_kind="turdet-zeilen99999", retention_class="final-event",
                )
                diff = parse_starting_rank_diff(r["text"], r["finalURL"], None)
                siblings = extract_tnr_links(r["text"], own_tid="1571572")
                results["probes"]["H04_1571572"] = {"statusCode": r["statusCode"], "hops": r["hops"], "bytes": len(r["body"]), "diff": diff, "siblingCount": len(siblings), "siblings": siblings[:20]}
                save_results()

            if "H05_1571572" not in results["probes"]:
                r = wire_fetch(
                    budget, label="H05_1571572_art4", hypothesis="H05",
                    url="https://s3.chess-results.com/tnr1571572.aspx?lan=1&art=4&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1571572", page_kind="crosstable-art4", retention_class="final-event",
                )
                results["probes"]["H05_1571572"] = {"statusCode": r["statusCode"], "hops": r["hops"], "bytes": len(r["body"]), "crosstable": parse_crosstable_summary(r["text"], r["finalURL"], None)}
                save_results()

            # Ongoing live event T1 (H02/H04/H07)
            if "H07_live_t1" not in results["probes"]:
                r_det = wire_fetch(
                    budget, label="H07_live_t1_turdet", hypothesis="H07",
                    url=f"https://s3.chess-results.com/tnr{LIVE_EVENT_DEFAULT}.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id=LIVE_EVENT_DEFAULT, page_kind="live-t1-turdet", retention_class="live-intermediate",
                )
                r_st = wire_fetch(
                    budget, label="H07_live_t1_art1", hypothesis="H07",
                    url=f"https://s3.chess-results.com/tnr{LIVE_EVENT_DEFAULT}.aspx?lan=1&art=1&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id=LIVE_EVENT_DEFAULT, page_kind="live-t1-art1", retention_class="live-intermediate",
                )
                sibs = extract_tnr_links(r_det["text"], own_tid=LIVE_EVENT_DEFAULT)
                results["probes"]["H07_live_t1"] = {
                    "tid": LIVE_EVENT_DEFAULT,
                    "turdetLastUpdate": extract_last_update(r_det["text"]),
                    "turdetSignals": extract_pgn_signals(r_det["text"]),
                    "turdetSiblings": len(sibs),
                    "turdetSampleSiblings": sibs[:10],
                    "art1StatusCode": r_st["statusCode"],
                    "art1Sha256": r_st["sha256"],
                    "art1LastUpdate": extract_last_update(r_st["text"]),
                    "art1Bytes": len(r_st["body"]),
                    "ts": now_iso(),
                }
                save_results()

            # Team event tnr1489163 (176p, M3 baseline)
            if "H04_team_1489163" not in results["probes"]:
                r_t0 = wire_fetch(
                    budget, label="H04_team_1489163_turdet", hypothesis="H04",
                    url="https://s3.chess-results.com/tnr1489163.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1489163", page_kind="turdet-zeilen99999", retention_class="final-event",
                )
                r_t4 = wire_fetch(
                    budget, label="H05_team_1489163_art4", hypothesis="H05",
                    url="https://s3.chess-results.com/tnr1489163.aspx?lan=1&art=4&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1489163", page_kind="crosstable-art4", retention_class="final-event",
                )
                results["probes"]["H04_team_1489163"] = {
                    "turdetStatus": r_t0["statusCode"],
                    "turdetBytes": len(r_t0["body"]),
                    "turdetDiff": parse_starting_rank_diff(r_t0["text"], r_t0["finalURL"], load_kimi_event("1489163")),
                    "art4Status": r_t4["statusCode"],
                    "art4Bytes": len(r_t4["body"]),
                    "art4": parse_crosstable_summary(r_t4["text"], r_t4["finalURL"], load_kimi_event("1489163")),
                }
                save_results()

            # Round-robin tnr1497534 (10p, 9rd, M3 baseline)
            if "H05_rr_1497534" not in results["probes"]:
                r_rr = wire_fetch(
                    budget, label="H05_rr_1497534_art4", hypothesis="H05",
                    url="https://s3.chess-results.com/tnr1497534.aspx?lan=1&art=4&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id="1497534", page_kind="crosstable-art4", retention_class="final-event",
                )
                results["probes"]["H05_rr_1497534"] = {
                    "statusCode": r_rr["statusCode"],
                    "bytes": len(r_rr["body"]),
                    "crosstable": parse_crosstable_summary(r_rr["text"], r_rr["finalURL"], load_kimi_event("1497534")),
                }
                save_results()

        # ---- H08: Historical (>5d) cb_alleDetails expansion + H05 art=4 ----
        if args.step in {"all", "h08"} and "H08_1478137" not in results["probes"]:
            r_get = wire_fetch(
                budget, label="H08_1478137_get", hypothesis="H08",
                url="https://s3.chess-results.com/tnr1478137.aspx?lan=1&art=0&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="1478137", page_kind="h08-pre-expand", retention_class="final-event",
            )
            form = extract_form(r_get["text"], r_get["finalURL"])
            fields = dict(form["fields"])
            m_btn = re.search(r'<input\b[^>]*name=["\']cb_alleDetails["\'][^>]*value=["\']([^"\']*)["\']', r_get["text"], re.I)
            fields["cb_alleDetails"] = html.unescape(m_btn.group(1)) if m_btn else "Show tournament details"
            body = urllib.parse.urlencode(fields).encode("utf-8")
            r_post = wire_fetch(
                budget, label="H08_1478137_post_expand", hypothesis="H08",
                url=form["action_url"],
                method="POST",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="1478137", page_kind="h08-post-expand", retention_class="final-event",
            )
            r_art4 = wire_fetch(
                budget, label="H05_1478137_art4", hypothesis="H05",
                url="https://s3.chess-results.com/tnr1478137.aspx?lan=1&art=4&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="1478137", page_kind="crosstable-art4", retention_class="final-event",
            )
            pre_sig = extract_pgn_signals(r_get["text"])
            post_sig = extract_pgn_signals(r_post["text"])
            post_sibs = extract_tnr_links(r_post["text"], own_tid="1478137")
            results["probes"]["H08_1478137"] = {
                "getStatus": r_get["statusCode"],
                "getHops": r_get["hops"],
                "getBytes": len(r_get["body"]),
                "preSignals": pre_sig,
                "postStatus": r_post["statusCode"],
                "postHops": r_post["hops"],
                "postBytes": len(r_post["body"]),
                "postSignals": post_sig,
                "postDiff": parse_starting_rank_diff(r_post["text"], r_post["finalURL"], load_kimi_event("1478137")),
                "postSiblingCount": len(post_sibs),
                "postSiblings": post_sibs[:20],
                "art4Status": r_art4["statusCode"],
                "art4": parse_crosstable_summary(r_art4["text"], r_art4["finalURL"], load_kimi_event("1478137")),
            }
            save_results()

        # ---- H06: PGN signal edge cases ----
        if args.step in {"all", "h06"} and "H06_edges" not in results["probes"]:
            # tnr859389 has PGN only on rounds 3..9 (NO PGN on rd 1-2!)
            r_late_det = wire_fetch(
                budget, label="H06_859389_turdet", hypothesis="H06",
                url="https://s3.chess-results.com/tnr859389.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="859389", page_kind="h06-turdet", retention_class="final-event",
            )
            r_late_r1 = wire_fetch(
                budget, label="H06_859389_rd1", hypothesis="H06",
                url="https://s3.chess-results.com/tnr859389.aspx?lan=1&art=2&rd=1&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="859389", page_kind="h06-rd1", retention_class="final-event",
            )
            # tnr1573407 has NO CR PGN but HAS fideEventID=517573 (<5d ended 2026-12-27)
            r_fide_only = wire_fetch(
                budget, label="H06_1573407_turdet", hypothesis="H06",
                url="https://s3.chess-results.com/tnr1573407.aspx?lan=1&art=0&turdet=YES&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="1573407", page_kind="h06-turdet", retention_class="final-event",
            )
            results["probes"]["H06_edges"] = {
                "lateOnly_859389_turdet": {"status": r_late_det["statusCode"], "signals": extract_pgn_signals(r_late_det["text"])},
                "lateOnly_859389_rd1": {"status": r_late_r1["statusCode"], "signals": extract_pgn_signals(r_late_r1["text"])},
                "fideOnly_1573407_turdet": {"status": r_fide_only["statusCode"], "signals": extract_pgn_signals(r_fide_only["text"])},
            }
            save_results()

        # ---- H03 forms only (2 reqs) so POST field names are exact ----
        if args.step == "h03-forms" and "H03_forms" not in results["probes"]:
            ts_get = wire_fetch(
                budget, label="H03_turniersuche_get", hypothesis="H03",
                url="https://s3.chess-results.com/TurnierSuche.aspx?lan=1",
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="form", retention_class="low-value",
            )
            ss_get = wire_fetch(
                budget, label="H03_spielersuche_get", hypothesis="H03",
                url="https://s3.chess-results.com/SpielerSuche.aspx?lan=1",
                evidence_store=ev_store, source_type="chess-results-player-search",
                target_id="SpielerSuche", page_kind="form", retention_class="low-value",
            )
            results["probes"]["H03_forms"] = {
                "turnierSucheInputs": extract_input_names(ts_get["text"]),
                "turnierSucheSelects": extract_select_options(ts_get["text"]),
                "spielerSucheInputs": extract_input_names(ss_get["text"]),
                "spielerSucheSelects": extract_select_options(ss_get["text"]),
                "tsAction": extract_form(ts_get["text"], ts_get["finalURL"])["action_url"],
                "ssAction": extract_form(ss_get["text"], ss_get["finalURL"])["action_url"],
            }
            save_results()

        # ---- H03: TurnierSuche & SpielerSuche batch probes (reuses cached forms when present) ----
        if args.step in {"all", "h03"} and "H03_batch" not in results["probes"]:
            out_h03: dict[str, Any] = {}
            cached_ts = ev_store.get_latest("chess-results-directory", "TurnierSuche", "form")
            if cached_ts is not None:
                ts_text, ts_url = decode_response(cached_ts["body"]), cached_ts["url"]
            else:
                ts_get = wire_fetch(
                    budget, label="H03_turniersuche_get", hypothesis="H03",
                    url="https://s3.chess-results.com/TurnierSuche.aspx?lan=1",
                    evidence_store=ev_store, source_type="chess-results-directory",
                    target_id="TurnierSuche", page_kind="form", retention_class="low-value",
                )
                ts_text, ts_url = ts_get["text"], ts_get["finalURL"]
            ts_form = extract_form(ts_text, ts_url)
            out_h03["turnierSucheInputs"] = extract_input_names(ts_text)
            out_h03["turnierSucheSelects"] = extract_select_options(ts_text)

            # POST A: FED=CHN, 2026-12-01..2026-12-30 (check exact field names from form!)
            f_ts1 = dict(ts_form["fields"])
            for k in list(f_ts1):
                lk = k.lower()
                if "txt_tnr" in lk or "txt_bez" in lk or "txt_ort" in lk or "txt_schiedsrichter" in lk:
                    f_ts1[k] = ""
            if "ctl00$P1$combo_land" in f_ts1:
                f_ts1["ctl00$P1$combo_land"] = "CHN"
            elif "ctl00$P1$txt_fed" in f_ts1:
                f_ts1["ctl00$P1$txt_fed"] = "CHN"
            if "ctl00$P1$txt_von_tag" in f_ts1:
                f_ts1["ctl00$P1$txt_von_tag"] = "2026-12-01"
            if "ctl00$P1$txt_bis_tag" in f_ts1:
                f_ts1["ctl00$P1$txt_bis_tag"] = "2026-12-30"
            if "ctl00$P1$combo_anzahl_zeilen" in f_ts1:
                f_ts1["ctl00$P1$combo_anzahl_zeilen"] = "5"
            if "ctl00$P1$cb_suchen" in f_ts1:
                f_ts1["ctl00$P1$cb_suchen"] = "Search"
            ts_post1 = wire_fetch(
                budget, label="H03_turniersuche_chn_30d", hypothesis="H03",
                url=ts_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ts1).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="chn-30d", retention_class="player-search",
            )
            ts_links1 = extract_tnr_links(ts_post1["text"])
            out_h03["turnierSucheCHN30d"] = {
                "status": ts_post1["statusCode"],
                "bytes": len(ts_post1["body"]),
                "tnrCount": len(ts_links1),
                "sample": ts_links1[:15],
                "usedFields": {k: v for k, v in f_ts1.items() if not k.startswith("__") and v},
            }

            # POST B: keyword "棋协大师赛" on TurnierSuche
            f_ts2 = dict(ts_form["fields"])
            for k in list(f_ts2):
                if "txt_bez" in k.lower():
                    f_ts2[k] = "棋协大师赛"
            if "ctl00$P1$combo_anzahl_zeilen" in f_ts2:
                f_ts2["ctl00$P1$combo_anzahl_zeilen"] = "5"
            if "ctl00$P1$cb_suchen" in f_ts2:
                f_ts2["ctl00$P1$cb_suchen"] = "Search"
            ts_post2 = wire_fetch(
                budget, label="H03_turniersuche_kw_master", hypothesis="H03",
                url=ts_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ts2).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="kw-master", retention_class="player-search",
            )
            ts_links2 = extract_tnr_links(ts_post2["text"])
            out_h03["turnierSucheKWMaster"] = {
                "status": ts_post2["statusCode"],
                "bytes": len(ts_post2["body"]),
                "tnrCount": len(ts_links2),
                "sample": ts_links2[:10],
            }

            # 2) SpielerSuche (reuse cached form if already fetched)
            cached_ss = ev_store.get_latest("chess-results-player-search", "SpielerSuche", "form")
            if cached_ss is not None:
                ss_text, ss_url = decode_response(cached_ss["body"]), cached_ss["url"]
            else:
                ss_get = wire_fetch(
                    budget, label="H03_spielersuche_get", hypothesis="H03",
                    url="https://s3.chess-results.com/SpielerSuche.aspx?lan=1",
                    evidence_store=ev_store, source_type="chess-results-player-search",
                    target_id="SpielerSuche", page_kind="form", retention_class="low-value",
                )
                ss_text, ss_url = ss_get["text"], ss_get["finalURL"]
            ss_form = extract_form(ss_text, ss_url)
            out_h03["spielerSucheInputs"] = extract_input_names(ss_text)
            out_h03["spielerSucheSelects"] = extract_select_options(ss_text)

            from crawl_player_events import _extract_rows

            def post_ss(label: str, overrides: dict[str, str], page_kind: str) -> dict[str, Any]:
                fields = dict(ss_form["fields"])
                fields["ctl00$P1$txt_nachname"] = ""
                fields["ctl00$P1$txt_vorname"] = ""
                fields["ctl00$P1$txt_verein"] = ""
                fields["ctl00$P1$txt_fideID"] = ""
                fields["ctl00$P1$txt_FED"] = ""
                fields["ctl00$P1$txt_von_tag"] = ""
                fields["ctl00$P1$txt_bis_tag"] = ""
                fields["ctl00$P1$combo_Sort"] = "2"
                fields["ctl00$P1$combo_anzahl_zeilen"] = "5"
                fields["ctl00$P1$cb_suchen"] = "Search"
                fields.update(overrides)
                resp = wire_fetch(
                    budget, label=label, hypothesis="H03",
                    url=ss_form["action_url"], method="POST",
                    data=urllib.parse.urlencode(fields).encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ss_form["base_url"]},
                    evidence_store=ev_store, source_type="chess-results-player-search",
                    target_id="SpielerSuche", page_kind=page_kind, retention_class="player-search",
                )
                rows = _extract_rows(resp["text"], resp["finalURL"])
                tnrs = sorted({r["tnrid"] for r in rows})
                no_fide = sum(1 for r in rows if not r.get("fide_id_seen"))
                feds = {}
                for r in rows:
                    f = r.get("federation") or ""
                    feds[f] = feds.get(f, 0) + 1
                dates = sorted({r.get("end_date") for r in rows if r.get("end_date")})
                has_hk = "1571719" in tnrs or "1470614" in tnrs
                has_sitges = "1518827" in tnrs
                return {
                    "status": resp["statusCode"],
                    "bytes": len(resp["body"]),
                    "rowCount": len(rows),
                    "uniqueTNRs": len(tnrs),
                    "rowsWithoutFideID": no_fide,
                    "topFederations": sorted(feds.items(), key=lambda x: -x[1])[:8],
                    "minDate": dates[0] if dates else None,
                    "maxDate": dates[-1] if dates else None,
                    "containsHKOpen1571719_or_1470614": has_hk,
                    "containsSitges1518827": has_sitges,
                    "sampleTNRs": tnrs[:15],
                }

            out_h03["spielerCHN_7d"] = post_ss(
                "H03_spielersuche_chn_7d",
                {"ctl00$P1$txt_FED": "CHN", "ctl00$P1$txt_von_tag": "2026-12-23", "ctl00$P1$txt_bis_tag": "2026-12-30"},
                "chn-7d",
            )
            out_h03["spielerCHN_2d"] = post_ss(
                "H03_spielersuche_chn_2d",
                {"ctl00$P1$txt_FED": "CHN", "ctl00$P1$txt_von_tag": "2026-12-28", "ctl00$P1$txt_bis_tag": "2026-12-30"},
                "chn-2d",
            )
            out_h03["spielerCHN_overseas_30d"] = post_ss(
                "H03_spielersuche_chn_overseas_30d",
                {"ctl00$P1$txt_FED": "CHN", "ctl00$P1$cbox_ausland": "on", "ctl00$P1$txt_von_tag": "2026-12-01", "ctl00$P1$txt_bis_tag": "2026-12-30"},
                "chn-overseas-30d",
            )
            # Form-reuse test: pick one cached FIDE ID from evidence store
            with contextlib.closing(sqlite3.connect(str(ev_store.index_path))) as conn:
                cached_row = conn.execute(
                    "SELECT target_id FROM records WHERE source_type='chess-results-player-search' AND target_id GLOB '[0-9]*' ORDER BY fetched_at DESC LIMIT 1"
                ).fetchone()
            if cached_row:
                fid = cached_row[0]
                cached_obj = ev_store.get_latest("chess-results-player-search", fid, "search-result")
                cached_rows = _extract_rows(decode_response(cached_obj["body"]), "https://s3.chess-results.com/SpielerSuche.aspx?lan=1") if cached_obj else []
                reuse_res = post_ss(
                    "H03_spielersuche_form_reuse",
                    {"ctl00$P1$txt_fideID": fid, "ctl00$P1$cbox_FIDE": "on"},
                    "form-reuse-check",
                )
                reuse_res["cachedRowCount"] = len(cached_rows)
                reuse_res["rowCountEqual"] = reuse_res["rowCount"] == len(cached_rows)
                reuse_res["cachedTNRs"] = len({r["tnrid"] for r in cached_rows})
                reuse_res["tnrSetEqual"] = reuse_res["uniqueTNRs"] == reuse_res["cachedTNRs"]
                out_h03["formReuseEquivalence"] = reuse_res

            results["probes"]["H03_batch"] = out_h03
            save_results()

        # ---- Final 4 reserve probes (27..30/30): TurnierSuche w/ selects, non-empty form reuse, H06 859389 expand ----
        if args.step == "h03-h06-finalize" and "H03_H06_finalize" not in results["probes"]:
            fin: dict[str, Any] = {}
            from crawl_player_events import _extract_rows

            # Req 27: TurnierSuche CHN 30d with explicit <select> fields
            cached_ts = ev_store.get_latest("chess-results-directory", "TurnierSuche", "form")
            ts_text, ts_url = decode_response(cached_ts["body"]), cached_ts["url"]
            ts_form = extract_form(ts_text, ts_url)
            f_ts = dict(ts_form["fields"])
            for k in list(f_ts):
                lk = k.lower()
                if any(tok in lk for tok in ("txt_tnr", "txt_bez", "txt_ort", "txt_schiedsrichter", "txt_leiter", "txt_veranstalter", "txt_eventid")):
                    f_ts[k] = ""
            f_ts["ctl00$P1$combo_land"] = "CHN"
            f_ts["ctl00$P1$combo_art"] = "5"
            f_ts["ctl00$P1$combo_sort"] = "1"
            f_ts["ctl00$P1$combo_bedenkzeit"] = "0"
            f_ts["ctl00$P1$combo_anzahl_zeilen"] = "5"
            f_ts["ctl00$P1$txt_von_tag"] = "2026-12-01"
            f_ts["ctl00$P1$txt_bis_tag"] = "2026-12-30"
            f_ts["ctl00$P1$cb_suchen"] = "Search"
            ts_resp = wire_fetch(
                budget, label="H03_turniersuche_chn_30d_fixed", hypothesis="H03",
                url=ts_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ts).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="chn-30d-fixed", retention_class="player-search",
            )
            ts_links = extract_tnr_links(ts_resp["text"])
            fin["turnierSucheCHN30dFixed"] = {
                "status": ts_resp["statusCode"],
                "hops": ts_resp["hops"],
                "bytes": len(ts_resp["body"]),
                "tnrCount": len(ts_links),
                "sample": ts_links[:15],
            }

            # Req 28: SpielerSuche form-reuse equivalence on non-empty cached player (574013343, 9 rows)
            cached_ss = ev_store.get_latest("chess-results-player-search", "SpielerSuche", "form")
            ss_text, ss_url = decode_response(cached_ss["body"]), cached_ss["url"]
            ss_form = extract_form(ss_text, ss_url)
            target_fid = "574013343"
            cached_p = ev_store.get_latest("chess-results-player-search", target_fid, "search-result")
            cached_rows = _extract_rows(decode_response(cached_p["body"]), ss_url) if cached_p else []
            f_ss = dict(ss_form["fields"])
            for k in ("ctl00$P1$txt_nachname", "ctl00$P1$txt_vorname", "ctl00$P1$txt_verein", "ctl00$P1$txt_FED", "ctl00$P1$txt_Fed_tur", "ctl00$P1$txt_von_tag", "ctl00$P1$txt_bis_tag"):
                f_ss[k] = ""
            f_ss["ctl00$P1$txt_fideID"] = target_fid
            f_ss["ctl00$P1$combo_Sort"] = "2"
            f_ss["ctl00$P1$combo_anzahl_zeilen"] = "5"
            f_ss["ctl00$P1$cbox_FIDE"] = "on"
            f_ss["ctl00$P1$cb_suchen"] = "Search"
            ss_resp = wire_fetch(
                budget, label="H03_form_reuse_nonempty", hypothesis="H03",
                url=ss_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ss).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ss_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-player-search",
                target_id="SpielerSuche", page_kind=f"form-reuse-{target_fid}", retention_class="player-search",
            )
            reuse_rows = _extract_rows(ss_resp["text"], ss_resp["finalURL"])
            cached_tuples = sorted((r.get("tnrid", ""), r.get("end_date", ""), r.get("rank", "")) for r in cached_rows)
            reuse_tuples = sorted((r.get("tnrid", ""), r.get("end_date", ""), r.get("rank", "")) for r in reuse_rows)
            fin["formReuseNonEmpty"] = {
                "status": ss_resp["statusCode"],
                "hops": ss_resp["hops"],
                "bytes": len(ss_resp["body"]),
                "targetFideID": target_fid,
                "cachedRows": len(cached_rows),
                "reuseRows": len(reuse_rows),
                "exactTupleMatch": cached_tuples == reuse_tuples,
                "onlyInCached": sorted(set(cached_tuples) - set(reuse_tuples))[:5],
                "onlyInReuse": sorted(set(reuse_tuples) - set(cached_tuples))[:5],
            }

            # Reqs 29-30: H06 tnr859389 (>5d, PGN only on rounds 3..9) GET + POST cb_alleDetails
            r_get = wire_fetch(
                budget, label="H06_859389_get", hypothesis="H06",
                url="https://s3.chess-results.com/tnr859389.aspx?lan=1&art=0&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="859389", page_kind="h06-pre-expand", retention_class="final-event",
            )
            e_form = extract_form(r_get["text"], r_get["finalURL"])
            e_fields = dict(e_form["fields"])
            m_btn = re.search(r'<input\b[^>]*name=["\']cb_alleDetails["\'][^>]*value=["\']([^"\']*)["\']', r_get["text"], re.I)
            e_fields["cb_alleDetails"] = html.unescape(m_btn.group(1)) if m_btn else "Show tournament details"
            r_post = wire_fetch(
                budget, label="H06_859389_post_expand", hypothesis="H06",
                url=e_form["action_url"], method="POST",
                data=urllib.parse.urlencode(e_fields).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": e_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-event",
                target_id="859389", page_kind="h06-post-expand", retention_class="final-event",
            )
            sibs = extract_tnr_links(r_post["text"], own_tid="859389")
            fin["H06_859389_expand"] = {
                "getStatus": r_get["statusCode"],
                "postStatus": r_post["statusCode"],
                "postBytes": len(r_post["body"]),
                "preSignals": extract_pgn_signals(r_get["text"]),
                "postSignals": extract_pgn_signals(r_post["text"]),
                "postSiblingCount": len(sibs),
                "postSiblings": sibs[:15],
            }

            results["probes"]["H03_H06_finalize"] = fin
            save_results()

        # ---- H07 live event T2 (1 req) ----
        if args.step in {"all", "live-t2"} and "H07_live_t2" not in results["probes"] and "H07_live_t1" in results["probes"]:
            r_st2 = wire_fetch(
                budget, label="H07_live_t2_art1", hypothesis="H07",
                url=f"https://s3.chess-results.com/tnr{LIVE_EVENT_DEFAULT}.aspx?lan=1&art=1&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id=LIVE_EVENT_DEFAULT, page_kind="live-t2-art1", retention_class="live-intermediate",
            )
            t1 = results["probes"]["H07_live_t1"]
            results["probes"]["H07_live_t2"] = {
                "tid": LIVE_EVENT_DEFAULT,
                "art1StatusCode": r_st2["statusCode"],
                "art1Sha256": r_st2["sha256"],
                "art1LastUpdate": extract_last_update(r_st2["text"]),
                "art1Bytes": len(r_st2["body"]),
                "sha256Unchanged": r_st2["sha256"] == t1["art1Sha256"],
                "lastUpdateUnchanged": extract_last_update(r_st2["text"]) == t1["art1LastUpdate"],
                "ts": now_iso(),
            }
            save_results()

        # ---- Round 2 H08: large >150p historical + team cb_alleDetails (up to 4 reqs) ----
        if args.step == "r2-h08" and "R2_H08" not in results["probes"]:
            r2_h08: dict[str, Any] = {}
            if args.large_tid:
                tid = args.large_tid
                r_get = wire_fetch(
                    budget, label=f"R2_H08_{tid}_get", hypothesis="H08",
                    url=f"https://s3.chess-results.com/tnr{tid}.aspx?lan=1&art=0&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id=tid, page_kind="r2-h08-pre-expand", retention_class="final-event",
                )
                pre_diff = parse_starting_rank_diff(r_get["text"], r_get["finalURL"], load_kimi_event(tid))
                entry: dict[str, Any] = {
                    "tid": tid,
                    "getStatus": r_get["statusCode"],
                    "getBytes": len(r_get["body"]),
                    "pre": pre_diff,
                }
                if pre_diff["signals"]["hasCbAlleDetails"]:
                    form = extract_form(r_get["text"], r_get["finalURL"])
                    fields = dict(form["fields"])
                    m_btn = re.search(r'<input\b[^>]*name=["\']cb_alleDetails["\'][^>]*value=["\']([^"\']*)["\']', r_get["text"], re.I)
                    fields["cb_alleDetails"] = html.unescape(m_btn.group(1)) if m_btn else "Show tournament details"
                    r_post = wire_fetch(
                        budget, label=f"R2_H08_{tid}_post_expand", hypothesis="H08",
                        url=form["action_url"], method="POST",
                        data=urllib.parse.urlencode(fields).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": form["base_url"]},
                        evidence_store=ev_store, source_type="chess-results-event",
                        target_id=tid, page_kind="r2-h08-post-expand", retention_class="final-event",
                    )
                    entry["postStatus"] = r_post["statusCode"]
                    entry["postBytes"] = len(r_post["body"])
                    entry["post"] = parse_starting_rank_diff(r_post["text"], r_post["finalURL"], load_kimi_event(tid))
                    entry["postSiblingCount"] = len(extract_tnr_links(r_post["text"], own_tid=tid))
                r2_h08["largeEvent"] = entry
            if args.team_tid:
                tid = args.team_tid
                r_get = wire_fetch(
                    budget, label=f"R2_H08_team_{tid}_get", hypothesis="H08",
                    url=f"https://s3.chess-results.com/tnr{tid}.aspx?lan=1&art=0&zeilen=99999",
                    evidence_store=ev_store, source_type="chess-results-event",
                    target_id=tid, page_kind="r2-h08-team-pre-expand", retention_class="final-event",
                )
                pre_sig = extract_pgn_signals(r_get["text"])
                entry = {
                    "tid": tid,
                    "getStatus": r_get["statusCode"],
                    "getBytes": len(r_get["body"]),
                    "preSignals": pre_sig,
                    "preSiblings": len(extract_tnr_links(r_get["text"], own_tid=tid)),
                }
                if pre_sig["hasCbAlleDetails"]:
                    form = extract_form(r_get["text"], r_get["finalURL"])
                    fields = dict(form["fields"])
                    m_btn = re.search(r'<input\b[^>]*name=["\']cb_alleDetails["\'][^>]*value=["\']([^"\']*)["\']', r_get["text"], re.I)
                    fields["cb_alleDetails"] = html.unescape(m_btn.group(1)) if m_btn else "Show tournament details"
                    r_post = wire_fetch(
                        budget, label=f"R2_H08_team_{tid}_post_expand", hypothesis="H08",
                        url=form["action_url"], method="POST",
                        data=urllib.parse.urlencode(fields).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": form["base_url"]},
                        evidence_store=ev_store, source_type="chess-results-event",
                        target_id=tid, page_kind="r2-h08-team-post-expand", retention_class="final-event",
                    )
                    entry["postStatus"] = r_post["statusCode"]
                    entry["postBytes"] = len(r_post["body"])
                    entry["postSignals"] = extract_pgn_signals(r_post["text"])
                    entry["postSiblings"] = len(extract_tnr_links(r_post["text"], own_tid=tid))
                    entry["postLastUpdate"] = extract_last_update(r_post["text"])
                r2_h08["teamEvent"] = entry
            results["probes"]["R2_H08"] = r2_h08
            save_results()

        # ---- Round 2 H03: TurnierSuche keyword + PGN filter (up to 2 reqs) ----
        if args.step == "r2-h03" and "R2_H03" not in results["probes"]:
            cached_ts = ev_store.get_latest("chess-results-directory", "TurnierSuche", "form")
            if cached_ts:
                ts_text, ts_url = decode_response(cached_ts["body"]), cached_ts["url"]
            else:
                r_form = wire_fetch(
                    budget, label="R2_H03_turniersuche_form", hypothesis="H03",
                    url="https://s3.chess-results.com/TurnierSuche.aspx?lan=1",
                    evidence_store=ev_store, source_type="chess-results-directory",
                    target_id="TurnierSuche", page_kind="form", retention_class="player-search",
                )
                ts_text, ts_url = r_form["text"], r_form["finalURL"]
            ts_form = extract_form(ts_text, ts_url)
            selects = extract_select_options(ts_text)
            inputs = extract_input_names(ts_text)
            today = dt.date.today()
            start_180 = (today - dt.timedelta(days=180)).isoformat()
            f_kw = dict(ts_form["fields"])
            for k in list(f_kw):
                if k.startswith("ctl00$P1$txt_"):
                    f_kw[k] = ""
            f_kw["ctl00$P1$txt_bez"] = args.keyword
            f_kw["ctl00$P1$txt_von_tag"] = start_180
            f_kw["ctl00$P1$txt_bis_tag"] = today.isoformat()
            f_kw["ctl00$P1$combo_sort"] = "1"
            f_kw["ctl00$P1$combo_anzahl_zeilen"] = "5"
            f_kw["ctl00$P1$cb_suchen"] = "Search"
            r_kw = wire_fetch(
                budget, label="R2_H03_keyword", hypothesis="H03",
                url=ts_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_kw).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="r2-keyword", retention_class="player-search",
            )
            kw_links = extract_tnr_links(r_kw["text"])
            r2_h03: dict[str, Any] = {
                "keyword": args.keyword,
                "keywordStatus": r_kw["statusCode"],
                "keywordBytes": len(r_kw["body"]),
                "keywordTnrCount": len(kw_links),
                "keywordSample": kw_links[:12],
                "availableSelects": list(selects.keys()),
                "hasPgnCheckbox": any("part" in n.lower() or "pgn" in n.lower() for n in inputs),
            }
            # Second POST: CHN 90d with games/PGN checkbox if present in form
            pgn_chk = next((n for n in inputs if "partien" in n.lower() or "pgn" in n.lower()), "")
            if pgn_chk:
                f_pgn = dict(ts_form["fields"])
                for k in list(f_pgn):
                    if k.startswith("ctl00$P1$txt_"):
                        f_pgn[k] = ""
                f_pgn["ctl00$P1$combo_land"] = "CHN"
                f_pgn["ctl00$P1$txt_von_tag"] = (today - dt.timedelta(days=90)).isoformat()
                f_pgn["ctl00$P1$txt_bis_tag"] = today.isoformat()
                f_pgn["ctl00$P1$combo_sort"] = "1"
                f_pgn["ctl00$P1$combo_anzahl_zeilen"] = "5"
                f_pgn[pgn_chk] = "on"
                f_pgn["ctl00$P1$cb_suchen"] = "Search"
                r_pgn = wire_fetch(
                    budget, label="R2_H03_chn_pgn_filter", hypothesis="H03",
                    url=ts_form["action_url"], method="POST",
                    data=urllib.parse.urlencode(f_pgn).encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                    evidence_store=ev_store, source_type="chess-results-directory",
                    target_id="TurnierSuche", page_kind="r2-chn-pgn-filter", retention_class="player-search",
                )
                pgn_links = extract_tnr_links(r_pgn["text"])
                r2_h03["pgnFilterField"] = pgn_chk
                r2_h03["pgnFilterStatus"] = r_pgn["statusCode"]
                r2_h03["pgnFilterTnrCount"] = len(pgn_links)
                r2_h03["pgnFilterSample"] = pgn_links[:12]
            results["probes"]["R2_H03"] = r2_h03
            save_results()

        # ---- Round 2: tnr1571719 Round 9 & completion verification (2 reqs) ----
        if args.step == "r2-1571719" and "R2_1571719" not in results["probes"]:
            tid = "1571719"
            r_r9 = wire_fetch(
                budget, label="R2_1571719_art2_rd9", hypothesis="R04",
                url=f"https://s3.chess-results.com/tnr{tid}.aspx?lan=1&art=2&rd=9&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id=tid, page_kind="r2-art2-rd9", retention_class="live-intermediate",
            )
            r_st = wire_fetch(
                budget, label="R2_1571719_art1", hypothesis="R04",
                url=f"https://s3.chess-results.com/tnr{tid}.aspx?lan=1&art=1&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id=tid, page_kind="r2-art1", retention_class="live-intermediate",
            )
            from sync_chess_results_event import extract_event_dates, parse_html, pairing_data_row_count
            p_r9 = parse_html(r_r9["text"], r_r9["finalURL"])
            p_st = parse_html(r_st["text"], r_st["finalURL"])
            d_begin, d_end = extract_event_dates(p_st)
            results["probes"]["R2_1571719"] = {
                "tid": tid,
                "rd9Status": r_r9["statusCode"],
                "rd9PairingRows": pairing_data_row_count(p_r9),
                "rd9LastUpdate": extract_last_update(r_r9["text"]),
                "art1Status": r_st["statusCode"],
                "art1DateBegin": d_begin or None,
                "art1DateEnd": d_end or None,
                "art1LastUpdate": extract_last_update(r_st["text"]),
                "art1RoundLinks": sorted({int(x) for x in re.findall(r"[?&]rd=(\d+)", r_st["text"])}),
                "art1Signals": extract_pgn_signals(r_st["text"]),
                "ts": now_iso(),
            }
            save_results()

        # ---- Work Package B (72h): Single-entry live TurnierSuche CHN 30d (2 wire reqs: GET+POST) ----
        if args.step == "b72h-domestic":
            if budget.remaining < 2:
                raise BudgetExhaustedError(
                    f"b72h-domestic requires 2 wire requests (fresh GET+POST), remaining={budget.remaining}"
                )
            ts_get = wire_fetch(
                budget, label="B72H_domestic_form", hypothesis="B72H",
                url="https://s3.chess-results.com/TurnierSuche.aspx?lan=1",
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="b72h-domestic-form", retention_class="low-value",
            )
            ts_form = extract_form(ts_get["text"], ts_get["finalURL"])
            f_ts = dict(ts_form["fields"])
            for k in list(f_ts):
                lk = k.lower()
                if any(tok in lk for tok in ("txt_tnr", "txt_bez", "txt_ort", "txt_schiedsrichter", "txt_leiter", "txt_veranstalter", "txt_eventid")):
                    f_ts[k] = ""
            f_ts["ctl00$P1$combo_land"] = "CHN"
            f_ts["ctl00$P1$combo_art"] = "5"
            f_ts["ctl00$P1$combo_sort"] = "1"
            f_ts["ctl00$P1$combo_bedenkzeit"] = "0"
            f_ts["ctl00$P1$combo_anzahl_zeilen"] = "5"
            f_ts["ctl00$P1$txt_von_tag"] = args.date_from
            f_ts["ctl00$P1$txt_bis_tag"] = args.date_to
            f_ts["ctl00$P1$cb_suchen"] = "Search"
            ts_resp = wire_fetch(
                budget, label="B72H_domestic_post", hypothesis="B72H",
                url=ts_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ts).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ts_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-directory",
                target_id="TurnierSuche", page_kind="b72h-domestic-30d", retention_class="player-search",
            )
            # Parse full tournament table rows (no truncation hidden)
            parsed_rows: list[dict[str, Any]] = []
            for rm in re.finditer(r"<tr[^>]*class=[\"']CRg[12][\"'][^>]*>(.*?)</tr>", ts_resp["text"], re.I | re.S):
                row_html = rm.group(1)
                m_tnr = re.search(r"tnr(\d+)\.aspx", row_html, re.I)
                if not m_tnr:
                    continue
                cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.I | re.S)]
                dates = re.findall(r"\b(\d{4}[/-]\d{2}[/-]\d{2})\b", " ".join(cells))
                parsed_rows.append({
                    "tnr": m_tnr.group(1),
                    "title": cells[1] if len(cells) > 1 else "",
                    "federation": cells[2] if len(cells) > 2 else "",
                    "dateFrom": dates[0].replace("/", "-") if len(dates) >= 1 else None,
                    "dateTo": dates[1].replace("/", "-") if len(dates) >= 2 else (dates[0].replace("/", "-") if dates else None),
                    "hasPgnHint": bool(re.search(r"pgn|partie|games", row_html, re.I)),
                })
            unique_tnrs = sorted({r["tnr"] for r in parsed_rows})
            results["probes"].setdefault("B72H_domestic", []).append({
                "ts": now_iso(),
                "dateFrom": args.date_from,
                "dateTo": args.date_to,
                "formStatus": ts_get["statusCode"],
                "formHops": ts_get["hops"],
                "formSha256": ts_get["sha256"],
                "postStatus": ts_resp["statusCode"],
                "postHops": ts_resp["hops"],
                "postBytes": len(ts_resp["body"]),
                "postSha256": ts_resp["sha256"],
                "rowCount": len(parsed_rows),
                "uniqueTNRs": len(unique_tnrs),
                "possibleTruncation2000": len(parsed_rows) >= 2000,
                "rowsWithPgnHint": sum(1 for r in parsed_rows if r["hasPgnHint"]),
                "usedFields": {k: v for k, v in f_ts.items() if not k.startswith("__") and v},
            })
            save_results()

        # ---- Work Package B (72h): Single-entry live SpielerSuche CHN overseas 30d (2 wire reqs: GET+POST) ----
        if args.step == "b72h-overseas":
            if budget.remaining < 2:
                raise BudgetExhaustedError(
                    f"b72h-overseas requires 2 wire requests (fresh GET+POST), remaining={budget.remaining}"
                )
            ss_get = wire_fetch(
                budget, label="B72H_overseas_form", hypothesis="B72H",
                url="https://s3.chess-results.com/SpielerSuche.aspx?lan=1",
                evidence_store=ev_store, source_type="chess-results-player-search",
                target_id="SpielerSuche", page_kind="b72h-overseas-form", retention_class="low-value",
            )
            ss_form = extract_form(ss_get["text"], ss_get["finalURL"])
            from crawl_player_events import _extract_rows
            f_ss = dict(ss_form["fields"])
            for k in ("ctl00$P1$txt_nachname", "ctl00$P1$txt_vorname", "ctl00$P1$txt_verein", "ctl00$P1$txt_fideID", "ctl00$P1$txt_Fed_tur"):
                f_ss[k] = ""
            f_ss["ctl00$P1$txt_FED"] = "CHN"
            f_ss["ctl00$P1$cbox_ausland"] = "on"
            f_ss["ctl00$P1$txt_von_tag"] = args.date_from
            f_ss["ctl00$P1$txt_bis_tag"] = args.date_to
            f_ss["ctl00$P1$combo_Sort"] = "2"
            f_ss["ctl00$P1$combo_anzahl_zeilen"] = "5"
            f_ss["ctl00$P1$cb_suchen"] = "Search"
            ss_resp = wire_fetch(
                budget, label="B72H_overseas_post", hypothesis="B72H",
                url=ss_form["action_url"], method="POST",
                data=urllib.parse.urlencode(f_ss).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": ss_form["base_url"]},
                evidence_store=ev_store, source_type="chess-results-player-search",
                target_id="SpielerSuche", page_kind="b72h-overseas-30d", retention_class="player-search",
            )
            rows = _extract_rows(ss_resp["text"], ss_resp["finalURL"])
            tnrs = sorted({str(r["tnrid"]) for r in rows if r.get("tnrid")})
            no_fide = sum(1 for r in rows if not r.get("fide_id_seen"))
            feds: dict[str, int] = {}
            for r in rows:
                f = str(r.get("federation") or "")
                feds[f] = feds.get(f, 0) + 1
            dates = sorted({str(r["end_date"]) for r in rows if r.get("end_date")})
            results["probes"].setdefault("B72H_overseas", []).append({
                "ts": now_iso(),
                "dateFrom": args.date_from,
                "dateTo": args.date_to,
                "formStatus": ss_get["statusCode"],
                "formHops": ss_get["hops"],
                "formSha256": ss_get["sha256"],
                "postStatus": ss_resp["statusCode"],
                "postHops": ss_resp["hops"],
                "postBytes": len(ss_resp["body"]),
                "postSha256": ss_resp["sha256"],
                "rowCount": len(rows),
                "uniqueTNRs": len(tnrs),
                "possibleTruncation2000": len(rows) >= 2000,
                "rowsWithoutFideID": no_fide,
                "topFederations": sorted(feds.items(), key=lambda x: -x[1])[:10],
                "minDate": dates[0] if dates else None,
                "maxDate": dates[-1] if dates else None,
                "usedFields": {k: v for k, v in f_ss.items() if not k.startswith("__") and v},
            })
            save_results()

        # ---- Round 2 H07: cross-round check on ongoing event (1 req) ----
        if args.step == "r2-h07":
            tid = args.live_tid
            prev = ev_store.get_latest("chess-results-event", tid, "live-t2-art1") or ev_store.get_latest("chess-results-event", tid, "live-t1-art1")
            r_cur = wire_fetch(
                budget, label=f"R2_H07_{tid}_art1", hypothesis="H07",
                url=f"https://s3.chess-results.com/tnr{tid}.aspx?lan=1&art=1&zeilen=99999",
                evidence_store=ev_store, source_type="chess-results-event",
                target_id=tid, page_kind="r2-h07-art1", retention_class="live-intermediate",
            )
            def _norm_html(txt: str) -> str:
                txt = re.sub(r'name="__VIEWSTATE"\s+[^>]*value="[^"]*"', 'name="__VIEWSTATE" value=""', txt, flags=re.I)
                txt = re.sub(r'name="__EVENTVALIDATION"\s+[^>]*value="[^"]*"', 'name="__EVENTVALIDATION" value=""', txt, flags=re.I)
                txt = re.sub(r'Last update\s+[0-9.:/ -]+', 'Last update ', txt, flags=re.I)
                txt = re.sub(r'Servertime\s+[0-9.:/ -]+', 'Servertime ', txt, flags=re.I)
                return txt
            prev_text = decode_response(prev["body"]) if prev else ""
            cur_rounds = sorted({int(x) for x in re.findall(r"[?&]rd=(\d+)", r_cur["text"])})
            prev_rounds = sorted({int(x) for x in re.findall(r"[?&]rd=(\d+)", prev_text)}) if prev_text else []
            results["probes"].setdefault("R2_H07", []).append({
                "tid": tid,
                "ts": now_iso(),
                "status": r_cur["statusCode"],
                "rawSha256": r_cur["sha256"],
                "prevRawSha256": prev["sha256"] if prev else None,
                "rawChanged": (r_cur["sha256"] != prev["sha256"]) if prev else None,
                "normSha256": hashlib.sha256(_norm_html(r_cur["text"]).encode("utf-8")).hexdigest(),
                "prevNormSha256": hashlib.sha256(_norm_html(prev_text).encode("utf-8")).hexdigest() if prev_text else None,
                "normChanged": (_norm_html(r_cur["text"]) != _norm_html(prev_text)) if prev_text else None,
                "lastUpdate": extract_last_update(r_cur["text"]),
                "prevLastUpdate": extract_last_update(prev_text) if prev_text else None,
                "rounds": cur_rounds,
                "prevRounds": prev_rounds,
            })
            save_results()

    except BudgetExhaustedError as exc:
        results["budgetStopped"] = str(exc)
        save_results()
        print(f"BUDGET_STOP: {exc}", file=sys.stderr)
        return 2
    except SourceHTTPError as exc:
        results["sourceError"] = str(exc)
        save_results()
        print(f"SOURCE_STOP: {exc}", file=sys.stderr)
        return 3

    save_results()
    print(json.dumps({"ok": True, "budgetUsed": budget.used, "budgetMax": budget.max_requests, "report": str(report_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
