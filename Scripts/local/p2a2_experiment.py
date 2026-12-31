#!/usr/bin/env python3
"""P2A-2 offline-only alternating-window experiment harness (NOT AUTHORIZED LIVE).

Hard-disabled for live execution until R19-R26 review explicitly authorizes
a >=14-day live comparison. Implements:
- Fail-closed live gate (``EXPERIMENT_NOT_AUTHORIZED``)
- Alternating-window arm assignment (``control`` vs ``treatment``)
- Single-charge shared-page cost attribution
- Duplicate candidate & repeat-hit deduplication
- Known / in-flight / late-receipt attribution
- Per-arm fail-closed wire budget cap
- v0.3 §6 gate evaluation without claiming pass on insufficient denominators
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from source_policy import local_state_root  # noqa: E402

# HARD SAFETY GATE: must remain False until explicit post-review approval.
LIVE_EXPERIMENT_AUTHORIZED = False


class ExperimentNotAuthorizedError(RuntimeError):
    code = "EXPERIMENT_NOT_AUTHORIZED"


def assign_arm(window_index: int) -> str:
    """Alternating time-window assignment to balance calendar & weekday effects."""
    # ABBA pattern reduces drift across consecutive pairs of windows.
    return ("control", "treatment", "treatment", "control")[window_index % 4]


class ExperimentLedger:
    """Tracks per-arm costs, shared-page single-charging, deduped outputs, and late receipts."""

    def __init__(self, *, max_wire_per_arm: int, known_tids: set[str] | None = None, in_flight_tids: set[str] | None = None):
        self.max_wire_per_arm = int(max_wire_per_arm)
        self.known_tids = set(known_tids or set())
        self.in_flight_tids = set(in_flight_tids or set())
        self.charged_pages: dict[str, str] = {}  # page_key -> owner_arm (single charge!)
        self.first_seen_tid: dict[str, str] = {}  # tid -> arm that discovered first
        self.late_receipts: list[dict[str, Any]] = []
        self.arms: dict[str, dict[str, Any]] = {
            arm: {
                "wireRequests": 0,
                "discoveryWireRequests": 0,
                "sharedPageReuses": 0,
                "budgetBlocked": 0,
                "rawHits": 0,
                "repeatHits": 0,
                "knownHits": 0,
                "inFlightHits": 0,
                "newValidGroups": set(),
                "newVerifiedParticipations": set(),
                "confirmedMisattributions": 0,
                "dataShrinkages": 0,
            }
            for arm in ("control", "treatment")
        }

    def charge_page(self, arm: str, page_key: str, *, is_discovery: bool = True, wire_cost: int = 1) -> bool:
        """Charge a page once globally; subsequent reuse by another arm costs 0 wire."""
        if page_key in self.charged_pages:
            self.arms[arm]["sharedPageReuses"] += 1
            return True
        if self.arms[arm]["wireRequests"] + wire_cost > self.max_wire_per_arm:
            self.arms[arm]["budgetBlocked"] += 1
            return False
        self.charged_pages[page_key] = arm
        self.arms[arm]["wireRequests"] += wire_cost
        if is_discovery:
            self.arms[arm]["discoveryWireRequests"] += wire_cost
        return True

    def record_candidate(self, arm: str, tid: str, *, valid_group: bool = True) -> str:
        st = self.arms[arm]
        st["rawHits"] += 1
        if tid in self.known_tids:
            st["knownHits"] += 1
            return "known"
        if tid in self.in_flight_tids:
            st["inFlightHits"] += 1
            return "in-flight"
        if tid in self.first_seen_tid:
            st["repeatHits"] += 1
            return "repeat"
        self.first_seen_tid[tid] = arm
        if valid_group:
            st["newValidGroups"].add(tid)
        return "first-discovery"

    def record_late_receipt(self, tid: str, snapshot_id: str, verified_participations: int = 0) -> str:
        owner = self.first_seen_tid.get(tid, "unattributed")
        self.late_receipts.append({
            "tid": tid,
            "ownerArm": owner,
            "snapshotId": snapshot_id,
            "verifiedParticipations": verified_participations,
        })
        if owner in self.arms:
            for i in range(verified_participations):
                self.arms[owner]["newVerifiedParticipations"].add(f"{tid}:{i}")
        return owner

    def evaluate_gates(self) -> dict[str, Any]:
        def _metrics(arm: str) -> dict[str, Any]:
            st = self.arms[arm]
            disc_w = st["discoveryWireRequests"]
            all_w = st["wireRequests"]
            return {
                "wireRequests": all_w,
                "discoveryWireRequests": disc_w,
                "sharedPageReuses": st["sharedPageReuses"],
                "budgetBlocked": st["budgetBlocked"],
                "rawHits": st["rawHits"],
                "repeatHits": st["repeatHits"],
                "knownHits": st["knownHits"],
                "inFlightHits": st["inFlightHits"],
                "newValidGroups": len(st["newValidGroups"]),
                "newVerifiedParticipations": len(st["newVerifiedParticipations"]),
                "validGroupsPer1kDiscoveryReq": round(len(st["newValidGroups"]) * 1000.0 / disc_w, 2) if disc_w > 0 else None,
                "verifiedPartsPer1kAllReq": round(len(st["newVerifiedParticipations"]) * 1000.0 / all_w, 2) if all_w > 0 else None,
                "budgetExceeded": all_w > self.max_wire_per_arm,
                "confirmedMisattributions": st["confirmedMisattributions"],
                "dataShrinkages": st["dataShrinkages"],
            }

        ctrl = _metrics("control")
        trmt = _metrics("treatment")
        disc_ratio = (
            round(trmt["validGroupsPer1kDiscoveryReq"] / ctrl["validGroupsPer1kDiscoveryReq"], 2)
            if ctrl["validGroupsPer1kDiscoveryReq"] and trmt["validGroupsPer1kDiscoveryReq"] is not None
            else None
        )
        part_ratio = (
            round(trmt["verifiedPartsPer1kAllReq"] / ctrl["verifiedPartsPer1kAllReq"], 2)
            if ctrl["verifiedPartsPer1kAllReq"] and trmt["verifiedPartsPer1kAllReq"] is not None
            else None
        )
        return {
            "control": ctrl,
            "treatment": trmt,
            "discoveryEfficiencyRatio": disc_ratio,
            "participationEfficiencyRatio": part_ratio,
            "lateReceiptsCount": len(self.late_receipts),
            "lateReceipts": self.late_receipts,
            "status": "insufficient-data-offline-replay",
            "gates": {
                "discovery3x": None if disc_ratio is None else disc_ratio >= 3.0,
                "participation2x": None if part_ratio is None else part_ratio >= 2.0,
                "zeroMisattributions": ctrl["confirmedMisattributions"] == 0 and trmt["confirmedMisattributions"] == 0,
                "zeroDataShrinkages": ctrl["dataShrinkages"] == 0 and trmt["dataShrinkages"] == 0,
                "zeroBudgetExceeded": not ctrl["budgetExceeded"] and not trmt["budgetExceeded"],
            },
        }


def run_offline_replay(shadow_report_path: pathlib.Path, *, max_wire_per_arm: int = 20) -> dict[str, Any]:
    """Deterministic offline replay using frozen P2A-1 shadow report (0 network)."""
    shadow = json.loads(shadow_report_path.read_text(encoding="utf-8"))
    candidates = shadow.get("candidates", [])
    ledger = ExperimentLedger(max_wire_per_arm=max_wire_per_arm)

    # Simulate alternating control (fed-chn + chn-7d) vs treatment (chn-30d-fixed + chn-overseas-30d + fed-chn shared)
    control_pages = ["fed-chn", "chn-7d"]
    treatment_pages = ["fed-chn", "chn-30d-fixed", "chn-overseas-30d"]
    for pk in control_pages:
        if ledger.charge_page("control", pk, is_discovery=True):
            for c in candidates:
                if pk in (c.get("sources") or []) and not c.get("excludedReason"):
                    ledger.record_candidate("control", c["tnr"], valid_group=True)
    for pk in treatment_pages:
        if ledger.charge_page("treatment", pk, is_discovery=True):
            for c in candidates:
                if pk in (c.get("sources") or []) and not c.get("excludedReason"):
                    ledger.record_candidate("treatment", c["tnr"], valid_group=True)

    # Demonstrate late receipt attribution (0 extra wire)
    sample_tids = sorted(ledger.first_seen_tid)[:3]
    for tid in sample_tids:
        ledger.record_late_receipt(tid, "offline-replay-snapshot", verified_participations=0)

    return {
        "schemaVersion": 1,
        "mode": "offline-replay",
        "liveAuthorized": LIVE_EXPERIMENT_AUTHORIZED,
        "networkRequests": 0,
        "productionWrites": 0,
        "shadowSourceSha256": hashlib.sha256(shadow_report_path.read_bytes()).hexdigest(),
        "alternatingSchedulePreview": [{"window": i, "arm": assign_arm(i)} for i in range(8)],
        "evaluation": ledger.evaluate_gates(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["offline-replay", "live"], default="offline-replay")
    parser.add_argument(
        "--shadow-report",
        type=pathlib.Path,
        default=local_state_root() / "p2a-shadow" / "latest" / "shadow-report.json",
    )
    parser.add_argument("--max-wire-per-arm", type=int, default=20)
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()

    if args.mode == "live":
        if not LIVE_EXPERIMENT_AUTHORIZED or os.environ.get("CHINA_CHESS_P2A2_LIVE_APPROVED") != "1":
            print(
                json.dumps({
                    "ok": False,
                    "errorCode": "EXPERIMENT_NOT_AUTHORIZED",
                    "message": "P2A-2 live experiment is NOT authorized until R19-R26 review passes.",
                }, ensure_ascii=False, indent=2),
                file=sys.stderr,
            )
            return 2

    report = run_offline_replay(args.shadow_report, max_wire_per_arm=args.max_wire_per_arm)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
