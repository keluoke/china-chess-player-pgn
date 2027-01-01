#!/usr/bin/env python3
"""P2A-2 experiment engine, persistent SQLite ledger, independent transport log,
independent receipt verifier, and R55/R56/R57 unified timeline verifier.

HARD SAFETY GATE: ``LIVE_EXPERIMENT_AUTHORIZED = False``.
``--mode live`` ALWAYS exits with code 2 (``EXPERIMENT_NOT_AUTHORIZED``) and
NEVER silently falls back to offline replay.

R55, R56 & R57 guarantees:
1. Physical-send billing decoupled from observation & attribution (R55):
   - Every real physical send is recorded in an independent ``TransportLog``
     owned by the transport layer (never only self-summed from the ledger).
   - Valid pre-send cache reuse checks ``event_ts <= as_of_ts`` (causal, no
     future borrowing), ``send_state='finalized'``, ``wire_sent=1``,
     ``200 <= status_code < 300``, AND ``response_usable=1`` (rejects 200/0B
     empty responses!). Every authorized observing arm parses cached HTML and
     records its own observation; first ownership follows canonical
     ``(event_ts, window_id, arm)`` order regardless of execution permutation.
   - Unresolved ``reserved`` rows freeze budget but are NOT counted as
     ``physicalSends`` or ``wireRequests``; they live in ``reservedUncertain``
     and force ``wireBalanceExact=False``.
   - ``finalize_request()`` enforces a monotonic terminal state machine:
     matching repeats are idempotent; conflicting overwrites (e.g. finalized
     200 -> unsent) are rejected and logged as ``state-transition-conflict``.
2. Independent receipt verification & full baseline persistence (R56):
   - ``record_verified_receipt()`` requires an independent ``ReceiptVerifier``
     backed by actual delivery manifests, cloud run IDs, dual-domain proof, and
     baseline/target snapshot fact sets. Caller booleans, ``target_tids``,
     ``identity_tier``, and ``identity_evidence_ref`` are NEVER trusted.
   - ``baselinePairs``, ``schedule``, ``timezone``, and ``sharedCachePolicy``
     are persisted inside SQLite ``meta`` and covered by ``baselineDigest``.
     Restarting without re-passing ``baseline_pairs`` keeps blocking baseline
     pairs (``ALREADY_IN_BASELINE_SNAPSHOT``); passing a conflicting non-empty
     set raises ``ExperimentConfigDriftError``.
   - On-time vs late receipts are distinguished strictly by
     ``observationCutoff``.
3. Unified dual-path historical timeline replay (R57):
   - Single ``PersistentExperimentLedger`` + single ``ReplayTransport`` +
     single ``TransportLog`` + single ``ReceiptVerifier`` driven by the real
     rotating schedule under ``network_block_guard()``.
   - Exact single-player denominator filters ``page_kind='search-result'``
     (191 frozen = 115 non-empty + 76 empty = 945 rows; 151 with telemetry =
     302 verified HTTP sends, 40 missing telemetry; afternoon 12:00 window =
     25 pages / 50 sends reported separately).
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

# HARD SAFETY GATE: must remain False until explicit post-R51-R58 review approval.
LIVE_EXPERIMENT_AUTHORIZED = False
EXPERIMENT_VERSION = "p2a2-v5-r55-r57"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_SHARED_CACHE_POLICY = "pre-send-finalized-usable-2xx-causal"

REQUIRED_META_KEYS = (
    "experimentVersion",
    "startSnapshotId",
    "maxWirePerArm",
    "maxWireGlobal",
    "knownTids",
    "inPoolTids",
    "quarantinedTids",
    "inFlightTids",
    "baselinePairs",
    "canonicalGroupMap",
    "schedule",
    "timezone",
    "sharedCachePolicy",
    "observationCutoff",
    "monitoringAvailable",
    "stopped",
    "stopReason",
    "baselineDigest",
)

DIGEST_META_KEYS = (
    "experimentVersion",
    "startSnapshotId",
    "maxWirePerArm",
    "maxWireGlobal",
    "knownTids",
    "inPoolTids",
    "quarantinedTids",
    "inFlightTids",
    "baselinePairs",
    "canonicalGroupMap",
    "schedule",
    "timezone",
    "sharedCachePolicy",
    "observationCutoff",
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
    payload = {k: meta.get(k, "") for k in DIGEST_META_KEYS}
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


# --- R55: Independent transport-layer log ---

class TransportLog:
    """Independent physical-send log owned by the transport layer (R55)."""

    def __init__(self, path: pathlib.Path | None = None):
        self.path = pathlib.Path(path) if path else None
        self.entries: list[dict[str, Any]] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_file():
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    s = line.strip()
                    if s:
                        self.entries.append(json.loads(s))

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        rec = dict(entry)
        self.entries.append(rec)
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        return rec

    @property
    def physical_sends(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if not e.get("sharedRef")]


# --- R56: Independent receipt verifier ---

class ReceiptVerifier:
    """Ground-truth receipt verifier backed by delivery manifests & snapshot fact deltas (R56).

    Never trusts caller booleans, caller ``target_tids``, caller ``identity_tier``,
    or caller ``identity_evidence_ref``.
    """

    def __init__(
        self,
        *,
        deliveries: dict[str, dict[str, Any]] | None = None,
        baseline_facts: set[tuple[str, str]] | None = None,
        target_facts: dict[str, dict[tuple[str, str], dict[str, Any]]] | None = None,
    ):
        self.deliveries = {str(k): dict(v) for k, v in (deliveries or {}).items()}
        self.baseline_facts = {(str(cg), str(fid)) for cg, fid in (baseline_facts or set())}
        self.target_facts: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        for snap, mapping in (target_facts or {}).items():
            self.target_facts[str(snap)] = {
                (str(cg), str(fid)): dict(val) for (cg, fid), val in mapping.items()
            }

    def get_delivery(self, delivery_run_id: str) -> dict[str, Any] | None:
        return self.deliveries.get(str(delivery_run_id or ""))

    def get_target_fact(self, snapshot_id: str, canonical_group: str, fide_id: str) -> dict[str, Any] | None:
        return (self.target_facts.get(str(snapshot_id or "")) or {}).get((str(canonical_group), str(fide_id)))

    @classmethod
    def from_local_outbox(
        cls,
        priv_root: pathlib.Path,
        *,
        baseline_facts: set[tuple[str, str]] | None = None,
        target_facts: dict[str, dict[tuple[str, str], dict[str, Any]]] | None = None,
        dual_domain_verified_snapshots: set[str] | None = None,
    ) -> "ReceiptVerifier":
        deliveries: dict[str, dict[str, Any]] = {}
        outbox = priv_root / "outbox"
        runs_dir = priv_root / "runs"
        dd_snaps = {str(s) for s in (dual_domain_verified_snapshots or set())}
        if outbox.is_dir():
            for dp in sorted(outbox.glob("*/delivery.json")):
                try:
                    d = json.loads(dp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                rid = str(d.get("runId") or dp.parent.name)
                tids: set[str] = set()
                bundle_digest = None
                mp = dp.parent / "manifest.json"
                if mp.is_file():
                    try:
                        m = json.loads(mp.read_text(encoding="utf-8"))
                        bundle_digest = hashlib.sha256(mp.read_bytes()).hexdigest()
                        for f in m.get("files") or []:
                            mt = re.search(r"tnr(\d+)", str(f.get("path") or ""))
                            if mt:
                                tids.add(mt.group(1))
                    except (OSError, json.JSONDecodeError):
                        pass
                rp = runs_dir / rid / "result.json"
                if rp.is_file():
                    try:
                        rj = json.loads(rp.read_text(encoding="utf-8"))
                        for t in (rj.get("targets") or {}):
                            if str(t).isdigit():
                                tids.add(str(t))
                    except (OSError, json.JSONDecodeError):
                        pass
                rcpts = d.get("receipts") or {}
                online = rcpts.get("online") or {}
                snap_id = str(online.get("snapshotId") or "")
                ing = rcpts.get("ingest") or {}
                reb = rcpts.get("rebuild") or {}
                dep = rcpts.get("deploy") or {}
                online_ok = bool(d.get("status") == "online-verified" and online.get("ok") is True and snap_id)
                dual_ok = online_ok and (snap_id in dd_snaps)
                deliveries[rid] = {
                    "deliveryRunId": rid,
                    "status": d.get("status"),
                    "targetTids": sorted(tids),
                    "bundleDigest": bundle_digest,
                    "snapshotId": snap_id,
                    "ingestRunId": str(ing.get("runId") or ""),
                    "rebuildRunId": str(reb.get("runId") or ""),
                    "deployRunId": str(dep.get("runId") or ""),
                    "onlineVerified": online_ok,
                    "dualDomainVerified": dual_ok,
                    "verifiedAt": online.get("checkedAt") or d.get("updatedAt"),
                }
        return cls(
            deliveries=deliveries,
            baseline_facts=baseline_facts,
            target_facts=target_facts,
        )


class PersistentExperimentLedger:
    """Atomic, restart-safe, physical-send-metered SQLite ledger (R55/R56)."""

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
        timezone: str = DEFAULT_TIMEZONE,
        shared_cache_policy: str = DEFAULT_SHARED_CACHE_POLICY,
    ):
        self.db_path = pathlib.Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.db_path.with_name(f".{self.db_path.name}.lock")
        self._init_or_reload_meta(
            max_wire_per_arm=int(max_wire_per_arm),
            max_wire_global=int(max_wire_global),
            start_snapshot_id=str(start_snapshot_id),
            known_tids={str(t) for t in (known_tids or set())},
            in_pool_tids={str(t) for t in (in_pool_tids or set())},
            quarantined_tids={str(t) for t in (quarantined_tids or set())},
            in_flight_tids={str(t) for t in (in_flight_tids or set())},
            baseline_pairs={(str(cg), str(fid)) for cg, fid in (baseline_pairs or set())},
            canonical_group_map={str(k): str(v) for k, v in (canonical_group_map or {}).items()},
            monitoring_available=bool(monitoring_available),
            observation_cutoff=str(observation_cutoff),
            schedule=schedule,
            timezone=str(timezone),
            shared_cache_policy=str(shared_cache_policy),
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
        baseline_pairs: set[tuple[str, str]],
        canonical_group_map: dict[str, str],
        monitoring_available: bool,
        observation_cutoff: str,
        schedule: list[dict[str, Any]] | None,
        timezone: str,
        shared_cache_policy: str,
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
                        response_usable INTEGER NOT NULL DEFAULT 1,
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
                        received_ts TEXT NOT NULL,
                        is_late INTEGER NOT NULL DEFAULT 0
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
                    persisted_bp = {(str(x[0]), str(x[1])) for x in json.loads(existing_meta["baselinePairs"])}
                    if baseline_pairs and baseline_pairs != persisted_bp:
                        raise ExperimentConfigDriftError(
                            f"baselinePairs drift: persisted={len(persisted_bp)} != caller={len(baseline_pairs)}"
                        )
                    self.max_wire_per_arm = int(existing_meta["maxWirePerArm"])
                    self.max_wire_global = int(existing_meta["maxWireGlobal"])
                    self.start_snapshot_id = persisted_snap
                    self.known_tids = set(json.loads(existing_meta["knownTids"]))
                    self.in_pool_tids = set(json.loads(existing_meta["inPoolTids"]))
                    self.quarantined_tids = set(json.loads(existing_meta["quarantinedTids"]))
                    self.in_flight_tids = set(json.loads(existing_meta["inFlightTids"]))
                    self.baseline_pairs = persisted_bp
                    self.canonical_group_map = json.loads(existing_meta["canonicalGroupMap"])
                    self.schedule = json.loads(existing_meta["schedule"])
                    self.timezone = existing_meta["timezone"]
                    self.shared_cache_policy = existing_meta["sharedCachePolicy"]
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
                    self.baseline_pairs = set(baseline_pairs)
                    self.canonical_group_map = dict(canonical_group_map)
                    self.schedule = list(schedule or [])
                    self.timezone = timezone
                    self.shared_cache_policy = shared_cache_policy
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
                        "baselinePairs": json.dumps(sorted([[cg, fid] for cg, fid in self.baseline_pairs])),
                        "canonicalGroupMap": json.dumps(self.canonical_group_map, sort_keys=True),
                        "schedule": json.dumps(self.schedule, sort_keys=True),
                        "timezone": self.timezone,
                        "sharedCachePolicy": self.shared_cache_policy,
                        "observationCutoff": observation_cutoff,
                        "monitoringAvailable": "1" if monitoring_available else "0",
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
        as_of_ts: str | None = None,
    ) -> str | None:
        """Return req_key of an earlier finalized, usable 2xx physical send (causal, R55)."""
        cutoff_dt = _parse_utc(as_of_ts) if as_of_ts else None
        with self._file_lock():
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT req_key, event_ts FROM requests "
                    "WHERE page_key=? AND validity_bucket=? AND method=? AND params_digest=? "
                    "AND send_state='finalized' AND cache_hit=0 AND wire_sent=1 AND response_usable=1 "
                    "AND status_code >= 200 AND status_code < 300 "
                    "ORDER BY event_ts ASC, req_key ASC",
                    (page_key, validity_bucket, method.upper(), params_digest),
                ).fetchall()
                for rk, ets in rows:
                    if cutoff_dt is not None and _parse_utc(ets) > cutoff_dt:
                        continue
                    return str(rk)
                return None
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
        """Record a pre-send cache reuse referencing a real finalized usable 2xx send (0 wire)."""
        req_key = self._req_key(batch_id, arm, window_id, page_key, validity_bucket, method.upper(), 0, 0, event_ts, params_digest)
        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO requests("
                    "req_key,batch_id,arm,window_id,page_key,validity_bucket,params_digest,logical_id,attempt,hop_index,"
                    "method,status_code,send_state,wire_sent,response_unknown,response_usable,cache_hit,shared_ref_req_key,"
                    "blocked_before_send,is_discovery,event_ts,wire_cost"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, "", 0, 0,
                     method.upper(), 200, "cache-reuse", 0, 0, 1, 1, shared_ref_req_key, 0, int(is_discovery), event_ts, 0),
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
        """Atomically authorize & reserve a physical send BEFORE transport I/O (R55/R56)."""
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
                        "method,status_code,send_state,wire_sent,response_unknown,response_usable,cache_hit,shared_ref_req_key,"
                        "blocked_before_send,is_discovery,event_ts,wire_cost"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, logical_id, attempt, hop_index,
                         m, None, "blocked", 0, 0, 0, 0, None, 1, int(is_discovery), event_ts, 0),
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
                    "method,status_code,send_state,wire_sent,response_unknown,response_usable,cache_hit,shared_ref_req_key,"
                    "blocked_before_send,is_discovery,event_ts,wire_cost"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, params_digest, logical_id, attempt, hop_index,
                     m, None, "reserved", 0, 0, 0, 0, None, 0, int(is_discovery), event_ts, int(wire_cost)),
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
        response_usable: bool = True,
    ) -> dict[str, Any]:
        """R55: Monotonic state machine. Terminal states are immutable; conflicts are rejected & logged."""
        if cache_hit:
            next_state, wsent, wcost, r_unk, r_use = "cache-reuse", 0, 0, 0, 1
        elif not wire_sent:
            next_state, wsent, wcost, r_unk, r_use = "unknown-missing-history", 0, 0, 1, 0
        else:
            next_state = "finalized"
            wsent = 1
            wcost = 1
            r_unk = 1 if (response_unknown or status_code is None) else 0
            r_use = 1 if (response_usable and status_code is not None and 200 <= status_code < 300) else 0

        with self._file_lock():
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT send_state, status_code, wire_sent, wire_cost, arm, event_ts FROM requests WHERE req_key=?",
                    (req_key,),
                ).fetchone()
                if not row:
                    conn.execute("COMMIT")
                    return {"updated": False, "idempotent": False, "conflict": True, "reason": "REQ_KEY_NOT_FOUND"}
                cur_state, cur_status, cur_wsent, cur_wcost, cur_arm, cur_ts = row
                if cur_state != "reserved":
                    if (cur_state == next_state) and (cur_status == status_code) and (int(cur_wsent) == int(wsent)):
                        conn.execute("COMMIT")
                        return {"updated": False, "idempotent": True, "conflict": False, "sendState": cur_state}
                    conn.execute(
                        "INSERT INTO anomalies(kind, arm, detail, ts) VALUES(?,?,?,?)",
                        ("state-transition-conflict", cur_arm,
                         f"{req_key}: {cur_state}(status={cur_status},wire={cur_wsent}) -> {next_state}(status={status_code},wire={wsent})",
                         cur_ts),
                    )
                    conn.execute("COMMIT")
                    return {"updated": False, "idempotent": False, "conflict": True, "reason": "FINAL_STATE_IMMUTABLE"}
                conn.execute(
                    "UPDATE requests SET status_code=?, send_state=?, wire_sent=?, response_unknown=?, "
                    "response_usable=?, cache_hit=?, wire_cost=? WHERE req_key=?",
                    (status_code, next_state, wsent, r_unk, r_use, int(cache_hit), wcost, req_key),
                )
                conn.execute("COMMIT")
                return {"updated": True, "idempotent": False, "conflict": False, "sendState": next_state, "wireCost": wcost}
            except Exception:
                conn.execute("ROLLBACK")
                raise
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
        response_usable: bool = True,
        is_discovery: bool = True,
        wire_cost: int = 1,
        circuit_open: bool = False,
    ) -> dict[str, Any]:
        if cache_hit:
            ref = self.lookup_shared_cache(
                page_key=page_key, validity_bucket=validity_bucket,
                method=method, params_digest=params_digest, as_of_ts=event_ts,
            ) or ""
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
            self.finalize_request(
                res["reqKey"], status_code=status_code, wire_sent=wire_sent,
                cache_hit=False, response_usable=response_usable,
            )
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
        verifier: ReceiptVerifier | None = None,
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
        """R56: Fail-closed independent receipt verification. Caller booleans/lists are NOT trusted."""
        del online_verified, dual_domain_verified, fact_delta_verified, target_tids, identity_tier, identity_evidence_ref
        fid = str(fide_id or "").strip()
        tid_s = str(tid or "").strip()
        del_id = str(delivery_run_id or "").strip()
        snap_id = str(snapshot_id or "").strip()
        if not fid or not fid.isdigit() or fid == "0":
            return {"accepted": False, "reason": "INVALID_OR_ZERO_FIDE_ID"}
        if not del_id:
            return {"accepted": False, "reason": "EMPTY_DELIVERY_RUN_ID"}
        if not snap_id or snap_id == self.start_snapshot_id:
            return {"accepted": False, "reason": "BASELINE_OR_EMPTY_SNAPSHOT"}
        if verifier is None:
            return {"accepted": False, "reason": "MISSING_INDEPENDENT_VERIFIER"}

        delivery = verifier.get_delivery(del_id)
        if not delivery:
            return {"accepted": False, "reason": "UNKNOWN_DELIVERY_RUN"}
        verified_targets = {str(t) for t in (delivery.get("targetTids") or [])}
        if tid_s not in verified_targets:
            return {"accepted": False, "reason": "CROSS_EVENT_BORROWED_RECEIPT"}
        if not (delivery.get("onlineVerified") and delivery.get("dualDomainVerified")):
            return {"accepted": False, "reason": "DELIVERY_NOT_ONLINE_OR_DUAL_VERIFIED"}
        if str(delivery.get("snapshotId") or "") != snap_id:
            return {"accepted": False, "reason": "SNAPSHOT_MISMATCH_VS_DELIVERY"}
        v_ing = str(delivery.get("ingestRunId") or "").strip()
        v_reb = str(delivery.get("rebuildRunId") or "").strip()
        v_dep = str(delivery.get("deployRunId") or "").strip()
        if not (v_ing and v_reb and v_dep):
            return {"accepted": False, "reason": "MISSING_CLOUD_RUN_IDS_IN_DELIVERY"}
        for label, supplied, expected in (
            ("ingest", ingest_run_id, v_ing),
            ("rebuild", rebuild_run_id, v_reb),
            ("deploy", deploy_run_id, v_dep),
        ):
            if supplied and str(supplied).strip() != expected:
                return {"accepted": False, "reason": f"CLOUD_RUN_ID_MISMATCH:{label}"}

        cg = canonical_group or self.canonical_group_map.get(tid_s) or f"tnr:{tid_s}"
        if (cg, fid) in self.baseline_pairs or (cg, fid) in verifier.baseline_facts:
            return {"accepted": False, "reason": "ALREADY_IN_BASELINE_SNAPSHOT"}

        fact_row = verifier.get_target_fact(snap_id, cg, fid)
        if not fact_row:
            return {"accepted": False, "reason": "FACT_DELTA_NOT_PRESENT_IN_SNAPSHOT"}
        v_tier = str(fact_row.get("identityTier") or "")
        v_ref = str(fact_row.get("identityEvidenceRef") or "").strip()
        if v_tier != "S":
            return {"accepted": False, "reason": "NON_S_IDENTITY_TIER"}
        if not v_ref:
            return {"accepted": False, "reason": "MISSING_IDENTITY_EVIDENCE_REF"}

        try:
            rcpt_dt = _parse_utc(received_ts)
        except ValueError:
            return {"accepted": False, "reason": "INVALID_RECEIVED_TS"}

        is_late = int(rcpt_dt > _parse_utc(self.observation_cutoff))
        with self._file_lock():
            conn = self._connect()
            try:
                obs_rows = conn.execute("SELECT event_ts FROM observations WHERE tid=?", (tid_s,)).fetchall()
                if not obs_rows:
                    return {"accepted": False, "reason": "NO_PRIOR_OBSERVATION"}
                obs_min_dt = min(_parse_utc(r[0]) for r in obs_rows)
                if rcpt_dt < obs_min_dt:
                    return {"accepted": False, "reason": "CAUSAL_VIOLATION_RECEIPT_BEFORE_OBSERVATION"}
                rkey = hashlib.sha256(f"{cg}|{fid}|{del_id}|{snap_id}".encode("utf-8")).hexdigest()
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO receipts("
                    "receipt_key,tid,canonical_group,fide_id,identity_tier,identity_evidence_ref,"
                    "delivery_run_id,target_tids_json,bundle_digest,ingest_run_id,rebuild_run_id,"
                    "deploy_run_id,snapshot_id,received_ts,is_late"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rkey, tid_s, cg, fid, v_tier, v_ref, del_id,
                     json.dumps(sorted(verified_targets)), delivery.get("bundleDigest") or bundle_digest,
                     v_ing, v_reb, v_dep, snap_id, rcpt_dt.isoformat(), is_late),
                )
                conn.execute("COMMIT")
                return {
                    "accepted": cur.rowcount > 0,
                    "reason": "ok" if cur.rowcount > 0 else "duplicate",
                    "isLate": bool(is_late),
                }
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
        """Explicit audited recovery clearing fail-stop state (R56)."""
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

    def compute_report(self, *, transport_log: TransportLog | None = None) -> dict[str, Any]:
        """Deterministic physical-send billing & canonical-order attribution (R55/R56)."""
        with self._file_lock():
            conn = self._connect()
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                req_rows = conn.execute(
                    "SELECT req_key, arm, window_id, page_key, validity_bucket, method, status_code, "
                    "send_state, wire_sent, response_unknown, response_usable, cache_hit, shared_ref_req_key, "
                    "blocked_before_send, is_discovery, event_ts, wire_cost "
                    "FROM requests ORDER BY event_ts ASC, window_id ASC, arm ASC, page_key ASC, method ASC, req_key ASC"
                ).fetchall()
                obs_rows = conn.execute(
                    "SELECT tid, canonical_group, arm, window_id, event_ts, category, eligible, source_name "
                    "FROM observations ORDER BY event_ts ASC, window_id ASC, arm ASC, tid ASC"
                ).fetchall()
                rcpt_rows = conn.execute(
                    "SELECT tid, canonical_group, fide_id, delivery_run_id, snapshot_id, received_ts, is_late "
                    "FROM receipts ORDER BY received_ts ASC, canonical_group ASC, fide_id ASC"
                ).fetchall()
                anom_rows = conn.execute("SELECT kind, arm, detail, ts FROM anomalies ORDER BY id ASC").fetchall()
            finally:
                conn.close()

        mon_avail = meta.get("monitoringAvailable") == "1"
        stopped_val = meta.get("stopped", "0")
        stop_reason_val = meta.get("stopReason", "")
        cutoff_dt = _parse_utc(meta.get("observationCutoff") or self.observation_cutoff)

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
                "unusableResponses": 0,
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
                "onTimeReceipts": 0,
                "lateReceipts": 0,
            }
            for a in ("control", "treatment")
        }

        # R55: Confirmed physical sends ONLY; unresolved ``reserved`` never inflates physicalSends!
        physical_sends = 0
        reserved_total = 0
        req_arm_map = {str(r[0]): str(r[1]) for r in req_rows}
        for _rk, arm, _wid, _pkey, _vbucket, _method, _scode, sstate, wsent, r_unk, r_use, ch, sref, blk, is_disc, _ts, wc in req_rows:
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
                reserved_total += int(wc)
                continue
            if wsent:
                st["wireRequests"] += int(wc)
                physical_sends += int(wc)
                if is_disc:
                    st["discoveryWireRequests"] += int(wc)
                if r_unk:
                    st["responseUnknownCount"] += 1
                if not r_use:
                    st["unusableResponses"] += 1

        # Canonical-order ownership independent of insertion/execution order (R55).
        obs_sorted = sorted(obs_rows, key=lambda r: (_parse_utc(r[4]), str(r[3]), str(r[2]), str(r[0])))
        ineligible_tids = {tid for tid, _cg, _a, _w, _ts, _cat, el, _src in obs_sorted if not el}
        group_owners: dict[str, str] = {}
        group_arms_seen: dict[str, set[str]] = {}
        tnr_owner: dict[str, str] = {}
        for tid, cg, arm, _wid, _ts, _cat, eligible, _src in obs_sorted:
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
        for tid, cg, fide_id, _del_id, _snap, rts, is_late_col in rcpt_rows:
            pair = (cg, fide_id)
            if pair in seen_receipt_pairs:
                continue
            seen_receipt_pairs.add(pair)
            owner = group_owners.get(cg) or tnr_owner.get(tid)
            if owner in arms:
                late_flag = bool(is_late_col) or (_parse_utc(rts) > cutoff_dt)
                if late_flag:
                    arms[owner]["lateReceipts"] += 1
                else:
                    arms[owner]["onTimeReceipts"] += 1
                    arms[owner]["verifiedParticipations"].add(pair)

        global_wire = sum(arms[a]["wireRequests"] for a in ("control", "treatment"))
        tx_count = len(transport_log.physical_sends) if transport_log is not None else None
        tx_diff = (physical_sends - tx_count) if tx_count is not None else None
        wire_balance_exact = (
            reserved_total == 0
            and global_wire == physical_sends == (arms["control"]["wireRequests"] + arms["treatment"]["wireRequests"])
            and (tx_count is None or tx_count == physical_sends)
        )

        misattr = sum(1 for k, _, _, _ in anom_rows if k == "confirmed-misattribution")
        shrinks = sum(1 for k, _, _, _ in anom_rows if k == "data-shrinkage")
        state_conflicts = sum(1 for k, _, _, _ in anom_rows if k == "state-transition-conflict")
        budget_over = (
            arms["control"]["wireRequests"] + arms["control"]["reservedUncertain"] > self.max_wire_per_arm
            or arms["treatment"]["wireRequests"] + arms["treatment"]["reservedUncertain"] > self.max_wire_per_arm
            or global_wire + reserved_total > self.max_wire_global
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
                "unusableResponses": st["unusableResponses"],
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
                "onTimeReceipts": st["onTimeReceipts"],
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
            "schemaVersion": 5,
            "experimentVersion": EXPERIMENT_VERSION,
            "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
            "startSnapshotId": self.start_snapshot_id,
            "globalWireRequests": global_wire,
            "physicalSends": physical_sends,
            "reservedUncertainTotal": reserved_total,
            "transportLogCount": tx_count,
            "transportDiffCount": tx_diff,
            "wireBalanceExact": wire_balance_exact,
            "stateTransitionConflicts": state_conflicts,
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


# --- R55/R57: Unified transport & executor ---

class ReplayTransport:
    """Offline transport backed strictly by retained EvidenceStore / local HTML snapshots."""

    def __init__(self, responses: dict[str, tuple[int, str]], *, transport_log: TransportLog | None = None):
        self.responses = responses
        self.transport_log = transport_log if transport_log is not None else TransportLog()
        self.calls: list[dict[str, Any]] = []

    def fetch(
        self,
        page_key: str,
        *,
        method: str = "GET",
        arm: str = "",
        window_id: str = "",
        validity_bucket: str = "",
        params_digest: str = "",
        event_ts: str = "",
        logical_id: str = "",
        attempt: int = 0,
        hop_index: int = 0,
    ) -> tuple[int | None, str | None]:
        if page_key not in self.responses:
            return None, None
        status_code, body = self.responses[page_key]
        body_bytes = (body or "").encode("utf-8")
        pid = hashlib.sha256(
            f"{arm}|{window_id}|{page_key}|{method}|{params_digest}|{event_ts}|{attempt}|{hop_index}|{len(self.calls)}".encode("utf-8")
        ).hexdigest()[:20]
        rec = {
            "physicalId": pid,
            "logicalId": logical_id or f"{window_id}:{page_key}",
            "arm": arm,
            "windowId": window_id,
            "pageKey": page_key,
            "validityBucket": validity_bucket,
            "method": method.upper(),
            "paramsDigest": params_digest,
            "eventTs": event_ts,
            "attempt": attempt,
            "hopIndex": hop_index,
            "statusCode": status_code,
            "bytes": len(body_bytes),
            "outcome": "ok" if (status_code is not None and 200 <= status_code < 300 and len(body_bytes) > 0) else ("empty-body" if status_code == 200 else f"http-{status_code}"),
            "responseSha256": hashlib.sha256(body_bytes).hexdigest(),
            "sharedRef": None,
        }
        self.calls.append(rec)
        self.transport_log.append(rec)
        return status_code, body


class ExperimentExecutor:
    """Unified execution path using official parsers & p2a_shadow_discovery.classify_candidate (R55/R57)."""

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
        self._response_cache: dict[str, str] = {}

    def _parse_and_record(self, *, page_key: str, html_body: str, arm: str, window_id: str, event_ts: str) -> int:
        import crawl_player_events as cpe
        import p2a_shadow_discovery as shadow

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
        return found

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
        attempt: int = 0,
        hop_index: int = 0,
    ) -> dict[str, Any]:
        # R55: Causal pre-send cache check (ONLY prior finalized usable 2xx responses).
        if allow_shared_cache:
            cached_ref = self.ledger.lookup_shared_cache(
                page_key=page_key, validity_bucket=validity_bucket,
                method=method, params_digest=params_digest, as_of_ts=event_ts,
            )
            if cached_ref and cached_ref in self._response_cache:
                self.ledger.record_cache_reuse(
                    batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
                    validity_bucket=validity_bucket, event_ts=event_ts, shared_ref_req_key=cached_ref,
                    method=method, params_digest=params_digest,
                )
                # R55: Every authorized observing arm parses the cached evidence!
                found = self._parse_and_record(
                    page_key=page_key, html_body=self._response_cache[cached_ref],
                    arm=arm, window_id=window_id, event_ts=event_ts,
                )
                return {"status": "cache-reuse", "sharedRefReqKey": cached_ref, "found": found}

        auth = self.ledger.reserve_request(
            batch_id=batch_id, arm=arm, window_id=window_id, page_key=page_key,
            validity_bucket=validity_bucket, event_ts=event_ts, method=method,
            params_digest=params_digest, attempt=attempt, hop_index=hop_index,
        )
        if not auth.get("authorized"):
            return {"status": "blocked", "reason": auth.get("reason"), "found": 0}

        before_calls = len(self.transport.calls)
        status_code, html_body = self.transport.fetch(
            page_key, method=method, arm=arm, window_id=window_id,
            validity_bucket=validity_bucket, params_digest=params_digest,
            event_ts=event_ts, attempt=attempt, hop_index=hop_index,
        )
        wire_sent = len(self.transport.calls) > before_calls
        usable = bool(status_code is not None and 200 <= status_code < 300 and html_body is not None and len(html_body) > 0)
        self.ledger.finalize_request(
            auth["reqKey"], status_code=status_code, wire_sent=wire_sent,
            cache_hit=False, response_usable=usable,
        )
        if status_code is None or html_body is None:
            self.missing_history.append(page_key)
            return {"status": "unknown-missing-history", "found": 0}
        if not (200 <= status_code < 300):
            return {"status": f"http-{status_code}", "found": 0}
        if len(html_body) == 0:
            return {"status": "empty-body", "found": 0}

        self._response_cache[auth["reqKey"]] = html_body
        found = self._parse_and_record(
            page_key=page_key, html_body=html_body,
            arm=arm, window_id=window_id, event_ts=event_ts,
        )
        return {"status": "ok", "found": found}

    def run_scheduled_batch(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Execute scheduled windows in canonical chronological order (R55 invariance)."""
        ordered = sorted(
            items,
            key=lambda x: (
                _parse_utc(x["event_ts"]),
                str(x.get("window_id") or ""),
                str(x.get("arm") or ""),
                str(x.get("page_key") or ""),
                int(x.get("attempt") or 0),
                int(x.get("hop_index") or 0),
            ),
        )
        return [self.run_window(**item) for item in ordered]


def run_isolated_verify() -> dict[str, Any]:
    """Run full R55/R56/R57 zero-network isolated verification suite."""
    with network_block_guard() as net_stats:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            # --- 1. R55: Double-send, order-invariant cache reuse, reserved, monotonic finalize ---
            tl_dup = TransportLog()
            l_dup = PersistentExperimentLedger(root / "dup_send.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            l_dup.record_request(batch_id="b1", arm="control", window_id="w1", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00", method="GET", status_code=200)
            l_dup.record_request(batch_id="b1", arm="treatment", window_id="w2", page_key="dir:fed-chn", validity_bucket="d00", event_ts="2027-01-01T01:00:00+00:00", method="GET", status_code=200)
            r_dup = l_dup.compute_report()
            assert r_dup["globalWireRequests"] == 2 and r_dup["physicalSends"] == 2 and r_dup["wireBalanceExact"], "R55_DOUBLE_SEND_FAILED"

            # Order invariance (forward vs reverse vs random) with REAL observation parsing on cache reuse!
            sample_dir_html = '<html><body><a href="tnr910001.aspx">2026 China Open A</a><a href="tnr910002.aspx">2026 China Open B</a></body></html>'
            items = [
                {"batch_id": "b1", "window_id": "w1", "arm": "control", "page_key": "dir:fed-chn", "validity_bucket": "d00", "event_ts": "2027-01-01T00:00:00+00:00"},
                {"batch_id": "b1", "window_id": "w2", "arm": "treatment", "page_key": "dir:fed-chn", "validity_bucket": "d00", "event_ts": "2027-01-01T01:00:00+00:00"},
            ]
            perm_reports = []
            for idx, order in enumerate([items, list(reversed(items))]):
                tl = TransportLog()
                led = PersistentExperimentLedger(root / f"perm_{idx}.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
                tx = ReplayTransport({"dir:fed-chn": (200, sample_dir_html)}, transport_log=tl)
                ex = ExperimentExecutor(led, tx)
                ex.run_scheduled_batch(order)
                rep = led.compute_report(transport_log=tl)
                assert rep["wireBalanceExact"] and rep["transportLogCount"] == 1
                assert rep["control"]["newValidGroups"] == 2 and rep["treatment"]["newValidGroups"] == 0
                assert rep["control"]["sharedGroups"] == 2 and rep["treatment"]["sharedGroups"] == 2
                perm_reports.append((rep["control"]["newValidGroups"], rep["treatment"]["newValidGroups"], rep["control"]["sharedGroups"], rep["globalWireRequests"]))
            assert perm_reports[0] == perm_reports[1], "R55_ORDER_INVARIANCE_FAILED"

            # Unresolved reserved MUST NOT count as physicalSends and MUST set wireBalanceExact=False
            l_res = PersistentExperimentLedger(root / "reserved.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            l_res.reserve_request(batch_id="b1", arm="control", window_id="w1", page_key="p1", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00")
            r_res = l_res.compute_report()
            assert r_res["physicalSends"] == 0 and r_res["reservedUncertainTotal"] == 1 and r_res["wireBalanceExact"] is False, "R55_RESERVED_ACCOUNTING_FAILED"

            # Monotonic finalize: finalized 200 cannot be overwritten by unsent
            l_mono = PersistentExperimentLedger(root / "mono.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            auth_m = l_mono.reserve_request(batch_id="b1", arm="control", window_id="w1", page_key="p1", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00")
            f1 = l_mono.finalize_request(auth_m["reqKey"], status_code=200, wire_sent=True)
            f2 = l_mono.finalize_request(auth_m["reqKey"], status_code=200, wire_sent=True)
            f3 = l_mono.finalize_request(auth_m["reqKey"], status_code=None, wire_sent=False)
            assert f1["updated"] is True and f2["idempotent"] is True and f3["conflict"] is True
            r_mono = l_mono.compute_report()
            assert r_mono["physicalSends"] == 1 and r_mono["stateTransitionConflicts"] == 1, "R55_MONOTONIC_FINALIZE_FAILED"

            # 200 empty body charges 1 but is NOT cacheable!
            tl_empty = TransportLog()
            l_empty = PersistentExperimentLedger(root / "empty200.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            tx_empty = ReplayTransport({"pgn:1560576": (200, "")}, transport_log=tl_empty)
            ex_empty = ExperimentExecutor(l_empty, tx_empty)
            e1 = ex_empty.run_window(batch_id="b1", window_id="w1", arm="control", page_key="pgn:1560576", validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00")
            e2 = ex_empty.run_window(batch_id="b1", window_id="w2", arm="treatment", page_key="pgn:1560576", validity_bucket="d00", event_ts="2027-01-01T01:00:00+00:00")
            assert e1["status"] == "empty-body" and e2["status"] == "empty-body" and l_empty.compute_report(transport_log=tl_empty)["physicalSends"] == 2

            # --- 2. R56: Forged full-field receipt rejected + persisted baseline_pairs survives restart ---
            verifier = ReceiptVerifier(
                deliveries={
                    "20261231-120742-9844a958": {
                        "targetTids": ["1554627"],
                        "snapshotId": "20261231T041334Z-98bf2d8d",
                        "ingestRunId": "ing-real",
                        "rebuildRunId": "reb-real",
                        "deployRunId": "dep-real",
                        "onlineVerified": True,
                        "dualDomainVerified": True,
                    },
                    "run-good-1": {
                        "targetTids": ["900099"],
                        "snapshotId": "snap-new-1",
                        "ingestRunId": "ing-1",
                        "rebuildRunId": "reb-1",
                        "deployRunId": "dep-1",
                        "onlineVerified": True,
                        "dualDomainVerified": True,
                    },
                },
                baseline_facts={("tnr:900099", "6003737")},
                target_facts={
                    "snap-new-1": {
                        ("tnr:900099", "6003737"): {"identityTier": "S", "identityEvidenceRef": "verified-ref"},
                        ("tnr:900099", "6003738"): {"identityTier": "S", "identityEvidenceRef": "verified-ref-2"},
                    },
                },
            )
            rcpt_db = root / "rcpt.sqlite"
            l_rcpt = PersistentExperimentLedger(
                rcpt_db, max_wire_per_arm=5, max_wire_global=10,
                start_snapshot_id="snap-base", baseline_pairs={("tnr:900099", "6003737")},
                observation_cutoff="2026-12-31T06:00:00+00:00",
            )
            l_rcpt.record_observation(tid="900002", arm="treatment", window_id="w1", event_ts="2026-12-31T04:00:00+00:00", category="other", source_name="test")
            l_rcpt.record_observation(tid="900099", arm="treatment", window_id="w1", event_ts="2026-12-31T04:00:00+00:00", category="other", source_name="test")
            forged = l_rcpt.record_verified_receipt(
                tid="900002", fide_id="6003737", delivery_run_id="20261231-120742-9844a958",
                snapshot_id="20261231T041334Z-98bf2d8d", received_ts="2026-12-31T05:00:00+00:00",
                verifier=verifier, identity_tier="S", identity_evidence_ref="fake-ref",
                target_tids=["900002"], ingest_run_id="fake-1", rebuild_run_id="fake-2", deploy_run_id="fake-3",
                online_verified=True, dual_domain_verified=True, fact_delta_verified=True,
            )
            assert forged["accepted"] is False and forged["reason"] == "CROSS_EVENT_BORROWED_RECEIPT", f"R56_FORGED_ACCEPTED: {forged}"

            # Restart WITHOUT passing baseline_pairs -> MUST still reject baseline pair!
            l_rcpt_restart = PersistentExperimentLedger(
                rcpt_db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-base",
            )
            base_after_restart = l_rcpt_restart.record_verified_receipt(
                tid="900099", fide_id="6003737", delivery_run_id="run-good-1",
                snapshot_id="snap-new-1", received_ts="2026-12-31T05:00:00+00:00",
                verifier=verifier,
            )
            assert base_after_restart["accepted"] is False and base_after_restart["reason"] == "ALREADY_IN_BASELINE_SNAPSHOT", f"R56_BASELINE_LOST: {base_after_restart}"

            # Valid new S receipt on-time (<= cutoff) vs late (> cutoff)
            good_ontime = l_rcpt_restart.record_verified_receipt(
                tid="900099", fide_id="6003738", delivery_run_id="run-good-1",
                snapshot_id="snap-new-1", received_ts="2026-12-31T05:30:00+00:00",
                verifier=verifier,
            )
            assert good_ontime["accepted"] is True and good_ontime["isLate"] is False
            r_rcpt = l_rcpt_restart.compute_report()
            assert r_rcpt["treatment"]["onTimeReceipts"] == 1 and r_rcpt["treatment"]["lateReceipts"] == 0

            # Deleting meta.knownTids -> ExperimentConfigDriftError
            c = sqlite3.connect(str(rcpt_db))
            c.execute("DELETE FROM meta WHERE key='knownTids'")
            c.commit(); c.close()
            drift_raised = False
            try:
                PersistentExperimentLedger(rcpt_db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-base")
            except ExperimentConfigDriftError:
                drift_raised = True
            assert drift_raised, "R56_DRIFT_NOT_RAISED"

            # --- 3. R57: Unified dual-path historical timeline replay ---
            unified_replay: dict[str, Any] = {"available": False}
            try:
                import p2a_shadow_discovery as shadow
                from evidence_store import EvidenceStore
                from source_policy import local_state_root
                from sync_static_pgn import decode_response

                priv = local_state_root()
                ev_dir = priv / "evidence-store"
                tel_db = priv / "telemetry/telemetry.sqlite"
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

                    ev_conn = sqlite3.connect(f"file:{ev_dir / 'index.sqlite'}?mode=ro", uri=True)
                    by_sha = {r[0]: r[1] for r in ev_conn.execute("SELECT sha256, raw_bytes FROM records").fetchall()}
                    # R57: EXACT filter page_kind='search-result' split into frozen (<04:00Z) vs afternoon (>=04:00Z)
                    sr_rows = ev_conn.execute(
                        "SELECT target_id, fetched_at, run_id, sha256, raw_bytes FROM records "
                        "WHERE source_type='chess-results-player-search' AND page_kind='search-result' "
                        "ORDER BY fetched_at ASC"
                    ).fetchall()
                    ev_conn.close()

                    tel_by_run: dict[str, int] = {}
                    if tel_db.is_file():
                        tcon = sqlite3.connect(f"file:{tel_db}?mode=ro", uri=True)
                        for rid, cnt in tcon.execute("SELECT run_id, COUNT(*) FROM http_requests WHERE cache_hit=0 AND run_id IS NOT NULL GROUP BY run_id").fetchall():
                            tel_by_run[str(rid)] = int(cnt)
                        tcon.close()

                    frozen_sr = [r for r in sr_rows if str(r[1]) < "2027-01-01T04:00:00"]
                    afternoon_sr = [r for r in sr_rows if str(r[1]) >= "2027-01-01T04:00:00"]
                    frozen_runs = sorted({str(r[2]) for r in frozen_sr if r[2]})
                    frozen_pages_with_tel = sum(1 for r in frozen_sr if tel_by_run.get(str(r[2]), 0) > 0)
                    frozen_verified_sends = sum(tel_by_run.get(rid, 0) for rid in frozen_runs)
                    frozen_pages_missing_tel = len(frozen_sr) - frozen_pages_with_tel
                    aft_runs = sorted({str(r[2]) for r in afternoon_sr if r[2]})
                    aft_verified_sends = sum(tel_by_run.get(rid, 0) for rid in aft_runs)

                    # Build unified response store (6 frozen batch + 191 frozen single-player + 25 afternoon)
                    responses: dict[str, tuple[int, str]] = {}
                    for _lbl, src_name, sha, _desc in shadow.FROZEN_SOURCES:
                        if sha in by_sha:
                            responses[f"batch:{src_name}"] = (200, decode_response(es.read_blob(sha, by_sha[sha])))
                    for tid, _fat, _rid, sha, rlen in sr_rows:
                        responses[f"player:{tid}"] = (200, decode_response(es.read_blob(sha, rlen)))

                    # Unified ledger driven by rotating schedule (frozen morning baseline ONLY; afternoon 12:00 separated!)
                    schedule = build_rotating_schedule(days=2, plan="A")
                    u_tl = TransportLog(root / "unified-transport.jsonl")
                    u_led = PersistentExperimentLedger(
                        root / "unified.sqlite",
                        max_wire_per_arm=max(500, len(sr_rows) + 50),
                        max_wire_global=max(1000, len(sr_rows) * 2 + 100),
                        start_snapshot_id="20261231T231243Z-b7bcf1f9",
                        known_tids=known_tids,
                        quarantined_tids=quar_tids,
                        in_pool_tids=in_pool_tids,
                        schedule=schedule,
                    )
                    u_tx = ReplayTransport(responses, transport_log=u_tl)
                    u_ex = ExperimentExecutor(u_led, u_tx, public_events=pub_events)

                    # Execute control (191 frozen single-player) and treatment (6 frozen batch) on ONE timeline
                    batch_items: list[dict[str, Any]] = []
                    non_empty = 0
                    empty = 0
                    total_rows = 0
                    for idx, (tid, fat, _rid, _sha, _rlen) in enumerate(frozen_sr):
                        batch_items.append({
                            "batch_id": "r57-unified",
                            "window_id": f"c-p-{idx:03d}",
                            "arm": "control",
                            "page_key": f"player:{tid}",
                            "validity_bucket": "frozen-morning",
                            "event_ts": str(fat),
                        })
                    for idx, (_lbl, src_name, _sha, _desc) in enumerate(shadow.FROZEN_SOURCES):
                        if f"batch:{src_name}" in responses:
                            batch_items.append({
                                "batch_id": "r57-unified",
                                "window_id": f"t-b-{idx:02d}",
                                "arm": "treatment",
                                "page_key": f"batch:{src_name}",
                                "validity_bucket": "frozen-morning",
                                "event_ts": f"2026-12-30T12:{idx:02d}:00+00:00",
                            })

                    results = u_ex.run_scheduled_batch(batch_items)
                    for item, res in zip(
                        sorted(batch_items, key=lambda x: (_parse_utc(x["event_ts"]), str(x["window_id"]), str(x["arm"]), str(x["page_key"]))),
                        results,
                    ):
                        if item["arm"] == "control":
                            if res["found"] > 0:
                                non_empty += 1
                                total_rows += res["found"]
                            else:
                                empty += 1

                    # Separate afternoon 12:00 window (25 pages, 50 verified HTTP sends)
                    aft_tl = TransportLog(root / "aft1200-transport.jsonl")
                    aft_led = PersistentExperimentLedger(
                        root / "aft1200.sqlite", max_wire_per_arm=100, max_wire_global=200,
                        start_snapshot_id="20270101T013302Z-009e9cb7",
                        known_tids=known_tids, quarantined_tids=quar_tids, in_pool_tids=in_pool_tids,
                    )
                    aft_ex = ExperimentExecutor(aft_led, ReplayTransport(responses, transport_log=aft_tl), public_events=pub_events)
                    aft_items = [
                        {
                            "batch_id": "r57-afternoon-1200",
                            "window_id": f"c-aft-{idx:02d}",
                            "arm": "control",
                            "page_key": f"player:{tid}",
                            "validity_bucket": "afternoon-1200",
                            "event_ts": str(fat),
                        }
                        for idx, (tid, fat, _rid, _sha, _rlen) in enumerate(afternoon_sr)
                    ]
                    aft_ex.run_scheduled_batch(aft_items)
                    aft_rep = aft_led.compute_report(transport_log=aft_tl)

                    # Real 1573053 end-to-end receipt chain verification through ReceiptVerifier (0 fact delta)
                    real_verifier = ReceiptVerifier.from_local_outbox(
                        priv, dual_domain_verified_snapshots={"20270101T013302Z-009e9cb7", "20270101T064303Z-2d158869"}
                    )
                    d1573 = real_verifier.get_delivery("20270101-090801-410be843")
                    u_led.record_observation(
                        tid="1573053", arm="treatment", window_id="real-obs-1573053",
                        event_ts="2027-01-01T01:08:01+00:00", category="other", source_name="real-outbox",
                    )
                    r1573_check = u_led.record_verified_receipt(
                        tid="1573053", fide_id="574000001", delivery_run_id="20270101-090801-410be843",
                        snapshot_id="20270101T013302Z-009e9cb7", received_ts="2027-01-01T02:16:18+00:00",
                        verifier=real_verifier,
                    )
                    u_rep = u_led.compute_report(transport_log=u_tl)
                    unified_replay = {
                        "available": True,
                        "denominatorNote": (
                            "ReplayTransport counts 1 HTML artifact per single-player page (191 frozen + 25 afternoon). "
                            "Actual HTTP sends from telemetry.sqlite are 302 verified across 151 frozen pages "
                            "(40 missing telemetry) + 50 across 25 afternoon pages. Do NOT equate artifact count with wire sends."
                        ),
                        "frozenSearchResultPages": len(frozen_sr),
                        "frozenNonEmptyPages": non_empty,
                        "frozenEmptyPages": empty,
                        "frozenRowsFound": total_rows,
                        "frozenPagesWithTelemetry": frozen_pages_with_tel,
                        "frozenVerifiedHttpSends": frozen_verified_sends,
                        "frozenPagesMissingTelemetry": frozen_pages_missing_tel,
                        "afternoon1200Pages": len(afternoon_sr),
                        "afternoon1200VerifiedHttpSends": aft_verified_sends,
                        "afternoon1200NewValidTNRs": aft_rep["control"]["newValidTNRs"],
                        "afternoon1200WireBalanceExact": aft_rep["wireBalanceExact"],
                        "unifiedFrozenReport": u_rep,
                        "real1573053Delivery": d1573,
                        "real1573053FactDeltaCheck": r1573_check,
                        "transportLogEntries": len(u_tl.physical_sends),
                        "wireBalanceExact": u_rep["wireBalanceExact"],
                    }
            except Exception as exc:  # noqa: BLE001
                unified_replay = {"available": False, "error": f"{type(exc).__name__}: {exc}"}

            # Network guard check
            guard_caught = False
            try:
                urllib.request.urlopen("https://chess-results.com/")
            except NetworkBlockedError:
                guard_caught = True
            assert guard_caught

            return {
                "schemaVersion": 5,
                "experimentVersion": EXPERIMENT_VERSION,
                "mode": "isolated-verify",
                "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
                "networkRequests": 0,
                "productionWrites": 0,
                "networkGuardBlockedProbes": net_stats["blockedConnections"],
                "r55DoubleSendCharges2": True,
                "r55OrderInvariantCacheReuseWithObs": True,
                "r55ReservedUncertainNotCountedAsSent": True,
                "r55MonotonicFinalizeRejectsOverwrite": True,
                "r55Empty200NotCached": True,
                "r56FullFieldForgedReceiptRejected": True,
                "r56BaselinePairsPersistAcrossRestart": True,
                "r56OnTimeVsLateDistinguished": True,
                "r56ConfigDriftRaisesOnMissingMeta": True,
                "r57UnifiedTimelineReplay": unified_replay,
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
                    "message": "P2A-2 live experiment is NOT authorized until R51-R58 review passes.",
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
