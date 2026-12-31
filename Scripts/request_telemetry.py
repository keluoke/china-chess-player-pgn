#!/usr/bin/env python3
"""Private request telemetry and stage-separated ledger for ChessDB.

Stores aggregate-safe HTTP request counts (including retries, redirects, and
cache hits) and separated lifecycle stage transitions in a SQLite database
outside the repository. Never records credentials, cookies, headers, raw HTML,
or player search identities.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import pathlib
import sqlite3
import threading
import urllib.parse
from typing import Any, Iterator

from source_policy import local_state_root


VALID_STAGES = frozenset({
    "capture",
    "pgn",
    "bundle",
    "delivery",
    "ingest",
    "rebuild",
    "deploy",
    "online_verified",
    "finalization",
})

_THREAD_STATE = threading.local()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def telemetry_db_path(root: pathlib.Path | None = None) -> pathlib.Path:
    base = (root if root is not None else local_state_root()) / "telemetry"
    return base / "telemetry.sqlite"


def _connect(db_path: pathlib.Path | None = None) -> sqlite3.Connection:
    path = db_path if db_path is not None else telemetry_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS http_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            provider TEXT NOT NULL,
            purpose TEXT NOT NULL,
            target_id TEXT,
            method TEXT NOT NULL,
            url_kind TEXT NOT NULL,
            status_code INTEGER,
            redirect_hops INTEGER NOT NULL DEFAULT 0,
            retry_index INTEGER NOT NULL DEFAULT 0,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            bytes INTEGER NOT NULL DEFAULT 0,
            elapsed_ms INTEGER NOT NULL DEFAULT 0,
            outcome TEXT NOT NULL,
            error_code TEXT,
            run_id TEXT,
            logical_id TEXT,
            hop_index INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(http_requests)").fetchall()}
    if "logical_id" not in existing_cols:
        conn.execute("ALTER TABLE http_requests ADD COLUMN logical_id TEXT")
    if "hop_index" not in existing_cols:
        conn.execute("ALTER TABLE http_requests ADD COLUMN hop_index INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_http_requests_ts ON http_requests(ts)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_http_requests_purpose ON http_requests(purpose, provider)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_http_requests_logical ON http_requests(logical_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            run_id TEXT,
            target_id TEXT,
            stage TEXT NOT NULL,
            status TEXT NOT NULL,
            error_code TEXT,
            input_commit TEXT,
            snapshot_id TEXT,
            next_action TEXT,
            detail_json TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stage_events_run ON stage_events(run_id, stage)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stage_events_target ON stage_events(target_id, stage)"
    )
    conn.commit()
    if path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return conn


def current_scope() -> dict[str, str]:
    stack: list[dict[str, str]] = getattr(_THREAD_STATE, "stack", [])
    merged = {
        "purpose": os.environ.get("CHINA_CHESS_TELEMETRY_PURPOSE", "").strip() or "unspecified",
        "target_id": os.environ.get("CHINA_CHESS_TELEMETRY_TARGET", "").strip(),
        "run_id": os.environ.get("CHINA_CHESS_TELEMETRY_RUN_ID", "").strip(),
    }
    for layer in stack:
        for key, value in layer.items():
            if value:
                merged[key] = value
    return merged


@contextlib.contextmanager
def telemetry_scope(
    *,
    purpose: str = "",
    target_id: str = "",
    run_id: str = "",
) -> Iterator[None]:
    stack = getattr(_THREAD_STATE, "stack", None)
    if stack is None:
        stack = []
        _THREAD_STATE.stack = stack
    stack.append({
        "purpose": purpose,
        "target_id": target_id,
        "run_id": run_id,
    })
    try:
        yield
    finally:
        stack.pop()


def classify_url_kind(url: str) -> str:
    """Return a PII-free structural label for a URL (no query values)."""
    parsed = urllib.parse.urlparse(url or "")
    path = (parsed.path or "/").lower().strip("/")
    basename = path.rsplit("/", 1)[-1] if path else "root"
    query = urllib.parse.parse_qs(parsed.query)
    if basename.startswith("tnr") and basename.endswith(".aspx"):
        parts = ["tnr"]
        if query.get("turdet"):
            parts.append("turdet")
        if query.get("art"):
            art_val = query["art"][0]
            if art_val.isdigit():
                parts.append(f"art{art_val}")
        if query.get("rd"):
            parts.append("rd")
        return ":".join(parts)
    if basename == "spielersuche.aspx":
        return "player-search"
    if basename == "turniersuche.aspx":
        return "tournament-search"
    if basename == "fed.aspx":
        return "fed-directory"
    if basename == "partiesuche.aspx":
        return "game-search"
    if basename == "tournament_information.phtml":
        return "fide-event-info"
    if basename.endswith(".pgn") or basename.endswith(".pgn.zst"):
        return "pgn-download"
    if basename.endswith(".zip"):
        return "archive-download"
    return basename[:64] or "root"


def record_http_request(
    *,
    provider: str,
    url: str = "",
    url_kind: str = "",
    method: str = "GET",
    purpose: str = "",
    target_id: str = "",
    status_code: int | None = None,
    redirect_hops: int = 0,
    retry_index: int = 0,
    cache_hit: bool = False,
    byte_count: int = 0,
    elapsed_ms: int = 0,
    outcome: str = "ok",
    error_code: str = "",
    run_id: str = "",
    logical_id: str = "",
    hop_index: int = 0,
    db_path: pathlib.Path | None = None,
) -> None:
    """Append one request telemetry row; never raise into collection flow."""
    if os.environ.get("CHINA_CHESS_TELEMETRY_DISABLED") == "1" and db_path is None:
        return
    scope = current_scope()
    effective_purpose = (purpose or scope["purpose"] or "unspecified")[:80]
    effective_target = (target_id or scope["target_id"])[:64] or None
    effective_run = (run_id or scope["run_id"])[:80] or None
    effective_kind = (url_kind or classify_url_kind(url))[:80]
    effective_logical = (logical_id or "")[:64] or None
    try:
        with contextlib.closing(_connect(db_path)) as conn:
            conn.execute(
                """
                INSERT INTO http_requests (
                    ts, provider, purpose, target_id, method, url_kind,
                    status_code, redirect_hops, retry_index, cache_hit,
                    bytes, elapsed_ms, outcome, error_code, run_id,
                    logical_id, hop_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso(),
                    (provider or "other")[:32],
                    effective_purpose,
                    effective_target,
                    (method or "GET")[:12].upper(),
                    effective_kind,
                    int(status_code) if status_code is not None else None,
                    max(0, int(redirect_hops)),
                    max(0, int(retry_index)),
                    1 if cache_hit else 0,
                    max(0, int(byte_count)),
                    max(0, int(elapsed_ms)),
                    (outcome or "ok")[:32],
                    (error_code or "")[:64] or None,
                    effective_run,
                    effective_logical,
                    max(0, int(hop_index)),
                ),
            )
            conn.commit()
    except (OSError, sqlite3.Error):
        return


def record_stage_event(
    *,
    stage: str,
    status: str,
    run_id: str = "",
    target_id: str = "",
    error_code: str = "",
    input_commit: str = "",
    snapshot_id: str = "",
    next_action: str = "",
    detail: dict[str, Any] | None = None,
    dedup: bool = True,
    db_path: pathlib.Path | None = None,
) -> None:
    """Append one lifecycle stage event; never raise into collection flow.

    R17: When ``dedup=True``, skip inserting an identical consecutive state for
    the same ``(run_id, target_id, stage)`` so wrapper/poll callers do not
    double-report ``capture`` or ``finalization`` while distinct attempts and
    status transitions are always preserved.
    """
    if os.environ.get("CHINA_CHESS_TELEMETRY_DISABLED") == "1" and db_path is None:
        return
    scope = current_scope()
    normalized_stage = stage.strip().lower()
    if normalized_stage not in VALID_STAGES:
        normalized_stage = normalized_stage[:32] or "unknown"
    eff_run = (run_id or scope["run_id"])[:80] or None
    eff_target = (target_id or scope["target_id"])[:64] or None
    eff_status = (status or "unknown")[:32]
    eff_err = (error_code or "")[:64] or None
    eff_commit = (input_commit or "")[:64] or None
    eff_snap = (snapshot_id or "")[:64] or None
    eff_next = (next_action or "")[:64] or None
    detail_json = json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail else None
    try:
        with contextlib.closing(_connect(db_path)) as conn:
            if dedup and eff_run:
                latest = conn.execute(
                    """
                    SELECT status, error_code, input_commit, snapshot_id
                    FROM stage_events
                    WHERE run_id = ? AND COALESCE(target_id, '') = COALESCE(?, '') AND stage = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (eff_run, eff_target, normalized_stage),
                ).fetchone()
                if latest == (eff_status, eff_err, eff_commit, eff_snap):
                    return
            conn.execute(
                """
                INSERT INTO stage_events (
                    ts, run_id, target_id, stage, status, error_code,
                    input_commit, snapshot_id, next_action, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso(),
                    eff_run,
                    eff_target,
                    normalized_stage,
                    eff_status,
                    eff_err,
                    eff_commit,
                    eff_snap,
                    eff_next,
                    detail_json,
                ),
            )
            conn.commit()
    except (OSError, sqlite3.Error):
        return


def has_stage_event(
    *,
    run_id: str,
    stage: str,
    target_id: str = "",
    db_path: pathlib.Path | None = None,
) -> bool:
    path = db_path if db_path is not None else telemetry_db_path()
    if not path.exists() or not run_id:
        return False
    try:
        with contextlib.closing(_connect(path)) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM stage_events
                WHERE run_id = ? AND stage = ?
                  AND (? = '' OR COALESCE(target_id, '') = ?)
                LIMIT 1
                """,
                (run_id, stage.strip().lower(), target_id, target_id),
            ).fetchone()
            return row is not None
    except (OSError, sqlite3.Error):
        return False


def summarize(db_path: pathlib.Path | None = None, *, since: str = "") -> dict[str, Any]:
    path = db_path if db_path is not None else telemetry_db_path()
    if not path.exists():
        return {
            "dbPath": str(path),
            "exists": False,
            "httpRequests": [],
            "stageEvents": [],
            "totals": {"wireAttempts": 0, "redirectHops": 0, "cacheHits": 0, "bytes": 0},
        }
    where = "WHERE ts >= ?" if since else ""
    params = (since,) if since else ()
    with contextlib.closing(_connect(path)) as conn:
        http_rows = conn.execute(
            f"""
            SELECT provider, purpose, url_kind, cache_hit, outcome,
                   COUNT(*), SUM(redirect_hops), SUM(bytes), SUM(elapsed_ms)
            FROM http_requests
            {where}
            GROUP BY provider, purpose, url_kind, cache_hit, outcome
            ORDER BY provider, purpose, url_kind, cache_hit, outcome
            """,
            params,
        ).fetchall()
        totals_row = conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN cache_hit = 0 THEN 1 ELSE 0 END),
                COUNT(DISTINCT CASE WHEN cache_hit = 0 THEN COALESCE(logical_id, 'row-' || id) END),
                SUM(CASE WHEN cache_hit = 0 AND outcome = 'redirect' THEN 1 ELSE 0 END),
                SUM(CASE WHEN cache_hit = 0 AND logical_id IS NULL AND outcome != 'redirect' THEN redirect_hops ELSE 0 END),
                SUM(CASE WHEN cache_hit = 0 AND retry_index > 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END),
                SUM(bytes)
            FROM http_requests
            {where}
            """,
            params,
        ).fetchone()
        stage_rows = conn.execute(
            f"""
            SELECT stage, status, COUNT(*)
            FROM stage_events
            {where}
            GROUP BY stage, status
            ORDER BY stage, status
            """,
            params,
        ).fetchall()
    wire_rows = int(totals_row[0] or 0)
    logical_reqs = int(totals_row[1] or 0)
    redirect_rows = int(totals_row[2] or 0)
    legacy_unexpanded_hops = int(totals_row[3] or 0)
    retry_rows = int(totals_row[4] or 0)
    cache_hits = int(totals_row[5] or 0)
    total_bytes = int(totals_row[6] or 0)
    return {
        "dbPath": str(path),
        "exists": True,
        "since": since or None,
        "totals": {
            "wireRequests": wire_rows,
            "wireAttempts": wire_rows,
            "logicalRequests": logical_reqs,
            "redirectHops": redirect_rows + legacy_unexpanded_hops,
            "redirectHopRows": redirect_rows,
            "legacyUnexpandedRedirectHops": legacy_unexpanded_hops,
            "retryRows": retry_rows,
            "cacheHits": cache_hits,
            "bytes": total_bytes,
        },
        "httpRequests": [
            {
                "provider": r[0],
                "purpose": r[1],
                "urlKind": r[2],
                "cacheHit": bool(r[3]),
                "outcome": r[4],
                "count": int(r[5] or 0),
                "redirectHops": int(r[6] or 0),
                "bytes": int(r[7] or 0),
                "elapsedMs": int(r[8] or 0),
            }
            for r in http_rows
        ],
        "stageEvents": [
            {"stage": r[0], "status": r[1], "count": int(r[2] or 0)}
            for r in stage_rows
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect private ChessDB request telemetry.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    summary_p = sub.add_parser("summary")
    summary_p.add_argument("--db", type=pathlib.Path, default=None)
    summary_p.add_argument("--since", default="")
    args = parser.parse_args()
    if args.cmd == "summary":
        print(json.dumps(summarize(args.db, since=args.since), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
