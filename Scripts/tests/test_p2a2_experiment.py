#!/usr/bin/env python3
"""Unit tests for P2A-2 offline-only experiment harness."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from unittest import mock

LOCAL_DIR = pathlib.Path(__file__).resolve().parents[1] / "local"
if str(LOCAL_DIR) not in sys.path:
    sys.path.insert(0, str(LOCAL_DIR))

import p2a2_experiment as exp  # noqa: E402


class P2A2ExperimentTests(unittest.TestCase):
    def test_live_mode_fails_closed(self) -> None:
        script = LOCAL_DIR / "p2a2_experiment.py"
        proc = subprocess.run([sys.executable, str(script), "--mode", "live"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("EXPERIMENT_NOT_AUTHORIZED", proc.stderr)

    def test_shared_page_single_charge_dedup_late_receipt_and_budget_stop(self) -> None:
        ledger = exp.ExperimentLedger(max_wire_per_arm=2, known_tids={"100"}, in_flight_tids={"101"})
        self.assertTrue(ledger.charge_page("control", "fed-chn", is_discovery=True))
        # Shared reuse by treatment MUST cost 0 wire!
        self.assertTrue(ledger.charge_page("treatment", "fed-chn", is_discovery=True))
        self.assertTrue(ledger.charge_page("treatment", "chn-30d-fixed", is_discovery=True))
        self.assertTrue(ledger.charge_page("treatment", "chn-overseas-30d", is_discovery=True))
        # Treatment now at 2/2 -> next unique page MUST be blocked!
        self.assertFalse(ledger.charge_page("treatment", "r2-keyword", is_discovery=True))

        self.assertEqual(ledger.record_candidate("control", "100"), "known")
        self.assertEqual(ledger.record_candidate("control", "101"), "in-flight")
        self.assertEqual(ledger.record_candidate("control", "200"), "first-discovery")
        self.assertEqual(ledger.record_candidate("treatment", "200"), "repeat")
        self.assertEqual(ledger.record_candidate("treatment", "300"), "first-discovery")
        self.assertEqual(ledger.record_late_receipt("300", "snap-1", verified_participations=5), "treatment")

        ev = ledger.evaluate_gates()
        self.assertEqual(ev["control"]["wireRequests"], 1)
        self.assertEqual(ev["treatment"]["wireRequests"], 2)
        self.assertEqual(ev["treatment"]["sharedPageReuses"], 1)
        self.assertEqual(ev["treatment"]["budgetBlocked"], 1)
        self.assertEqual(ev["treatment"]["repeatHits"], 1)
        self.assertEqual(ev["treatment"]["newVerifiedParticipations"], 5)
        self.assertTrue(ev["gates"]["zeroBudgetExceeded"])

    def test_offline_replay_blocks_network_and_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sr = pathlib.Path(tmp) / "shadow-report.json"
            sr.write_text(json.dumps({
                "candidates": [
                    {"tnr": "10", "sources": ["fed-chn"], "excludedReason": ""},
                    {"tnr": "11", "sources": ["chn-30d-fixed"], "excludedReason": ""},
                    {"tnr": "12", "sources": ["chn-overseas-30d"], "excludedReason": ""},
                ]
            }), encoding="utf-8")
            with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("NETWORK BLOCKED")):
                r1 = exp.run_offline_replay(sr, max_wire_per_arm=10)
                r2 = exp.run_offline_replay(sr, max_wire_per_arm=10)
            self.assertEqual(r1, r2)
            self.assertEqual(r1["networkRequests"], 0)
            self.assertEqual(r1["productionWrites"], 0)


if __name__ == "__main__":
    unittest.main()
