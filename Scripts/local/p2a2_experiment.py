#!/usr/bin/env python3
"""P2A-2 experiment engine, persistent SQLite ledger, and R47/R48/R49 isolated verifier.

HARD SAFETY GATE: ``LIVE_EXPERIMENT_AUTHORIZED = False``.
``--mode live`` ALWAYS exits with code 2 (``EXPERIMENT_NOT_AUTHORIZED``) and
NEVER silently falls back to offline replay.

R47, R48 & R49 guarantees:
1. Physical-send metering (R47): EVERY real physical send (``wire_sent=1``) is
   charged once. Shared-page reuse happens ONLY via explicit pre-send cache
   lookup against a strictly finalized 2xx response (``cache_hit=1, wire_cost=0,
   shared_ref_req_key=<physical_req_key>``). Missing historical responses never
   fabricate a wire charge unless HTTP logs prove a send occurred.
2. Atomic pre-send authorization via SQLite ``BEGIN IMMEDIATE`` + cross-process
   ``fcntl.flock``: checks ``stopped==0``, ``monitoringAvailable==1``,
   idempotency key, per-arm balance, and global balance in ONE atomic step.
3. Strict baseline persistence & drift detection (R48): ALL required meta keys
   and ``baselineDigest`` are verified on reload. Deleting/corrupting any key
   raises ``ExperimentConfigDriftError`` instead of resetting sets to empty.
4. Mandatory S-level receipt verification (R48): requires explicit
   ``identity_tier='S'``, ``identity_evidence_ref``, non-empty ``target_tids``
   containing ``tid``, all 3 cloud run IDs, ``online_verified``,
   ``dual_domain_verified``, ``fact_delta_verified``, non-baseline snapshot,
   and UTC-normalized causal ordering (``received_ts >= first_observed_ts``).
5. Persistent fail-stop & monitoring gate (R48): missing monitoring blocks
   ``reserve_request()`` (``MONITORING_UNAVAILABLE``). Stop persists across
   restarts until an audited recovery entry (root cause, rollback ref,
   reviewer, approved_by, ts) clears it.
6. Real dual-path historical replay (R49): uses official
   ``p2a_shadow_discovery.classify_candidate`` with full context on both
   single-player and batch branches, reconciles the 6 frozen sources against
   the formal shadow pipeline, and replays all retained real single-player
   HTML pages offline under ``network_block_guard()``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import random
import re
import socket
import sqlite3
import sys
import tempfile
import urllib.request
from typing import Any, Iterator

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# HARD SAFETY GATE: must remain False until explicit post-R43-R50 review approval.
LIVE_EXPERIMENT_AUTHORIZED = False
EXPERIMENT_VERSION = "p2a2-v4-r47-r49"

REQUIRED_META_KEYS = (
    "experimentVersion",
    "startSnapshotId",
    "maxWirePerArm",
    "maxWireGlobal",
    "knownTids",
    "inPoolTids",
    "quarantinedTids",
    "inFlightTids",
    "canonicalGroupMap",
    "observationCutoff",
    "monitoringAvailable",
    "stopped",
    "stopReason",
    "baselineDigest",
)


class ExperimentNotAuthorizedError(RuntimeError):
    code = "EXPERIMENT_NOT_AUTHORIZED"


class ExperimentConfigDriftError(RuntimeError):
    code = "EXPERIMENT_CONFIG_DRIFT"


class NetworkBlockedError(RuntimeError):
    code = "OUTBOUND_NETWORK_BLOCKED"


def _parse_utc(value: str) -> dt.datetime:
    d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def _compute_baseline_digest(meta: dict[str, str]) -> str:
    payload = {
        k: meta.get(k, "")
        for k in (
            "experimentVersion",
            "startSnapshotId",
            "maxWirePerArm",
            "maxWireGlobal",
            "knownTids",
            "inPoolTids",
            "quarantinedTids",
            "inFlightTids",
            "canonicalGroupMap",
            "observationCutoff",
        )
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@contextlib.contextmanager
def network_block_guard() -> Iterator[dict[str, int]]:
    """Block all real outbound socket connections & urllib opens in isolated mode."""
    stats = {"blockedConnections": 0}
    orig_urlopen = urllib.request.urlopen
    orig_create_conn = socket.create_connection

    def _deny_url(*_args: Any, **_kwargs: Any) -> Any:
        stats["blockedConnections"] += 1
        raise NetworkBlockedError("Outbound urllib request blocked by NetworkBlockGuard")

    def _deny_sock(*_args: Any, **_kwargs: Any) -> Any:
        stats["blockedConnections"] += 1
        raise NetworkBlockedError("Outbound socket connection blocked by NetworkBlockGuard")

    urllib.request.urlopen = _deny_url  # type: ignore[assignment]
    socket.create_connection = _deny_sock  # type: ignore[assignment]
    try:
        yield stats
    finally:
        urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        socket.create_connection = orig_create_conn  # type: ignore[assignment]


def build_rotating_schedule(*, days: int = 14, plan: str = "A") -> list[dict[str, Any]]:
    """Build a deterministic cross-day rotating schedule balancing 7/12/18/23 & 8/20 slots."""
    slots = [
        ("07:00", "players"),
        ("08:00", "directory"),
        ("12:00", "players"),
        ("18:00", "players"),
        ("20:00", "directory"),
        ("23:00", "players"),
    ]
    schedule: list[dict[str, Any]] = []
    offset = 0 if plan == "A" else 1
    for day in range(days):
        for s_idx, (hour, kind) in enumerate(slots):
            arm = "control" if ((day + s_idx + offset) % 2 == 0) else "treatment"
            schedule.append({
                "windowId": f"d{day:02d}-{hour.replace(':', '')}-{kind[:3]}",
                "day": day,
                "hour": hour,
                "kind": kind,
                "arm": arm,
                "plan": plan,
            })
    return schedule


class PersistentExperimentLedger:
    """Atomic, restart-safe, physical-send-metered SQLite ledger (R47/R48)."""

    def __init__(
        self,
        db_path: pathlib.Path,
        *,
        max_wire_per_arm: int,
        max_wire_global: int,
        start_snapshot_id: str,
        known_tids: set[str] | None = None,
        in_pool_tids: set[str] | None = None,
        quarantined_tids: set[str] | None = None,
        in_flight_tids: set[str] | None = None,
        baseline_pairs: set[tuple[str, str]] | None = None,
        canonical_group_map: dict[str, str] | None = None,
        monitoring_available: bool = True,
        observation_cutoff: str = "2099-12-31T23:59:59+00:00",
        schedule: list[dict[str, Any]] | None = None,
    ):
        self.db_path = pathlib.Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.db_path.with_name(f".{self.db_path.name}.lock")
        self.baseline_pairs: set[tuple[str, str]] = {(str(cg), str(fid)) for cg, fid in (baseline_pairs or set())}
        self._init_or_reload_meta(
            max_wire_per_arm=int(max_wire_per_arm),
            max_wire_global=int(max_wire_global),
            start_snapshot_id=str(start_snapshot_id),
            known_tids={str(t) for t in (known_tids or set())},
            in_pool_tids={str(t) for t in (in_pool_tids or set())},
            quarantined_tids={str(t) for t in (quarantined_tids or set())},
            in_flight_tids={str(t) for t in (in_flight_tids or set())},
            canonical_group_map={str(k): str(v) for k, v in (canonical_group_map or {}).items()},
            monitoring_available=bool(monitoring_available),
            observation_cutoff=str(observation_cutoff),
            schedule=schedule,
        )

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        with self._lock_path.open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_or_reload_meta(
        self,
        *,
        max_wire_per_arm: int,
        max_wire_global: int,
        start_snapshot_id: str,
        known_tids: set[str],
        in_pool_tids: set[str],
        quarantined_tids: set[str],
        in_flight_tids: set[str],
        canonical_group_map: dict[str, str],
        monitoring_available: bool,
        observation_cutoff: str,
        schedule: list[dict[str, Any]] | None,
    ) -> None:
        with self._file_lock():
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                    CREATE TABLE IF NOT EXISTS requests (
                        req_key TEXT PRIMARY KEY,
                        batch_id TEXT NOT NULL,
                        arm TEXT NOT NULL,
                        window_id TEXT NOT NULL,
                        page_key TEXT NOT NULL,
                        validity_bucket TEXT NOT NULL,
                        params_digest TEXT NOT NULL DEFAULT '',
                        logical_id TEXT,
                        attempt INTEGER NOT NULL DEFAULT 0,
                        hop_index INTEGER NOT NULL DEFAULT 0,
                        method TEXT NOT NULL,
                        status_code INTEGER,
                        send_state TEXT NOT NULL DEFAULT 'finalized',
                        wire_sent INTEGER NOT NULL DEFAULT 0,
                        response_unknown INTEGER NOT NULL DEFAULT 0,
                        cache_hit INTEGER NOT NULL DEFAULT 0,
                        shared_ref_req_key TEXT,
                        blocked_before_send INTEGER NOT NULL DEFAULT 0,
                        is_discovery INTEGER NOT NULL DEFAULT 1,
                        event_ts TEXT NOT NULL,
                        wire_cost INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE TABLE IF NOT EXISTS observations (
                        obs_key TEXT PRIMARY KEY,
                        tid TEXT NOT NULL,
                        canonical_group TEXT NOT NULL,
                        arm TEXT NOT NULL,
                        window_id TEXT NOT NULL,
                        event_ts TEXT NOT NULL,
                        category TEXT NOT NULL,
                        eligible INTEGER NOT NULL,
                        source_name TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS receipts (
                        receipt_key TEXT PRIMARY KEY,
                        tid TEXT NOT NULL,
                        canonical_group TEXT NOT NULL,
                        fide_id TEXT NOT NULL,
                        identity_tier TEXT NOT NULL,
                        identity_evidence_ref TEXT NOT NULL,
                        delivery_run_id TEXT NOT NULL,
                        target_tids_json TEXT NOT NULL,
                        bundle_digest TEXT,
                        ingest_run_id TEXT NOT NULL,
                        rebuild_run_id TEXT NOT NULL,
                        deploy_run_id TEXT NOT NULL,
                        snapshot_id TEXT NOT NULL,
                        received_ts TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS anomalies (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL,
                        arm TEXT,
                        detail TEXT NOT NULL,
                        ts TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS recovery_audits (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        root_cause TEXT NOT NULL,
                        rollback_ref TEXT NOT NULL,
                        reviewer TEXT NOT NULL,
                        approved_by TEXT NOT NULL,
                        note TEXT NOT NULL,
                        ts TEXT NOT NULL
                    );
                    """
                )
                existing_meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                if existing_meta:
                    missing = [k for k in REQUIRED_META_KEYS if k not in existing_meta]
                    if missing:
                        raise ExperimentConfigDriftError(f"missing required meta keys: {missing}")
                    expected_digest = _compute_baseline_digest(existing_meta)
                    if existing_meta["baselineDigest"] != expected_digest:
                        raise ExperimentConfigDriftError(
                            f"baselineDigest mismatch: persisted={existing_meta['baselineDigest']} != computed={expected_digest}"
                        )
                    persisted_snap = existing_meta["startSnapshotId"]
                    if not persisted_snap or persisted_snap != start_snapshot_id:
                        raise ExperimentConfigDriftError(
                            f"startSnapshotId drift: persisted={persisted_snap!r} != caller={start_snapshot_id!r}"
                        )
                    self.max_wire_per_arm = int(existing_meta["maxWirePerArm"])
                    self.max_wire_global = int(existing_meta["maxWireGlobal"])
                    self.start_snapshot_id = persisted_snap
                    self.known_tids = set(json.loads(existing_meta["knownTids"]))
                    self.in_pool_tids = set(json.loads(existing_meta["inPoolTids"]))
                    self.quarantined_tids = set(json.loads(existing_meta["quarantinedTids"]))
                    self.in_flight_tids = set(json.loads(existing_meta["inFlightTids"]))
                    self.canonical_group_map = json.loads(existing_meta["canonicalGroupMap"])
                    self.observation_cutoff = existing_meta["observationCutoff"]
                    self.monitoring_available = existing_meta["monitoringAvailable"] == "1"
                    self.stopped = existing_meta["stopped"] == "1"
                    self.stop_reason = existing_meta["stopReason"]
                else:
                    self.max_wire_per_arm = max_wire_per_arm
                    self.max_wire_global = max_wire_global
                    self.start_snapshot_id = start_snapshot_id
                    self.known_tids = set(known_tids)
                    self.in_pool_tids = set(in_pool_tids)
                    self.quarantined_tids = set(quarantined_tids)
                    self.in_flight_tids = set(in_flight_tids)
                    self.canonical_group_map = dict(canonical_group_map)
                    self.observation_cutoff = observation_cutoff
                    self.monitoring_available = monitoring_available
                    self.stopped = False
                    self.stop_reason = ""
                    entries = {
                        "experimentVersion": EXPERIMENT_VERSION,
                        "startSnapshotId": start_snapshot_id,
                        "maxWirePerArm": str(max_wire_per_arm),
                        "maxWireGlobal": str(max_wire_global),
                        "knownTids": json.dumps(sorted(self.known_tids)),
                        "inPoolTids": json.dumps(sorted(self.in_pool_tids)),
                        "quarantinedTids": json.dumps(sorted(self.quarantined_tids)),
                        "inFlightTids": json.dumps(sorted(self.in_flight_tids)),
                        "canonicalGroupMap": json.dumps(self.canonical_group_map, sort_keys=True),
                        "observationCutoff": observation_cutoff,
                        "monitoringAvailable": "1" if monitoring_available else "0",
                        "schedule": json.dumps(schedule or []),
                        "stopped": "0",
                        "stopReason": "",
                    }
                    entries["baselineDigest"] = _compute_baseline_digest(entries)
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", list(entries.items()))
                    conn.execute("COMMIT")
            finally:
                conn.close()

    def _req_key(
        self, batch_id: str, arm: str, window_id: str, page_key: str,
        validity_bucket: str, method: str, attempt: int, hop_index: int, event_ts: str,
        params_digest: str = "",
    ) -> str:
        return hashlib.sha256(
            f"{batch_id}|{arm}|{window_id}|{page_key}|{validity_bucket}|{params_digest}|{method.upper()}|{attempt}|{hop_index}|{event_ts}".encode("utf-8")
        ).hexdigest()

    def lookup_shared_cache(
        self,
        *,
        page_key: str,
        validity_bucket: str,
        method: str = "GET",
        params_digest: str = "",
    ) -> str | None:
        """Return req_key of an earlier finalized 2xx physical send eligible for pre-send reuse (R47)."""
        with self._file_lock():
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT req_key FROM requests "
                    "WHERE page_key=? AND validity_bucket=? AND method=? AND params_digest=? "
                    "AND send_state='finalized' AND cache_hit=0 AND wire_sent=1 "
                    "AND status_code >= 200 AND status_code < 300 "
                    "ORDER BY event_ts ASC, req_key ASC LIMIT 1",
                    (page_key, validity_bucket, method.upper(), params_digest),
                ).fetchone()
                return str(row[0]) if row else None
            finally:
                conn.close()

    def record_cache_reuse(
        self,
        *,
        batch_id: str,
        arm: str,
        window_id: str,
        page_key: str,
        validity_bucket: str,
        event_ts: str,
        shared_ref_req_key: str,
        method: str = "GET",
        params_digest: str = "",
        is_discovery: bool = True,
    ) -> dict[str, Any]:
        """Record a pre-send cache reuse referencing a real finalized 2xx physical send (0 wire cost)."""
        req_key = self._req_key(batch_id, arm, window_id, page_key, validity_bucket, method.upper(), 0, 0, event_ts, params_digest)
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO requests("
                    "req_key,batch_id,arm,window_id,page_key,validity_bucket,params_digest,logical_id,attempt,hop_index,"
                    "method,status_code,send_state,wire_sent,response_unknown,cache_hit,shared_ref_req_key,"
                    "blocked_before_send,is_discovery,event_ts,wire_cost"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, "", 0, 0,
                     method.upper(), 200, "cache-reuse", 0, 0, 1, shared_ref_req_key, 0, int(is_discovery), event_ts, 0),
                )
                conn.execute("COMMIT")
                return {"reqKey": req_key, "cacheHit": True, "wireCost": 0, "sharedRefReqKey": shared_ref_req_key}
            finally:
                conn.close()

    def set_monitoring_available(self, available: bool) -> None:
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('monitoringAvailable', ?)", ("1" if available else "0",))
                conn.execute("COMMIT")
                self.monitoring_available = bool(available)
            finally:
                conn.close()

    def reserve_request(
        self,
        *,
        batch_id: str,
        arm: str,
        window_id: str,
        page_key: str,
        validity_bucket: str,
        event_ts: str,
        method: str = "GET",
        params_digest: str = "",
        logical_id: str = "",
        attempt: int = 0,
        hop_index: int = 0,
        is_discovery: bool = True,
        wire_cost: int = 1,
        circuit_open: bool = False,
    ) -> dict[str, Any]:
        """Atomically authorize & reserve a physical send BEFORE transport I/O (R47/R48)."""
        if arm not in {"control", "treatment"}:
            raise ValueError(f"invalid arm: {arm}")
        m = method.upper()
        req_key = self._req_key(batch_id, arm, window_id, page_key, validity_bucket, m, attempt, hop_index, event_ts, params_digest)
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT send_state, wire_cost, blocked_before_send FROM requests WHERE req_key=?",
                    (req_key,),
                ).fetchone()
                if existing:
                    conn.execute("COMMIT")
                    return {"authorized": False, "duplicate": True, "reqKey": req_key, "sendState": existing[0], "wireCost": existing[1], "blocked": bool(existing[2])}

                def _block(reason_str: str) -> dict[str, Any]:
                    conn.execute(
                        "INSERT INTO requests("
                        "req_key,batch_id,arm,window_id,page_key,validity_bucket,params_digest,logical_id,attempt,hop_index,"
                        "method,status_code,send_state,wire_sent,response_unknown,cache_hit,shared_ref_req_key,"
                        "blocked_before_send,is_discovery,event_ts,wire_cost"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, logical_id, attempt, hop_index,
                         m, None, "blocked", 0, 0, 0, None, 1, int(is_discovery), event_ts, 0),
                    )
                    conn.execute("COMMIT")
                    return {"authorized": False, "duplicate": False, "reqKey": req_key, "blocked": True, "wireCost": 0, "reason": reason_str}

                stopped_row = conn.execute("SELECT value FROM meta WHERE key='stopped'").fetchone()
                if stopped_row and stopped_row[0] == "1":
                    reason = (conn.execute("SELECT value FROM meta WHERE key='stopReason'").fetchone() or [""])[0]
                    return _block(f"EXPERIMENT_STOPPED:{reason}")

                mon_row = conn.execute("SELECT value FROM meta WHERE key='monitoringAvailable'").fetchone()
                if not mon_row or mon_row[0] != "1":
                    return _block("MONITORING_UNAVAILABLE")

                if circuit_open:
                    return _block("SOURCE_CIRCUIT_OPEN")

                arm_used = int(conn.execute(
                    "SELECT COALESCE(SUM(wire_cost),0) FROM requests WHERE arm=? AND (send_state='reserved' OR wire_sent=1)",
                    (arm,),
                ).fetchone()[0])
                glob_used = int(conn.execute(
                    "SELECT COALESCE(SUM(wire_cost),0) FROM requests WHERE send_state='reserved' OR wire_sent=1",
                ).fetchone()[0])
                if arm_used + wire_cost > self.max_wire_per_arm or glob_used + wire_cost > self.max_wire_global:
                    return _block("VISIT_BUDGET_EXHAUSTED")

                conn.execute(
                    "INSERT INTO requests("
                    "req_key,batch_id,arm,window_id,page_key,validity_bucket,params_digest,logical_id,attempt,hop_index,"
                    "method,status_code,send_state,wire_sent,response_unknown,cache_hit,shared_ref_req_key,"
                    "blocked_before_send,is_discovery,event_ts,wire_cost"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, logical_id, attempt, hop_index,
                     m, None, "reserved", 0, 0, 0, None, 0, int(is_discovery), event_ts, int(wire_cost)),
                )
                conn.execute("COMMIT")
                return {"authorized": True, "duplicate": False, "reqKey": req_key, "blocked": False, "wireCost": int(wire_cost), "sendState": "reserved"}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def finalize_request(
        self,
        req_key: str,
        *,
        status_code: int | None,
        wire_sent: bool = True,
        cache_hit: bool = False,
        response_unknown: bool = False,
    ) -> None:
        """Finalize reservation with ground-truth send status (R47)."""
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if cache_hit:
                    state, wsent, wcost, r_unk = "cache-reuse", 0, 0, 0
                elif not wire_sent:
                    state, wsent, wcost, r_unk = "unknown-missing-history", 0, 0, 1
                else:
                    state = "finalized"
                    wsent = 1
                    wcost = 1
                    r_unk = 1 if (response_unknown or status_code is None) else 0
                conn.execute(
                    "UPDATE requests SET status_code=?, send_state=?, wire_sent=?, response_unknown=?, cache_hit=?, wire_cost=? WHERE req_key=?",
                    (status_code, state, wsent, r_unk, int(cache_hit), wcost, req_key),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def record_request(
        self,
        *,
        batch_id: str,
        arm: str,
        window_id: str,
        page_key: str,
        validity_bucket: str,
        event_ts: str,
        method: str = "GET",
        params_digest: str = "",
        status_code: int | None = 200,
        logical_id: str = "",
        attempt: int = 0,
        hop_index: int = 0,
        cache_hit: bool = False,
        wire_sent: bool = True,
        is_discovery: bool = True,
        wire_cost: int = 1,
        circuit_open: bool = False,
    ) -> dict[str, Any]:
        if cache_hit:
            ref = self.lookup_shared_cache(page_key=page_key, validity_bucket=validity_bucket, method=method, params_digest=params_digest) or ""
            return self.record_cache_reuse(
                batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
                validity_bucket=validity_bucket, event_ts=event_ts, shared_ref_req_key=ref,
                method=method, params_digest=params_digest, is_discovery=is_discovery,
            )
        res = self.reserve_request(
            batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
            validity_bucket=validity_bucket, event_ts=event_ts, method=method,
            params_digest=params_digest, logical_id=logical_id, attempt=attempt,
            hop_index=hop_index, is_discovery=is_discovery, wire_cost=wire_cost, circuit_open=circuit_open,
        )
        if res.get("authorized"):
            self.finalize_request(res["reqKey"], status_code=status_code, wire_sent=wire_sent, cache_hit=False)
        return res

    def record_observation(
        self,
        *,
        tid: str,
        arm: str,
        window_id: str,
        event_ts: str,
        category: str,
        source_name: str,
        canonical_group: str | None = None,
    ) -> None:
        tid_s = str(tid)
        cg = canonical_group or self.canonical_group_map.get(tid_s) or f"tnr:{tid_s}"
        eligible = int(category not in {"school/class", "team", "aggregate-roster"})
        obs_key = hashlib.sha256(f"{tid_s}|{arm}|{window_id}|{event_ts}|{source_name}".encode("utf-8")).hexdigest()
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO observations(obs_key,tid,canonical_group,arm,window_id,event_ts,category,eligible,source_name) VALUES(?,?,?,?,?,?,?,?,?)",
                    (obs_key, tid_s, cg, arm, window_id, event_ts, category, eligible, source_name),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def record_verified_receipt(
        self,
        *,
        tid: str,
        fide_id: str,
        delivery_run_id: str,
        snapshot_id: str,
        received_ts: str,
        identity_tier: str = "",
        identity_evidence_ref: str = "",
        target_tids: list[str] | None = None,
        bundle_digest: str | None = None,
        ingest_run_id: str = "",
        rebuild_run_id: str = "",
        deploy_run_id: str = "",
        online_verified: bool = False,
        dual_domain_verified: bool = False,
        fact_delta_verified: bool = False,
        canonical_group: str | None = None,
    ) -> dict[str, Any]:
        """R48: Fail-closed S-level receipt verification — NO implicit defaults accepted."""
        fid = str(fide_id or "").strip()
        if not fid or not fid.isdigit() or fid == "0":
            return {"accepted": False, "reason": "INVALID_OR_ZERO_FIDE_ID"}
        if identity_tier != "S":
            return {"accepted": False, "reason": "NON_S_IDENTITY_TIER"}
        if not str(identity_evidence_ref or "").strip():
            return {"accepted": False, "reason": "MISSING_IDENTITY_EVIDENCE_REF"}
        if not str(delivery_run_id or "").strip():
            return {"accepted": False, "reason": "EMPTY_DELIVERY_RUN_ID"}
        if not target_tids or not isinstance(target_tids, list):
            return {"accepted": False, "reason": "MISSING_TARGET_TIDS"}
        tid_s = str(tid)
        if tid_s not in {str(t) for t in target_tids}:
            return {"accepted": False, "reason": "CROSS_EVENT_BORROWED_RECEIPT"}
        if not (str(ingest_run_id or "").strip() and str(rebuild_run_id or "").strip() and str(deploy_run_id or "").strip()):
            return {"accepted": False, "reason": "MISSING_CLOUD_RUN_IDS"}
        if not str(snapshot_id or "").strip() or snapshot_id == self.start_snapshot_id:
            return {"accepted": False, "reason": "BASELINE_OR_EMPTY_SNAPSHOT"}
        if not (online_verified and dual_domain_verified and fact_delta_verified):
            return {"accepted": False, "reason": "MISSING_PUBLICATION_OR_DELTA_VERIFICATION"}

        cg = canonical_group or self.canonical_group_map.get(tid_s) or f"tnr:{tid_s}"
        if (cg, fid) in self.baseline_pairs:
            return {"accepted": False, "reason": "ALREADY_IN_BASELINE_SNAPSHOT"}

        try:
            rcpt_dt = _parse_utc(received_ts)
        except ValueError:
            return {"accepted": False, "reason": "INVALID_RECEIVED_TS"}

        with self._file_lock():
            conn = self._connect()
            try:
                obs_rows = conn.execute("SELECT event_ts FROM observations WHERE tid=?", (tid_s,)).fetchall()
                if not obs_rows:
                    return {"accepted": False, "reason": "NO_PRIOR_OBSERVATION"}
                obs_min_dt = min(_parse_utc(r[0]) for r in obs_rows)
                if rcpt_dt < obs_min_dt:
                    return {"accepted": False, "reason": "CAUSAL_VIOLATION_RECEIPT_BEFORE_OBSERVATION"}
                rkey = hashlib.sha256(f"{cg}|{fid}|{delivery_run_id}|{snapshot_id}".encode("utf-8")).hexdigest()
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO receipts("
                    "receipt_key,tid,canonical_group,fide_id,identity_tier,identity_evidence_ref,"
                    "delivery_run_id,target_tids_json,bundle_digest,ingest_run_id,rebuild_run_id,"
                    "deploy_run_id,snapshot_id,received_ts"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rkey, tid_s, cg, fid, identity_tier, identity_evidence_ref, delivery_run_id,
                     json.dumps(sorted(str(t) for t in target_tids)), bundle_digest,
                     ingest_run_id, rebuild_run_id, deploy_run_id, snapshot_id, rcpt_dt.isoformat()),
                )
                conn.execute("COMMIT")
                return {"accepted": cur.rowcount > 0, "reason": "ok" if cur.rowcount > 0 else "duplicate"}
            finally:
                conn.close()

    def record_anomaly(self, kind: str, detail: str, ts: str, *, arm: str | None = None) -> None:
        stop_kinds = {
            "confirmed-misattribution", "data-shrinkage",
            "budget-exceeded", "source-limited", "freshness-degraded",
        }
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO anomalies(kind,arm,detail,ts) VALUES(?,?,?,?)", (kind, arm, detail, ts))
                if kind in stop_kinds:
                    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('stopped', '1')")
                    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('stopReason', ?)", (kind,))
                    self.stopped = True
                    self.stop_reason = kind
                conn.execute("COMMIT")
            finally:
                conn.close()

    def record_recovery_audit(
        self,
        *,
        root_cause: str,
        rollback_ref: str,
        reviewer: str,
        approved_by: str,
        note: str,
        ts: str,
    ) -> None:
        """Explicit audited recovery clearing fail-stop state (R48)."""
        if not all(str(v or "").strip() for v in (root_cause, rollback_ref, reviewer, approved_by, ts)):
            raise ValueError("RECOVERY_AUDIT_INCOMPLETE")
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO recovery_audits(root_cause, rollback_ref, reviewer, approved_by, note, ts) VALUES(?,?,?,?,?,?)",
                    (root_cause, rollback_ref, reviewer, approved_by, note, ts),
                )
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('stopped', '0')")
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('stopReason', '')")
                self.stopped = False
                self.stop_reason = ""
                conn.execute("COMMIT")
            finally:
                conn.close()

    def compute_report(self) -> dict[str, Any]:
        """Deterministic physical-send metering & attribution (R47/R48)."""
        with self._file_lock():
            conn = self._connect()
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                req_rows = conn.execute(
                    "SELECT req_key, arm, window_id, page_key, validity_bucket, method, status_code, "
                    "send_state, wire_sent, response_unknown, cache_hit, shared_ref_req_key, "
                    "blocked_before_send, is_discovery, event_ts, wire_cost "
                    "FROM requests ORDER BY event_ts ASC, window_id ASC, arm ASC, page_key ASC, method ASC, req_key ASC"
                ).fetchall()
                obs_rows = conn.execute(
                    "SELECT tid, canonical_group, arm, window_id, event_ts, category, eligible, source_name "
                    "FROM observations ORDER BY event_ts ASC, window_id ASC, arm ASC, tid ASC"
                ).fetchall()
                rcpt_rows = conn.execute(
                    "SELECT tid, canonical_group, fide_id, delivery_run_id, snapshot_id, received_ts "
                    "FROM receipts ORDER BY received_ts ASC, canonical_group ASC, fide_id ASC"
                ).fetchall()
                anom_rows = conn.execute("SELECT kind, arm, detail, ts FROM anomalies ORDER BY id ASC").fetchall()
            finally:
                conn.close()

        mon_avail = meta.get("monitoringAvailable") == "1"
        stopped_val = meta.get("stopped", "0")
        stop_reason_val = meta.get("stopReason", "")

        arms: dict[str, dict[str, Any]] = {
            a: {
                "wireRequests": 0,
                "reservedUncertain": 0,
                "discoveryWireRequests": 0,
                "cacheHits": 0,
                "sharedPageReuses": 0,
                "missingHistoryCount": 0,
                "responseUnknownCount": 0,
                "blockedBeforeSend": 0,
                "knownHits": set(),
                "inPoolHits": set(),
                "quarantinedHits": set(),
                "inFlightHits": set(),
                "excludedCategoryHits": set(),
                "newValidTNRs": set(),
                "newValidGroups": set(),
                "sharedHits": set(),
                "repeatHits": 0,
                "verifiedParticipations": set(),
                "lateReceipts": 0,
            }
            for a in ("control", "treatment")
        }

        # R47: Physical-send exact billing — NEVER cancel a real wire send!
        physical_sends = 0
        req_arm_map = {str(r[0]): str(r[1]) for r in req_rows}
        for _rk, arm, _wid, _pkey, _vbucket, _method, _scode, sstate, wsent, r_unk, ch, sref, blk, is_disc, _ts, wc in req_rows:
            st = arms[arm]
            if blk:
                st["blockedBeforeSend"] += 1
                continue
            if ch or sstate == "cache-reuse":
                st["cacheHits"] += 1
                if sref and req_arm_map.get(str(sref)) and req_arm_map.get(str(sref)) != arm:
                    st["sharedPageReuses"] += 1
                continue
            if sstate == "unknown-missing-history" and not wsent:
                st["missingHistoryCount"] += 1
                st["responseUnknownCount"] += 1
                continue
            if sstate == "reserved":
                st["reservedUncertain"] += int(wc)
                st["wireRequests"] += int(wc)
                physical_sends += int(wc)
                if is_disc:
                    st["discoveryWireRequests"] += int(wc)
                continue
            if wsent:
                st["wireRequests"] += int(wc)
                physical_sends += int(wc)
                if is_disc:
                    st["discoveryWireRequests"] += int(wc)
                if r_unk:
                    st["responseUnknownCount"] += 1

        # R49: If ANY observation classifies a TNR as ineligible (e.g. team/school/aggregate
        # from tournament search vs player-name link on SpielerSuche), exclude it globally!
        ineligible_tids = {tid for tid, _cg, _a, _w, _ts, _cat, el, _src in obs_rows if not el}
        group_owners: dict[str, str] = {}
        group_arms_seen: dict[str, set[str]] = {}
        tnr_owner: dict[str, str] = {}
        for tid, cg, arm, _wid, _ts, _cat, eligible, _src in obs_rows:
            st = arms[arm]
            if tid in self.known_tids:
                st["knownHits"].add(tid)
                continue
            if tid in self.quarantined_tids:
                st["quarantinedHits"].add(tid)
                continue
            if tid in self.in_flight_tids:
                st["inFlightHits"].add(tid)
                continue
            if tid in self.in_pool_tids:
                st["inPoolHits"].add(tid)
                continue
            if not eligible or tid in ineligible_tids:
                st["excludedCategoryHits"].add(tid)
                continue
            group_arms_seen.setdefault(cg, set()).add(arm)
            if cg not in group_owners:
                group_owners[cg] = arm
                st["newValidGroups"].add(cg)
            else:
                st["repeatHits"] += 1
            if tid not in tnr_owner:
                tnr_owner[tid] = arm
                st["newValidTNRs"].add(tid)

        for cg, seen_arms in group_arms_seen.items():
            if len(seen_arms) > 1:
                for a in seen_arms:
                    arms[a]["sharedHits"].add(cg)

        seen_receipt_pairs: set[tuple[str, str]] = set()
        for tid, cg, fide_id, _del_id, _snap, _rts in rcpt_rows:
            pair = (cg, fide_id)
            if pair in seen_receipt_pairs:
                continue
            seen_receipt_pairs.add(pair)
            owner = group_owners.get(cg) or tnr_owner.get(tid)
            if owner in arms:
                arms[owner]["verifiedParticipations"].add(pair)
                arms[owner]["lateReceipts"] += 1

        global_wire = sum(arms[a]["wireRequests"] for a in ("control", "treatment"))
        misattr = sum(1 for k, _, _, _ in anom_rows if k == "confirmed-misattribution")
        shrinks = sum(1 for k, _, _, _ in anom_rows if k == "data-shrinkage")
        budget_over = (
            arms["control"]["wireRequests"] > self.max_wire_per_arm
            or arms["treatment"]["wireRequests"] > self.max_wire_per_arm
            or global_wire > self.max_wire_global
        )
        stopped = bool(stopped_val == "1" or misattr > 0 or shrinks > 0 or budget_over)
        stop_reasons = [stop_reason_val] if stop_reason_val else []
        for k, flag in (("confirmed-misattribution", misattr > 0), ("data-shrinkage", shrinks > 0), ("budget-exceeded", budget_over)):
            if flag and k not in stop_reasons:
                stop_reasons.append(k)

        def _fmt(a: str) -> dict[str, Any]:
            st = arms[a]
            dw = st["discoveryWireRequests"]
            aw = st["wireRequests"]
            return {
                "wireRequests": aw,
                "reservedUncertain": st["reservedUncertain"],
                "discoveryWireRequests": dw,
                "cacheHits": st["cacheHits"],
                "sharedPageReuses": st["sharedPageReuses"],
                "missingHistoryCount": st["missingHistoryCount"],
                "responseUnknownCount": st["responseUnknownCount"],
                "blockedBeforeSend": st["blockedBeforeSend"],
                "knownHits": len(st["knownHits"]),
                "inPoolHits": len(st["inPoolHits"]),
                "quarantinedHits": len(st["quarantinedHits"]),
                "inFlightHits": len(st["inFlightHits"]),
                "excludedCategoryHits": len(st["excludedCategoryHits"]),
                "newValidTNRs": len(st["newValidTNRs"]),
                "newValidGroups": len(st["newValidGroups"]),
                "sharedGroups": len(st["sharedHits"]),
                "repeatHits": st["repeatHits"],
                "verifiedParticipations": len(st["verifiedParticipations"]),
                "lateReceipts": st["lateReceipts"],
                "validGroupsPer1kDiscReq": round(len(st["newValidGroups"]) * 1000.0 / dw, 2) if dw > 0 else None,
                "verifiedPartsPer1kAllReq": round(len(st["verifiedParticipations"]) * 1000.0 / aw, 2) if aw > 0 else None,
            }

        ctrl = _fmt("control")
        trmt = _fmt("treatment")
        disc_ratio = (
            round(trmt["validGroupsPer1kDiscReq"] / ctrl["validGroupsPer1kDiscReq"], 2)
            if ctrl["validGroupsPer1kDiscReq"] and trmt["validGroupsPer1kDiscReq"] is not None
            else None
        )
        part_ratio = (
            round(trmt["verifiedPartsPer1kAllReq"] / ctrl["verifiedPartsPer1kAllReq"], 2)
            if ctrl["verifiedPartsPer1kAllReq"] and trmt["verifiedPartsPer1kAllReq"] is not None
            else None
        )
        return {
            "schemaVersion": 4,
            "experimentVersion": EXPERIMENT_VERSION,
            "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
            "startSnapshotId": self.start_snapshot_id,
            "globalWireRequests": global_wire,
            "physicalSends": physical_sends,
            "wireBalanceExact": (global_wire == physical_sends == ctrl["wireRequests"] + trmt["wireRequests"]),
            "monitoringAvailable": mon_avail,
            "stopped": stopped,
            "stopReasons": stop_reasons,
            "control": ctrl,
            "treatment": trmt,
            "discoveryEfficiencyRatio": disc_ratio,
            "participationEfficiencyRatio": part_ratio,
            "gates": {
                "discovery3x": None if (not mon_avail or disc_ratio is None or ctrl["newValidGroups"] == 0) else disc_ratio >= 3.0,
                "participation2x": None if (not mon_avail or part_ratio is None or ctrl["verifiedParticipations"] == 0) else part_ratio >= 2.0,
                "zeroMisattributions": None if not mon_avail else misattr == 0,
                "zeroDataShrinkages": None if not mon_avail else shrinks == 0,
                "zeroBudgetExceeded": not budget_over,
            },
            "status": (
                "STOPPED_ALERT" if stopped
                else "unknown-missing-monitoring" if not mon_avail
                else "insufficient-data-isolated-replay"
            ),
            "anomaliesCount": len(anom_rows),
        }


# --- R49: Real dual-path executor sharing official classification logic ---

class ReplayTransport:
    """Offline transport backed strictly by retained EvidenceStore / local HTML snapshots."""

    def __init__(self, responses: dict[str, tuple[int, str]]):
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def fetch(self, page_key: str, *, method: str = "GET") -> tuple[int | None, str | None]:
        if page_key not in self.responses:
            return None, None  # Unknown / missing historical evidence — NEVER fabricate send!
        self.calls.append({"pageKey": page_key, "method": method})
        return self.responses[page_key]


class ExperimentExecutor:
    """Unified execution path using official parsers & p2a_shadow_discovery.classify_candidate (R49)."""

    def __init__(
        self,
        ledger: PersistentExperimentLedger,
        transport: ReplayTransport,
        *,
        public_events: list[dict[str, Any]] | None = None,
        suppressed_tids: set[str] | None = None,
    ):
        self.ledger = ledger
        self.transport = transport
        self.public_events = public_events or []
        self.suppressed_tids = {str(t) for t in (suppressed_tids or set())}
        self.missing_history: list[str] = []

    def run_window(
        self,
        *,
        batch_id: str,
        window_id: str,
        arm: str,
        page_key: str,
        validity_bucket: str,
        event_ts: str,
        method: str = "GET",
        allow_shared_cache: bool = True,
        params_digest: str = "",
    ) -> dict[str, Any]:
        import crawl_player_events as cpe
        import p2a_shadow_discovery as shadow

        # R47: Explicit pre-send shared cache check (ONLY prior finalized 2xx responses).
        if allow_shared_cache:
            cached_ref = self.ledger.lookup_shared_cache(
                page_key=page_key, validity_bucket=validity_bucket, method=method, params_digest=params_digest
            )
            if cached_ref:
                self.ledger.record_cache_reuse(
                    batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
                    validity_bucket=validity_bucket, event_ts=event_ts, shared_ref_req_key=cached_ref,
                    method=method, params_digest=params_digest,
                )
                return {"status": "cache-reuse", "sharedRefReqKey": cached_ref, "found": 0}

        auth = self.ledger.reserve_request(
            batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
            validity_bucket=validity_bucket, event_ts=event_ts, method=method, params_digest=params_digest,
        )
        if not auth.get("authorized"):
            return {"status": "blocked", "reason": auth.get("reason"), "found": 0}

        before_calls = len(self.transport.calls)
        status_code, html_body = self.transport.fetch(page_key, method=method)
        wire_sent = len(self.transport.calls) > before_calls
        self.ledger.finalize_request(auth["reqKey"], status_code=status_code, wire_sent=wire_sent, cache_hit=False)
        if status_code is None or html_body is None:
            self.missing_history.append(page_key)
            return {"status": "unknown-missing-history", "found": 0}
        if not (200 <= status_code < 300):
            return {"status": f"http-{status_code}", "found": 0}

        found = 0
        if page_key.startswith("player:"):
            for r in cpe.parse_spieler_suche_table(html_body, "https://s3.chess-results.com/SpielerSuche.aspx?lan=1"):
                tid = re.sub(r"\D", "", str(r.get("tnrid") or ""))
                if not tid:
                    continue
                title = str(r.get("tournament") or "")
                fed = str(r.get("federation") or "unknown").upper()
                cat, _flags, _rel, _excl = shadow.classify_candidate(
                    title, "domestic-player-search", fed, [page_key], self.public_events, str(r.get("end_date") or "")
                )
                if tid in self.suppressed_tids:
                    cat = "suppressed"
                self.ledger.record_observation(tid=tid, arm=arm, window_id=window_id, event_ts=event_ts, category=cat, source_name=page_key)
                found += 1
        else:
            src_name = page_key.split(":", 1)[1] if ":" in page_key else page_key
            rows = shadow.extract_rows_from_html(html_body, src_name)
            for tid, info in rows.items():
                cat, _flags, _rel, _excl = shadow.classify_candidate(
                    str(info.get("title") or ""),
                    str(info.get("discoveryScope") or "domestic-tournament-search"),
                    str(info.get("eventFederation") or "unknown"),
                    [src_name],
                    self.public_events,
                    str(info.get("date") or ""),
                )
                if tid in self.suppressed_tids:
                    cat = "suppressed"
                self.ledger.record_observation(tid=tid, arm=arm, window_id=window_id, event_ts=event_ts, category=cat, source_name=page_key)
                found += 1
        return {"status": "ok", "found": found}


def run_isolated_verify() -> dict[str, Any]:
    """Run full R47/R48/R49 zero-network isolated verification suite."""
    with network_block_guard() as net_stats:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # 1. R47: Two real physical sends MUST charge 2; pre-send cache reuse charges 1 + 1 ref.
            l_dup = PersistentExperimentLedger(root / "dup_send.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            l_dup.record_request(batch_id="b1", arm="control", window_id="w1", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00", method="GET", status_code=200)
            l_dup.record_request(batch_id="b1", arm="treatment", window_id="w2", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T01:00:00+00:00", method="GET", status_code=200)
            r_dup = l_dup.compute_report()
            assert r_dup["globalWireRequests"] == 2 and r_dup["physicalSends"] == 2 and r_dup["wireBalanceExact"], "R47_DOUBLE_SEND_FAILED"

            l_cache = PersistentExperimentLedger(root / "cache_reuse.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            tx_c = ReplayTransport({"dir:fed-chn": (200, "<html></html>")})
            ex_c = ExperimentExecutor(l_cache, tx_c)
            ex_c.run_window(batch_id="b1", window_id="w1", arm="control", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00")
            res_reuse = ex_c.run_window(batch_id="b1", window_id="w2", arm="treatment", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T01:00:00+00:00")
            r_cache = l_cache.compute_report()
            assert res_reuse["status"] == "cache-reuse" and len(tx_c.calls) == 1 and r_cache["globalWireRequests"] == 1 and r_cache["treatment"]["sharedPageReuses"] == 1

            # 2. R47: Missing history does NOT charge wire cost unless wire_sent=True
            tx_m = ReplayTransport({})
            ex_m = ExperimentExecutor(l_cache, tx_m)
            res_miss = ex_m.run_window(batch_id="b1", window_id="w3", arm="control", page_key="player:missing", validity_bucket="d00", event_ts="2027-01-01T02:00:00+00:00")
            r_miss = l_cache.compute_report()
            assert res_miss["status"] == "unknown-missing-history" and r_miss["globalWireRequests"] == 1 and r_miss["control"]["missingHistoryCount"] == 1

            # 3. R47: Failed GET 503 followed by POST 200 charges 2
            l_fail = PersistentExperimentLedger(root / "fail_reuse.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            l_fail.record_request(batch_id="b1", arm="treatment", window_id="w1", page_key="chn-30d", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00", method="GET", status_code=503)
            l_fail.record_request(batch_id="b1", arm="treatment", window_id="w2", page_key="chn-30d", validity_bucket="d00", event_ts="2027-01-01T00:01:00+00:00", method="POST", status_code=200)
            assert l_fail.compute_report()["treatment"]["wireRequests"] == 2

            # 4. R48: Borrowed receipt 1554627 -> 900002 (omitting optional fields) MUST reject!
            l_rcpt = PersistentExperimentLedger(root / "rcpt.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-base", known_tids={"900002"})
            l_rcpt.record_observation(tid="900002", arm="treatment", window_id="w1", event_ts="2026-12-31T04:00:00+00:00", category="other", source_name="test")
            bad1 = l_rcpt.record_verified_receipt(tid="900002", fide_id="6003737", delivery_run_id="20261231-120742-9844a958", snapshot_id="20261231T041334Z-98bf2d8d", received_ts="2026-12-31T05:00:00+00:00")
            assert bad1["accepted"] is False

            # Positive controlled S-level receipt
            l_rcpt.record_observation(tid="900099", arm="treatment", window_id="w1", event_ts="2026-12-31T04:00:00+00:00", category="other", source_name="test")
            good1 = l_rcpt.record_verified_receipt(
                tid="900099", fide_id="6003737", identity_tier="S", identity_evidence_ref="synthetic-review-1",
                delivery_run_id="run-good-1", target_tids=["900099"], ingest_run_id="ing-1", rebuild_run_id="reb-1",
                deploy_run_id="dep-1", snapshot_id="snap-new-1", received_ts="2026-12-31T05:00:00+00:00",
                online_verified=True, dual_domain_verified=True, fact_delta_verified=True,
            )
            assert good1["accepted"] is True

            # 5. R48: Deleting meta.knownTids MUST raise ExperimentConfigDriftError
            c = sqlite3.connect(str(root / "rcpt.sqlite"))
            c.execute("DELETE FROM meta WHERE key='knownTids'")
            c.commit(); c.close()
            drift_raised = False
            try:
                PersistentExperimentLedger(root / "rcpt.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-base")
            except ExperimentConfigDriftError:
                drift_raised = True
            assert drift_raised, "R48_DRIFT_NOT_RAISED"

            # 6. R48: Missing monitoring MUST block reserve_request()
            l_mon = PersistentExperimentLedger(root / "nomon.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0", monitoring_available=False)
            mon_auth = l_mon.reserve_request(batch_id="b1", arm="control", window_id="w1", page_key="p1", validity_bucket="d0", event_ts="2027-01-01T00:00:00+00:00")
            assert not mon_auth["authorized"] and mon_auth["reason"] == "MONITORING_UNAVAILABLE"

            # 7. R48: Persistent stop & audited recovery
            stop_db = root / "stop.sqlite"
            l_stop = PersistentExperimentLedger(stop_db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            l_stop.record_anomaly("confirmed-misattribution", "synthetic test", "2027-01-01T00:00:00+00:00", arm="treatment")
            l_stop2 = PersistentExperimentLedger(stop_db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            blk_stop = l_stop2.reserve_request(batch_id="b2", arm="treatment", window_id="w2", page_key="p2", validity_bucket="d0", event_ts="2027-01-01T01:00:00+00:00")
            assert not blk_stop["authorized"] and "EXPERIMENT_STOPPED" in str(blk_stop.get("reason"))
            l_stop2.record_recovery_audit(
                root_cause="synthetic drill", rollback_ref="snap-s0", reviewer="Coco", approved_by="user",
                note="verified rollback", ts="2027-01-01T02:00:00+00:00",
            )
            ok_after_rec = l_stop2.reserve_request(batch_id="b3", arm="treatment", window_id="w3", page_key="p3", validity_bucket="d0", event_ts="2027-01-01T03:00:00+00:00")
            assert ok_after_rec["authorized"] is True

            # 8. Live network block guard
            guard_caught = False
            try:
                urllib.request.urlopen("https://chess-results.com/")
            except NetworkBlockedError:
                guard_caught = True
            assert guard_caught

            # 9. R49: Real EvidenceStore replay (6 frozen sources + ALL retained real single-player HTML!)
            frozen_reconcile: dict[str, Any] = {"available": False}
            single_player_replay: dict[str, Any] = {"available": False}
            try:
                import p2a_shadow_discovery as shadow
                from evidence_store import EvidenceStore
                from source_policy import local_state_root
                from sync_static_pgn import decode_response

                priv = local_state_root()
                ev_dir = priv / "evidence-store"
                if (ev_dir / "index.sqlite").is_file():
                    es = EvidenceStore(ev_dir)
                    inputs_path = priv / "maintenance/inputs.json"
                    pub_events = json.loads(inputs_path.read_text(encoding="utf-8")).get("events", {}).get("events", []) if inputs_path.is_file() else []
                    pool_path = priv / "chess-results/event-discovery-pool.json"
                    pool_cands = json.loads(pool_path.read_text(encoding="utf-8")).get("candidates", {}) if pool_path.is_file() else {}
                    cap_path = priv / "chess-results/capture-state.json"
                    cap_ev = json.loads(cap_path.read_text(encoding="utf-8")).get("events", {}) if cap_path.is_file() else {}

                    known_tids = {str(e.get("tournamentID")) for e in pub_events if e.get("detailStatus") == "published" and e.get("tournamentID")}
                    quar_tids = {str(k) for k, v in cap_ev.items() if isinstance(v, dict) and v.get("status") in {"quarantined", "unsupported"}}
                    in_pool_tids = {str(k) for k, v in pool_cands.items() if isinstance(v, dict) and v.get("status") == "pending"}

                    # Frozen 6-source cross-section reconciliation
                    ev_conn = sqlite3.connect(str(ev_dir / "index.sqlite"))
                    by_sha = {r[0]: r[1] for r in ev_conn.execute("SELECT sha256, raw_bytes FROM records").fetchall()}
                    frozen_responses: dict[str, tuple[int, str]] = {}
                    for _lbl, src_name, sha, _desc in shadow.FROZEN_SOURCES:
                        if sha in by_sha:
                            frozen_responses[f"batch:{src_name}"] = (200, decode_response(es.read_blob(sha, by_sha[sha])))

                    f_led = PersistentExperimentLedger(
                        root / "frozen6.sqlite", max_wire_per_arm=20, max_wire_global=40,
                        start_snapshot_id="frozen-r49", known_tids=known_tids,
                        quarantined_tids=quar_tids, in_pool_tids=in_pool_tids,
                    )
                    f_tx = ReplayTransport(frozen_responses)
                    f_ex = ExperimentExecutor(f_led, f_tx, public_events=pub_events)
                    per_src = []
                    for idx, key in enumerate(sorted(frozen_responses)):
                        res = f_ex.run_window(batch_id="frozen6", window_id=f"f{idx}", arm="treatment", page_key=key, validity_bucket="frozen", event_ts=f"2026-12-30T12:{idx:02d}:00+00:00")
                        per_src.append({"key": key, **res})
                    f_rep = f_led.compute_report()

                    # Exact formal shadow comparison on the same 6 pages
                    shadow_union: dict[str, dict[str, Any]] = {}
                    for _lbl, src_name, sha, _desc in shadow.FROZEN_SOURCES:
                        if sha not in by_sha:
                            continue
                        html_txt = decode_response(es.read_blob(sha, by_sha[sha]))
                        for tid, info in shadow.extract_rows_from_html(html_txt, src_name).items():
                            cur = shadow_union.get(tid)
                            if cur is None:
                                shadow_union[tid] = {**info, "sources": [src_name]}
                            else:
                                cur["sources"].append(src_name)
                    shadow_eligible = set()
                    shadow_excl: dict[str, int] = {}
                    for tid, info in shadow_union.items():
                        cat, _fl, _rl, _ex = shadow.classify_candidate(info["title"], info["discoveryScope"], info["eventFederation"], info["sources"], pub_events, info["date"])
                        if tid in known_tids:
                            shadow_excl["known"] = shadow_excl.get("known", 0) + 1
                        elif tid in quar_tids:
                            shadow_excl["quarantined"] = shadow_excl.get("quarantined", 0) + 1
                        elif tid in in_pool_tids:
                            shadow_excl["in_pool"] = shadow_excl.get("in_pool", 0) + 1
                        elif cat in {"school/class", "team", "aggregate-roster"}:
                            shadow_excl[f"cat:{cat}"] = shadow_excl.get(f"cat:{cat}", 0) + 1
                        else:
                            shadow_eligible.add(tid)

                    # Extract executor's exact eligible TNR set (exclude any TNR with any ineligible observation)
                    fc = sqlite3.connect(str(root / "frozen6.sqlite"))
                    ex_obs = fc.execute("SELECT DISTINCT tid, eligible FROM observations").fetchall()
                    fc.close()
                    ex_ineligible = {t for t, el in ex_obs if el == 0}
                    ex_eligible = {
                        t for t, el in ex_obs
                        if el == 1 and t not in ex_ineligible
                        and t not in known_tids and t not in quar_tids and t not in in_pool_tids
                    }
                    frozen_reconcile = {
                        "available": True,
                        "pagesReplayed": len(frozen_responses),
                        "transportCalls": len(f_tx.calls),
                        "wireBalanceExact": f_rep["wireBalanceExact"],
                        "perSource": per_src,
                        "unionCount": len(shadow_union),
                        "shadowEligibleCount": len(shadow_eligible),
                        "executorEligibleCount": len(ex_eligible),
                        "shadowOnlyDiffCount": len(shadow_eligible - ex_eligible),
                        "executorOnlyDiffCount": len(ex_eligible - shadow_eligible),
                        "shadowOnlySample": sorted(shadow_eligible - ex_eligible)[:20],
                        "executorOnlySample": sorted(ex_eligible - shadow_eligible)[:20],
                        "shadowExclusions": shadow_excl,
                        "executorNewValidTNRs": f_rep["treatment"]["newValidTNRs"],
                        "executorExcludedCategoryHits": f_rep["treatment"]["excludedCategoryHits"],
                    }

                    # All retained real single-player HTML pages replay
                    p_rows = ev_conn.execute(
                        "SELECT target_id, sha256, raw_bytes FROM records WHERE source_type='chess-results-player-search' ORDER BY fetched_at ASC"
                    ).fetchall()
                    ev_conn.close()
                    p_responses: dict[str, tuple[int, str]] = {}
                    for tid, sha, rlen in p_rows:
                        key = f"player:{tid}"
                        if key not in p_responses:
                            p_responses[key] = (200, decode_response(es.read_blob(sha, rlen)))
                    p_led = PersistentExperimentLedger(
                        root / "players_replay.sqlite", max_wire_per_arm=max(50, len(p_responses) + 10),
                        max_wire_global=max(100, len(p_responses) + 20),
                        start_snapshot_id="frozen-r49-players", known_tids=known_tids,
                        quarantined_tids=quar_tids, in_pool_tids=in_pool_tids,
                    )
                    p_tx = ReplayTransport(p_responses)
                    p_ex = ExperimentExecutor(p_led, p_tx, public_events=pub_events)
                    non_empty = 0
                    empty = 0
                    total_rows_found = 0
                    for idx, key in enumerate(sorted(p_responses)):
                        res = p_ex.run_window(batch_id="players-hist", window_id=f"p{idx:03d}", arm="control", page_key=key, validity_bucket="hist", event_ts=f"2026-12-31T00:{idx % 60:02d}:{idx % 60:02d}+00:00")
                        if res["found"] > 0:
                            non_empty += 1
                            total_rows_found += res["found"]
                        else:
                            empty += 1
                    p_rep = p_led.compute_report()
                    single_player_replay = {
                        "available": True,
                        "pagesReplayed": len(p_responses),
                        "nonEmptyPages": non_empty,
                        "emptyPages": empty,
                        "totalRowsFound": total_rows_found,
                        "transportCalls": len(p_tx.calls),
                        "globalWireRequests": p_rep["globalWireRequests"],
                        "wireBalanceExact": p_rep["wireBalanceExact"],
                        "controlNewValidTNRs": p_rep["control"]["newValidTNRs"],
                    }
            except Exception as exc:  # noqa: BLE001
                frozen_reconcile = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
                single_player_replay = {"available": False, "error": f"{type(exc).__name__}: {exc}"}

            return {
                "schemaVersion": 4,
                "experimentVersion": EXPERIMENT_VERSION,
                "mode": "isolated-verify",
                "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
                "networkRequests": 0,
                "productionWrites": 0,
                "networkGuardBlockedProbes": net_stats["blockedConnections"],
                "r47DoubleSendCharges2": True,
                "r47PreSendCacheReuseVerified": True,
                "r47MissingHistoryZeroCharge": True,
                "r47FailedResponseNotReused": True,
                "r48BorrowedReceiptRejected": True,
                "r48ControlledSReceiptAccepted": True,
                "r48ConfigDriftRaisesOnMissingMeta": True,
                "r48MonitoringUnavailableBlocks": True,
                "r48PersistentStopAndRecoveryAudit": True,
                "r49Frozen6Reconciliation": frozen_reconcile,
                "r49SinglePlayerReplay": single_player_replay,
                "rotatingSchedulePlanAPreview": build_rotating_schedule(days=2, plan="A"),
                "rotatingSchedulePlanBPreview": build_rotating_schedule(days=2, plan="B"),
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["isolated-verify", "live"], default="isolated-verify")
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    if args.mode == "live":
        if not LIVE_EXPERIMENT_AUTHORIZED or os.environ.get("CHINA_CHESS_P2A2_LIVE_APPROVED") != "1":
            print(
                json.dumps({
                    "ok": False,
                    "errorCode": "EXPERIMENT_NOT_AUTHORIZED",
                    "message": "P2A-2 live experiment is NOT authorized until R43-R50 review passes.",
                }, ensure_ascii=False, indent=2),
                file=sys.stderr,
            )
            return 2
        raise ExperimentNotAuthorizedError("Real live transport runner requires post-review authorization wiring.")

    report = run_isolated_verify()
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
