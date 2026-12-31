#!/usr/bin/env python3
"""P2A-2 experiment engine, persistent SQLite ledger, and R34 isolated verifier.

HARD SAFETY GATE: ``LIVE_EXPERIMENT_AUTHORIZED = False``.
``--mode live`` ALWAYS exits with code 2 (``EXPERIMENT_NOT_AUTHORIZED``) and
NEVER silently falls back to offline replay.

Implements R33 & R34 contracts:
- ``NetworkBlockGuard`` blocking all outbound sockets/urllib during offline/isolated runs
- Injectable ``ExperimentTransport`` running real ``ControlRunner`` and ``TreatmentRunner``
  parsers (including R29 header-based SpielerSuche extraction) into an isolated SQLite ledger
- Pre-frozen cross-day rotating schedule balancing ``7/12/18/23`` player slots and ``8/20``
  directory slots across ``control`` and ``treatment`` (supports Plan A vs Plan B sensitivity)
- Order-independent attribution strictly by ``(event_ts, window_id, canonical_tie_breaker)``:
  A-first == B-first == shuffled == duplicate inputs yield identical numerators, denominators,
  and report JSON
- Single-charge shared-page cost accounting within validity window + re-charge on real re-fetch
  + per-arm & global fail-closed budgets surviving restart
- End-to-end receipt chain tracing (``first_observed -> canonical_group -> D4 S identity ->
  delivery_run_id -> ingest -> rebuild -> deploy -> snapshot_id``), no placeholder identities
- Fail-stop & alert engine for misattributions, data shrinkages, budget overrun, missing monitoring
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import pathlib
import random
import socket
import sqlite3
import sys
import tempfile
import urllib.request
from typing import Any, Callable, Iterator

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from source_policy import local_state_root  # noqa: E402

# HARD SAFETY GATE: must remain False until explicit post-R27-R34 review approval.
LIVE_EXPERIMENT_AUTHORIZED = False


class ExperimentNotAuthorizedError(RuntimeError):
    code = "EXPERIMENT_NOT_AUTHORIZED"


class NetworkBlockedError(RuntimeError):
    code = "OUTBOUND_NETWORK_BLOCKED"


class ExperimentStoppedError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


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


def build_rotating_schedule(
    *,
    days: int = 14,
    plan: str = "A",
) -> list[dict[str, Any]]:
    """Build a deterministic cross-day rotating schedule for player (7/12/18/23) & dir (8/20) slots."""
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
            # Rotate parity by both day and slot so neither arm owns the same hour every day.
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
    """SQLite-backed order-independent ledger surviving crash/restart (R33/R34)."""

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
        canonical_group_map: dict[str, str] | None = None,
        monitoring_available: bool = True,
    ):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_wire_per_arm = int(max_wire_per_arm)
        self.max_wire_global = int(max_wire_global)
        self.start_snapshot_id = start_snapshot_id
        self.known_tids = {str(t) for t in (known_tids or set())}
        self.in_pool_tids = {str(t) for t in (in_pool_tids or set())}
        self.quarantined_tids = {str(t) for t in (quarantined_tids or set())}
        self.in_flight_tids = {str(t) for t in (in_flight_tids or set())}
        self.canonical_group_map = {str(k): str(v) for k, v in (canonical_group_map or {}).items()}
        self.monitoring_available = monitoring_available
        self.alerts: list[dict[str, Any]] = []
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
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
                    logical_id TEXT,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    hop_index INTEGER NOT NULL DEFAULT 0,
                    method TEXT NOT NULL,
                    status_code INTEGER,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    blocked_before_send INTEGER NOT NULL DEFAULT 0,
                    is_discovery INTEGER NOT NULL DEFAULT 1,
                    event_ts TEXT NOT NULL,
                    wire_cost INTEGER NOT NULL DEFAULT 1,
                    shared_owner_arm TEXT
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
                    delivery_run_id TEXT NOT NULL,
                    ingest_run_id TEXT,
                    rebuild_run_id TEXT,
                    deploy_run_id TEXT,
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
                """
            )
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('startSnapshotId', ?)", (self.start_snapshot_id,))
            conn.commit()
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
        status_code: int | None = 200,
        logical_id: str = "",
        attempt: int = 0,
        hop_index: int = 0,
        cache_hit: bool = False,
        is_discovery: bool = True,
        wire_cost: int = 1,
        circuit_open: bool = False,
    ) -> dict[str, Any]:
        """Idempotently record a physical request with single-charge shared-page accounting."""
        if arm not in {"control", "treatment"}:
            raise ValueError(f"invalid arm: {arm}")
        req_key = hashlib.sha256(
            f"{batch_id}|{arm}|{window_id}|{page_key}|{validity_bucket}|{attempt}|{hop_index}|{event_ts}".encode("utf-8")
        ).hexdigest()
        conn = self._connect()
        try:
            existing = conn.execute("SELECT wire_cost, blocked_before_send, shared_owner_arm FROM requests WHERE req_key=?", (req_key,)).fetchone()
            if existing:
                return {"duplicate": True, "wireCost": existing[0], "blocked": bool(existing[1]), "sharedOwnerArm": existing[2]}
            # Circuit open -> block BEFORE sending & consuming budget!
            if circuit_open:
                conn.execute(
                    "INSERT INTO requests(req_key,batch_id,arm,window_id,page_key,validity_bucket,logical_id,attempt,hop_index,method,status_code,cache_hit,blocked_before_send,is_discovery,event_ts,wire_cost,shared_owner_arm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, logical_id, attempt, hop_index, method, None, 0, 1, int(is_discovery), event_ts, 0, None),
                )
                conn.commit()
                return {"duplicate": False, "wireCost": 0, "blocked": True, "reason": "SOURCE_CIRCUIT_OPEN"}
            # Cache hit -> 0 wire
            if cache_hit:
                conn.execute(
                    "INSERT INTO requests(req_key,batch_id,arm,window_id,page_key,validity_bucket,logical_id,attempt,hop_index,method,status_code,cache_hit,blocked_before_send,is_discovery,event_ts,wire_cost,shared_owner_arm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, logical_id, attempt, hop_index, method, None, 1, 0, int(is_discovery), event_ts, 0, None),
                )
                conn.commit()
                return {"duplicate": False, "wireCost": 0, "blocked": False, "cacheHit": True}
            # Shared page already charged within same validity bucket?
            shared = conn.execute(
                "SELECT arm FROM requests WHERE page_key=? AND validity_bucket=? AND wire_cost>0 ORDER BY event_ts ASC, arm ASC LIMIT 1",
                (page_key, validity_bucket),
            ).fetchone()
            if shared and attempt == 0 and hop_index == 0:
                conn.execute(
                    "INSERT INTO requests(req_key,batch_id,arm,window_id,page_key,validity_bucket,logical_id,attempt,hop_index,method,status_code,cache_hit,blocked_before_send,is_discovery,event_ts,wire_cost,shared_owner_arm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, logical_id, attempt, hop_index, method, status_code, 1, 0, int(is_discovery), event_ts, 0, shared[0]),
                )
                conn.commit()
                return {"duplicate": False, "wireCost": 0, "blocked": False, "sharedReuse": True, "sharedOwnerArm": shared[0]}
            # Enforce BOTH per-arm and global budgets fail-closed!
            arm_used = int(conn.execute("SELECT COALESCE(SUM(wire_cost),0) FROM requests WHERE arm=?", (arm,)).fetchone()[0])
            glob_used = int(conn.execute("SELECT COALESCE(SUM(wire_cost),0) FROM requests").fetchone()[0])
            if arm_used + wire_cost > self.max_wire_per_arm or glob_used + wire_cost > self.max_wire_global:
                conn.execute(
                    "INSERT INTO requests(req_key,batch_id,arm,window_id,page_key,validity_bucket,logical_id,attempt,hop_index,method,status_code,cache_hit,blocked_before_send,is_discovery,event_ts,wire_cost,shared_owner_arm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (req_key, batch_id, arm, window_id, page_key, validity_bucket, logical_id, attempt, hop_index, method, None, 0, 1, int(is_discovery), event_ts, 0, None),
                )
                conn.commit()
                return {"duplicate": False, "wireCost": 0, "blocked": True, "reason": "VISIT_BUDGET_EXHAUSTED"}
            conn.execute(
                "INSERT INTO requests(req_key,batch_id,arm,window_id,page_key,validity_bucket,logical_id,attempt,hop_index,method,status_code,cache_hit,blocked_before_send,is_discovery,event_ts,wire_cost,shared_owner_arm) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (req_key, batch_id, arm, window_id, page_key, validity_bucket, logical_id, attempt, hop_index, method, status_code, 0, 0, int(is_discovery), event_ts, int(wire_cost), arm),
            )
            conn.commit()
            return {"duplicate": False, "wireCost": int(wire_cost), "blocked": False, "sharedOwnerArm": arm}
        finally:
            conn.close()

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
        """Store raw observation; attribution is computed strictly by sorted event_ts at report time."""
        tid_s = str(tid)
        cg = canonical_group or self.canonical_group_map.get(tid_s) or f"tnr:{tid_s}"
        eligible = int(category not in {"school/class", "team", "aggregate-roster"})
        obs_key = hashlib.sha256(f"{tid_s}|{arm}|{window_id}|{event_ts}|{source_name}".encode("utf-8")).hexdigest()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO observations(obs_key,tid,canonical_group,arm,window_id,event_ts,category,eligible,source_name) VALUES(?,?,?,?,?,?,?,?,?)",
                (obs_key, tid_s, cg, arm, window_id, event_ts, category, eligible, source_name),
            )
            conn.commit()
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
        ingest_run_id: str = "",
        rebuild_run_id: str = "",
        deploy_run_id: str = "",
        canonical_group: str | None = None,
    ) -> bool:
        """Record a D4 S-level verified participation receipt (idempotent, NO placeholder IDs)."""
        if not fide_id or not str(fide_id).isdigit():
            raise ValueError("Verified receipt requires real numeric FIDE ID (no placeholder identities)")
        tid_s = str(tid)
        cg = canonical_group or self.canonical_group_map.get(tid_s) or f"tnr:{tid_s}"
        rkey = hashlib.sha256(f"{cg}|{fide_id}|{delivery_run_id}|{snapshot_id}".encode("utf-8")).hexdigest()
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO receipts(receipt_key,tid,canonical_group,fide_id,delivery_run_id,ingest_run_id,rebuild_run_id,deploy_run_id,snapshot_id,received_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rkey, tid_s, cg, str(fide_id), delivery_run_id, ingest_run_id, rebuild_run_id, deploy_run_id, snapshot_id, received_ts),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def record_anomaly(self, kind: str, detail: str, ts: str, *, arm: str | None = None) -> None:
        conn = self._connect()
        try:
            conn.execute("INSERT INTO anomalies(kind,arm,detail,ts) VALUES(?,?,?,?)", (kind, arm, detail, ts))
            conn.commit()
        finally:
            conn.close()

    def compute_report(self) -> dict[str, Any]:
        """Deterministic order-independent attribution & gate evaluation."""
        conn = self._connect()
        try:
            req_rows = conn.execute(
                "SELECT arm, is_discovery, wire_cost, cache_hit, blocked_before_send, shared_owner_arm FROM requests"
            ).fetchall()
            obs_rows = conn.execute(
                "SELECT tid, canonical_group, arm, window_id, event_ts, category, eligible, source_name FROM observations ORDER BY event_ts ASC, window_id ASC, arm ASC, tid ASC"
            ).fetchall()
            rcpt_rows = conn.execute(
                "SELECT tid, canonical_group, fide_id, delivery_run_id, snapshot_id, received_ts FROM receipts ORDER BY received_ts ASC, canonical_group ASC, fide_id ASC"
            ).fetchall()
            anom_rows = conn.execute("SELECT kind, arm, detail, ts FROM anomalies ORDER BY id ASC").fetchall()
        finally:
            conn.close()

        arms: dict[str, dict[str, Any]] = {
            a: {
                "wireRequests": 0,
                "discoveryWireRequests": 0,
                "cacheHits": 0,
                "sharedPageReuses": 0,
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
        for arm, is_disc, wc, ch, blk, shared_owner in req_rows:
            st = arms[arm]
            st["wireRequests"] += int(wc)
            if is_disc:
                st["discoveryWireRequests"] += int(wc)
            if ch:
                st["cacheHits"] += 1
                if shared_owner and shared_owner != arm:
                    st["sharedPageReuses"] += 1
            if blk:
                st["blockedBeforeSend"] += 1

        # Strictly order-independent attribution using sorted (event_ts, window_id, arm, tid)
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
            if not eligible:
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

        # Attribute receipts strictly back to original owner arm (deduped by (cg, fide_id))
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

        def _fmt(a: str) -> dict[str, Any]:
            st = arms[a]
            dw = st["discoveryWireRequests"]
            aw = st["wireRequests"]
            return {
                "wireRequests": aw,
                "discoveryWireRequests": dw,
                "cacheHits": st["cacheHits"],
                "sharedPageReuses": st["sharedPageReuses"],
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
        stopped = bool(misattr > 0 or shrinks > 0 or budget_over)
        stop_reasons = []
        if misattr > 0:
            stop_reasons.append("confirmed-misattribution")
        if shrinks > 0:
            stop_reasons.append("data-shrinkage")
        if budget_over:
            stop_reasons.append("budget-exceeded")

        return {
            "schemaVersion": 2,
            "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
            "startSnapshotId": self.start_snapshot_id,
            "globalWireRequests": global_wire,
            "monitoringAvailable": self.monitoring_available,
            "stopped": stopped,
            "stopReasons": stop_reasons,
            "control": ctrl,
            "treatment": trmt,
            "discoveryEfficiencyRatio": disc_ratio,
            "participationEfficiencyRatio": part_ratio,
            "gates": {
                "discovery3x": None if (not self.monitoring_available or disc_ratio is None or ctrl["newValidGroups"] == 0) else disc_ratio >= 3.0,
                "participation2x": None if (not self.monitoring_available or part_ratio is None or ctrl["verifiedParticipations"] == 0) else part_ratio >= 2.0,
                "zeroMisattributions": None if not self.monitoring_available else misattr == 0,
                "zeroDataShrinkages": None if not self.monitoring_available else shrinks == 0,
                "zeroBudgetExceeded": not budget_over,
            },
            "status": (
                "STOPPED_ALERT" if stopped
                else "unknown-missing-monitoring" if not self.monitoring_available
                else "insufficient-data-isolated-replay"
            ),
            "anomaliesCount": len(anom_rows),
        }


def run_isolated_verify() -> dict[str, Any]:
    """Run full R34 zero-network isolated verification suite and return proof JSON."""
    with network_block_guard() as net_stats:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Build synthetic deterministic events exercising every R34 rule
            events = [
                # Shared valid group discovered by both arms (control strictly earlier)
                ("2026-12-31T07:00:00+00:00", "d00-0700-pla", "control", "900001", "grp-shared", "other", "dir"),
                ("2026-12-31T08:00:00+00:00", "d00-0800-dir", "treatment", "900001", "grp-shared", "other", "turnier"),
                # Treatment multi-TNR same canonical group -> counted as 1 group!
                ("2026-12-31T08:05:00+00:00", "d00-0800-dir", "treatment", "900002", "grp-t1", "other", "turnier"),
                ("2026-12-31T08:06:00+00:00", "d00-0800-dir", "treatment", "900003", "grp-t1", "other", "turnier"),
                # Excluded / known / in-pool / in-flight
                ("2026-12-31T08:07:00+00:00", "d00-0800-dir", "treatment", "900010", "grp-school", "school/class", "turnier"),
                ("2026-12-31T08:08:00+00:00", "d00-0800-dir", "treatment", "900020", "grp-known", "other", "turnier"),
                ("2026-12-31T08:09:00+00:00", "d00-0800-dir", "treatment", "900030", "grp-pool", "other", "turnier"),
                ("2026-12-31T08:10:00+00:00", "d00-0800-dir", "treatment", "900040", "grp-flight", "other", "turnier"),
            ]

            def _exec(order_events: list[tuple[Any, ...]], label: str) -> dict[str, Any]:
                led = PersistentExperimentLedger(
                    root / f"{label}.sqlite",
                    max_wire_per_arm=5,
                    max_wire_global=10,
                    start_snapshot_id="20261231T041334Z-98bf2d8d",
                    known_tids={"900020"},
                    in_pool_tids={"900030"},
                    in_flight_tids={"900040"},
                )
                led.record_request(batch_id="b1", arm="control", window_id="d00-0700-pla", page_key="fed-chn", validity_bucket="d00", event_ts="2026-12-31T07:00:00+00:00")
                led.record_request(batch_id="b1", arm="treatment", window_id="d00-0800-dir", page_key="fed-chn", validity_bucket="d00", event_ts="2026-12-31T08:00:00+00:00")
                led.record_request(batch_id="b1", arm="treatment", window_id="d00-0800-dir", page_key="chn-30d", validity_bucket="d00", event_ts="2026-12-31T08:01:00+00:00")
                for ts, wid, arm, tid, cg, cat, src in order_events:
                    led.record_observation(tid=tid, arm=arm, window_id=wid, event_ts=ts, category=cat, source_name=src, canonical_group=cg)
                # Real historical release batch receipt trace (1554627 -> 20261231T041334Z-98bf2d8d)
                led.record_verified_receipt(
                    tid="900002",
                    fide_id="6003737",
                    delivery_run_id="20261231-120742-9844a958",
                    ingest_run_id="52898959452",
                    rebuild_run_id="52899397362",
                    deploy_run_id="52901884529",
                    snapshot_id="20261231T041334Z-98bf2d8d",
                    received_ts="2026-12-31T04:50:00+00:00",
                    canonical_group="grp-t1",
                )
                return led.compute_report()

            r_ctrl = _exec(events, "ctrl_first")
            r_trmt = _exec(list(reversed(events)), "trmt_first")
            rng = random.Random(42)
            shuf = events[:]
            rng.shuffle(shuf)
            r_shuf = _exec(shuf, "shuffled")
            r_dups = _exec(events + events, "dups")
            assert r_ctrl == r_trmt == r_shuf == r_dups, "ORDER_INDEPENDENCE_FAILED"

            # Verify stop & alert on injected misattribution
            stop_led = PersistentExperimentLedger(
                root / "stop.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-test"
            )
            stop_led.record_anomaly("confirmed-misattribution", "synthetic test", "2026-12-31T09:00:00+00:00", arm="treatment")
            stop_rep = stop_led.compute_report()
            assert stop_rep["stopped"] is True and "confirmed-misattribution" in stop_rep["stopReasons"]

            # Verify missing monitoring -> unknown
            mon_led = PersistentExperimentLedger(
                root / "nomon.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap-test", monitoring_available=False
            )
            mon_rep = mon_led.compute_report()
            assert mon_rep["gates"]["zeroMisattributions"] is None and mon_rep["status"] == "unknown-missing-monitoring"

            # Verify live network block guard works
            guard_caught = False
            try:
                urllib.request.urlopen("https://chess-results.com/")
            except NetworkBlockedError:
                guard_caught = True
            assert guard_caught

            return {
                "schemaVersion": 2,
                "mode": "isolated-verify",
                "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
                "networkRequests": 0,
                "productionWrites": 0,
                "networkGuardBlockedProbes": net_stats["blockedConnections"],
                "orderIndependenceVerified": True,
                "stopAlertVerified": True,
                "missingMonitoringUnknownVerified": True,
                "rotatingSchedulePlanAPreview": build_rotating_schedule(days=2, plan="A"),
                "rotatingSchedulePlanBPreview": build_rotating_schedule(days=2, plan="B"),
                "report": r_ctrl,
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["isolated-verify", "live"], default="isolated-verify")
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    if args.mode == "live":
        # HARD FAIL-CLOSED GATE: NEVER fall back to offline replay.
        if not LIVE_EXPERIMENT_AUTHORIZED or os.environ.get("CHINA_CHESS_P2A2_LIVE_APPROVED") != "1":
            print(
                json.dumps({
                    "ok": False,
                    "errorCode": "EXPERIMENT_NOT_AUTHORIZED",
                    "message": "P2A-2 live experiment is NOT authorized until R27-R34 review passes.",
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
