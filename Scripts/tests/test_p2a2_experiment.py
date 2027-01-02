#!/usr/bin/env python3
"""Unit tests for R33/R34 P2A-2 persistent order-independent experiment harness."""

from __future__ import annotations

import pathlib
import random
import subprocess
import sys
import tempfile
import unittest
import urllib.request

LOCAL_DIR = pathlib.Path(__file__).resolve().parents[1] / "local"
if str(LOCAL_DIR) not in sys.path:
    sys.path.insert(0, str(LOCAL_DIR))

import p2a2_experiment as exp  # noqa: E402


class P2A2ExperimentTests(unittest.TestCase):
    def test_live_mode_fails_closed_exit_2(self) -> None:
        script = LOCAL_DIR / "p2a2_experiment.py"
        proc = subprocess.run([sys.executable, str(script), "--mode", "live"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("EXPERIMENT_NOT_AUTHORIZED", proc.stderr)

    def test_isolated_verify_passes_all_r55_r57_assertions(self) -> None:
        rep = exp.run_isolated_verify()
        self.assertFalse(rep["liveAuthorized"])
        self.assertEqual(rep["networkRequests"], 0)
        self.assertEqual(rep["productionWrites"], 0)
        self.assertTrue(rep["r62DoubleSendCharges2"])
        self.assertTrue(rep["r62PersistedCacheAndScheduleBuffer47Invariant"])
        self.assertTrue(rep["r62MissingTransportLogFailsExact"])
        self.assertTrue(rep["r62ReservedUncertainNotCountedAsSent"])
        self.assertTrue(rep["r62MonotonicFinalizeRejectsOverwrite"])
        self.assertTrue(rep["r62Empty200NotCached"])
        self.assertTrue(rep["r63CanonicalGroupOverrideForbidden"])
        self.assertTrue(rep["r63FullFieldForgedReceiptRejected"])
        self.assertTrue(rep["r63BaselinePairsPersistAcrossRestart"])
        self.assertTrue(rep["r63ControlledPositiveSAcceptedOnce"])
        self.assertTrue(rep["r63ConfigDriftRaisesOnMissingMeta"])
        self.assertTrue(rep["r64StopRecoveryConsistentWithReserve"])
        self.assertGreaterEqual(rep["networkGuardBlockedProbes"], 1)

    def test_shared_page_single_charge_refetch_circuit_budget_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "exp.sqlite"
            led = exp.PersistentExperimentLedger(
                db, max_wire_per_arm=2, max_wire_global=3, start_snapshot_id="snap0"
            )
            r1 = led.record_request(batch_id="b1", arm="control", window_id="w1", page_key="fed-chn", validity_bucket="d00", event_ts="2026-12-31T07:00:00+00:00")
            self.assertEqual(r1["wireCost"], 1)
            # Same validity bucket -> recorded, deduplicated at report time (single charge)!
            r2 = led.record_request(batch_id="b1", arm="treatment", window_id="w2", page_key="fed-chn", validity_bucket="d00", event_ts="2026-12-31T08:00:00+00:00")
            self.assertEqual(r2["wireCost"], 1)
            # Next day validity bucket -> real re-fetch charged!
            r3 = led.record_request(batch_id="b2", arm="treatment", window_id="w3", page_key="fed-chn", validity_bucket="d01", event_ts="2027-01-01T08:00:00+00:00")
            self.assertEqual(r3["wireCost"], 1)
            # Circuit open -> blocked before charge (0 wire)
            rc = led.record_request(batch_id="b2", arm="treatment", window_id="w3", page_key="p9", validity_bucket="d01", event_ts="2027-01-01T08:01:00+00:00", circuit_open=True)
            self.assertTrue(rc["blocked"])
            self.assertEqual(rc["wireCost"], 0)

            # Simulate crash/restart: reload same SQLite ledger; budget MUST persist!
            led2 = exp.PersistentExperimentLedger(
                db, max_wire_per_arm=2, max_wire_global=3, start_snapshot_id="snap0"
            )
            # Treatment already used 2/2 physical reservations -> blocked!
            r5 = led2.record_request(batch_id="b3", arm="treatment", window_id="w4", page_key="p3", validity_bucket="d01", event_ts="2027-01-01T09:01:00+00:00")
            self.assertTrue(r5["blocked"])
            self.assertEqual(r5["reason"], "VISIT_BUDGET_EXHAUSTED")
            # Duplicate receipt does NOT double-count; real physical sends charge 3 (R55/R56)!
            led2.record_observation(tid="500", arm="treatment", window_id="w4", event_ts="2027-01-01T09:00:00+00:00", category="other", source_name="turnier")
            verifier = exp.ReceiptVerifier(
                deliveries={"run1": {
                    "manifestPresent": True, "bundleDigest": "sha-run1",
                    "targetTids": ["500"], "snapshotId": "snap1",
                    "ingestRunId": "i1", "rebuildRunId": "b1", "deployRunId": "d1",
                    "ingestConclusion": "success", "rebuildConclusion": "success", "deployConclusion": "success",
                    "onlineVerified": True, "dualDomainVerified": True,
                }},
                target_facts={"snap1": {("tnr:500", "8600001"): {"identityTier": "S", "identityEvidenceRef": "review:r56"}}},
            )
            rcpt_kw = dict(
                tid="500", fide_id="8600001", delivery_run_id="run1",
                snapshot_id="snap1", verifier=verifier,
            )
            self.assertTrue(led2.record_verified_receipt(received_ts="2027-01-01T10:00:00+00:00", **rcpt_kw)["accepted"])
            self.assertFalse(led2.record_verified_receipt(received_ts="2027-01-01T10:05:00+00:00", **rcpt_kw)["accepted"])
            rep = led2.compute_report()
            self.assertEqual(rep["treatment"]["verifiedParticipations"], 1)
            self.assertEqual(rep["globalWireRequests"], 3)
            self.assertEqual(rep["physicalSends"], 3)
            # R62: Omitting independent TransportLog MUST keep wireBalanceExact=False
            self.assertFalse(rep["wireBalanceExact"])
            self.assertEqual(rep["transportVerificationStatus"], "unverified-missing-transport-log")
            self.assertTrue(rep["gates"]["zeroBudgetExceeded"])

    def test_order_independence_rotating_schedule_and_network_guard(self) -> None:
        sched_a = exp.build_rotating_schedule(days=4, plan="A")
        sched_b = exp.build_rotating_schedule(days=4, plan="B")
        self.assertNotEqual([s["arm"] for s in sched_a], [s["arm"] for s in sched_b])
        # Verify 07:00 slot alternates across days!
        h07_arms = {s["arm"] for s in sched_a if s["hour"] == "07:00"}
        self.assertEqual(h07_arms, {"control", "treatment"})

        with exp.network_block_guard() as stats:
            with self.assertRaises(exp.NetworkBlockedError):
                urllib.request.urlopen("https://example.com/")
        self.assertEqual(stats["blockedConnections"], 1)


if __name__ == "__main__":
    unittest.main()
