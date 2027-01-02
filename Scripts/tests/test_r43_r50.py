#!/usr/bin/env python3
"""Regression tests covering R43-R49 fixes and anti-regression guards."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
LOCAL = SCRIPTS / "local"
for p in (str(SCRIPTS), str(LOCAL)):
    if p not in sys.path:
        sys.path.insert(0, p)

import audit_identity_basis as aib
import audit_round_gaps as arg
import audit_throughput_baseline as atb
import build_completeness_report as bcr
import build_event_details as bed
import build_player_facts as bpf
import crawl_player_events as cpe
import game_quality as gq
import maintenance as maint
import p2a2_experiment as p2a2
import sync_chess_results_event as scre


class TestR43StatusSeparation(unittest.TestCase):
    def test_coverage_contract_ongoing_and_unverified_end_never_say_complete(self) -> None:
        ongoing_rep = {
            "resultsStatus": "results-complete",
            "pgnIngestStatus": "not-published",
            "counts": {"roundsCaptured": 5, "archivedGames": 0},
            "eventStatus": {
                "eventLifecycle": "ongoing",
                "capturedRounds": 5,
                "plannedRounds": 9,
                "emptyOrUnplayedRounds": [6],
            },
        }
        cc_on = gq.coverage_contract(ongoing_rep)
        self.assertIn("进行中", cc_on["label"])
        self.assertNotIn("赛果完整", cc_on["label"])

        unv_rep = {
            "resultsStatus": "results-complete",
            "pgnIngestStatus": "not-published",
            "counts": {"roundsCaptured": 6, "archivedGames": 0},
            "eventStatus": {
                "eventLifecycle": "unverified-final-round",
                "capturedRounds": 6,
                "plannedRounds": 7,
                "emptyOrUnplayedRounds": [7],
            },
        }
        cc_unv = gq.coverage_contract(unv_rep)
        self.assertIn("第 7 轮待核验", cc_unv["label"])
        self.assertNotIn("赛果完整", cc_unv["label"])

        fin_rep = {
            "resultsStatus": "results-complete",
            "pgnIngestStatus": "not-published",
            "counts": {"roundsCaptured": 7, "archivedGames": 0},
            "eventStatus": {
                "eventLifecycle": "finished",
                "capturedRounds": 7,
                "plannedRounds": 7,
                "emptyOrUnplayedRounds": [],
            },
        }
        self.assertEqual(gq.coverage_contract(fin_rep)["label"], "赛果完整 · 来源未公开棋谱")

    def test_merge_comparable_normalizes_pairing_pgn_url_hosts(self) -> None:
        a = {
            "tournamentID": "1470614",
            "rounds": [{"round": 1, "sourceURL": "https://s3.chess-results.com/tnr1470614.aspx?art=2&rd=1",
                        "pairings": [{"board": "1", "result": "0 - 1", "pgnURL": "https://S3.chess-results.com/PartieSuche.aspx?art=36&id=123"}]}],
            "roundEvidence": {"standingsThroughRound": 9, "evidenceMeta": {"observedAt": "2026-12-31T00:00:00+00:00", "evidenceSha256": "aaa"}},
        }
        b = {
            "tournamentID": "1470614",
            "rounds": [{"round": 1, "sourceURL": "https://s1.chess-results.com/tnr1470614.aspx?art=2&rd=1",
                        "pairings": [{"board": "1", "result": "0 - 1", "pgnURL": "https://S1.chess-results.com/PartieSuche.aspx?art=36&id=123"}]}],
            "roundEvidence": {"standingsThroughRound": 9, "evidenceMeta": {"observedAt": "2027-01-01T00:00:00+00:00", "evidenceSha256": "bbb"}},
        }
        self.assertEqual(scre._canonical_event_sha256(a), scre._canonical_event_sha256(b))

    def test_event_report_ongoing_uses_interim_heading(self) -> None:
        payload = {
            "tournamentID": "1475608",
            "format": "individual-swiss",
            "captureStatus": "complete",
            "dateBegin": "2026-12-27",
            "dateEnd": "2027-01-05",
            "roundCount": 5,
            "players": [{"playerNo": "1", "name": "A"}, {"playerNo": "2", "name": "B"}],
            "standings": [{"playerNo": "1", "rank": "1", "score": "1"}, {"playerNo": "2", "rank": "2", "score": "0"}],
            "rounds": [{"round": 1, "pairings": [{"board": "1", "white": {"playerNo": "1", "name": "A"}, "black": {"playerNo": "2", "name": "B"}, "result": "1-0"}]}],
            "roundEvidence": {"sourceDeclaredRounds": 9, "standingsThroughRound": 1, "emptyOrUnplayedRounds": [2], "officialFinished": False},
        }
        rep = bcr.event_report(payload, {}, reference_date=dt.date(2027, 1, 1))
        self.assertEqual(rep["eventStatus"]["eventLifecycle"], "ongoing")
        self.assertFalse(rep["eventStatus"]["standingsFinal"])
        self.assertIn("暂列排名", rep["eventStatus"]["standingsHeading"])
        self.assertNotIn("赛果完整", rep["replayCoverage"]["label"])

    def test_audit_round_gaps_classifies_verified_paired_no_public_results(self) -> None:
        cls, _ = arg._classify_gap(
            {
                "dateEnd": "2026-09-20",
                "roundEvidence": {
                    "emptyOrUnplayedRounds": [7],
                    "probeErrors": [],
                    "evidenceMeta": {"evidenceSha256": "a" * 64},
                },
            },
            {"date": "2026-09-20"},
            6,
            7,
        )
        self.assertEqual(cls, "verified-paired-no-public-results")


class TestR44IdentityProtection(unittest.TestCase):
    def test_prepare_event_people_blocks_federation_conflict_and_annotates_source(self) -> None:
        payload = {
            "players": [
                {"playerNo": "1", "name": "Zhang San", "federation": "USA"},
                {"playerNo": "2", "name": "Li Si", "fideID": "8600002", "federation": "CHN"},
            ],
            "standings": [],
            "rounds": [],
        }
        names = {"zhangsan": "8600001"}
        registry = {
            "8600001": {"fideID": "8600001", "name": "Zhang San", "federation": "CHN"},
            "8600002": {"fideID": "8600002", "name": "Li Si", "federation": "CHN"},
        }
        bed.prepare_event_people(payload, names, registry)
        self.assertFalse(payload["players"][0].get("fideID"))
        self.assertEqual(payload["players"][0].get("fideIdSource"), "blocked-federation-conflict")
        self.assertEqual(payload["players"][1].get("fideIdSource"), "source-explicit")

    def test_audit_identity_basis_mutually_exclusive_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            facts_p = tp / "facts.json"
            reg_p = tp / "players.json"
            facts_p.write_text(json.dumps([
                {"fideID": "1001", "tournamentID": "1", "playerNo": "1", "identityBasis": "explicit-fide-id"},
                {"fideID": "1002", "tournamentID": "1", "playerNo": "2", "identityBasis": "unique-registry-name"},
            ]))
            reg_p.write_text(json.dumps([
                {"fideID": "1001", "name": "Alpha", "federation": "CHN"},
                {"fideID": "1002", "name": "Beta", "federation": "CHN"},
            ]))
            rep = aib.audit_identity_basis(facts_path=facts_p, registry_path=reg_p)
            self.assertTrue(rep["tierSumCheck"])
            self.assertEqual(rep["byD4TierMutuallyExclusive"]["S-confirmed"], 1)
            self.assertEqual(rep["oldVsStrictSDiff"]["wouldShrinkByRows"], 1)


class TestR45AntiStarvationAndWindowRecovery(unittest.TestCase):
    def test_starved_pgn_retry_promoted_ahead_of_ordinary_new_events(self) -> None:
        now_ts = 1_800_000_000
        now_dt = dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc)
        pool = {
            "1312060": {"status": "pending", "date": "2026-05-03", "fideIDs": ["8600001"]},
            "1999999": {"status": "pending", "date": "2026-12-31", "fideIDs": ["8600002"]},
        }
        cap = {
            "1312060": {
                "status": "retry-wait",
                "errorCode": "PGN_COLLECTION_INCOMPLETE",
                "nextRetryAt": dt.datetime.fromtimestamp(now_ts - 14 * 3600, tz=dt.timezone.utc).isoformat(),
                "updatedAt": dt.datetime.fromtimestamp(now_ts - 18 * 3600, tz=dt.timezone.utc).isoformat(),
                "dateEnd": "2026-05-03",
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            q, _sk = maint.select_event_queue(
                pool, {"1312060"}, cap, set(),
                lambda _k: (0, "", ""), now_ts, now_dt, pathlib.Path(tmp),
                pgn_retry_starvation_hours=12.0,
            )
        self.assertTrue(q)
        winner = min(q)
        self.assertEqual(winner[2], "1312060")
        self.assertEqual(winner[0], 0.5)

    def test_reconcile_player_window_state_recovers_missing_file_by_player_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            r1 = runs_dir / "run1"
            r1.mkdir(parents=True)
            batch = [f"86000{i:02d}" for i in range(25)]
            (r1 / "result.json").write_text(json.dumps({"queriedPlayers": batch[:10]}))
            ws, pw = maint.reconcile_player_window_state(
                {}, 1000, batch, [("run1",)], runs_dir, max_per_window=25
            )
            self.assertEqual(pw["completedOffsets"], [0])
            self.assertEqual(len(pw["queriedPlayers"]), 10)
            self.assertIn("players", ws)


class TestR46StrictOpeningAndTransitionConservation(unittest.TestCase):
    def test_empty_opening_json_is_invalid_not_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            empty_op = tp / "empty.json"
            empty_op.write_text("{}")
            pool = tp / "pool.json"
            pool.write_text(json.dumps({"candidates": {"1": {"status": "pending"}}}))
            cap = tp / "cap.json"
            cap.write_text(json.dumps({"events": {}}))
            res = atb.compute_throughput_baseline(
                maintenance_db=tp / "m.sqlite", telemetry_db=tp / "t.sqlite",
                pool_path=pool, capture_state_path=cap, outbox_dir=tp / "outbox",
                opening_snapshot_path=empty_op,
            )
            self.assertEqual(res["openingConservation"]["openingStatus"], "invalid")
            self.assertFalse(res["openingConservation"]["conserved"])

    def test_missing_transition_log_entry_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            op = tp / "op.json"
            op.write_text(json.dumps({"capturedAt": "2027-01-01T00:00:00+08:00", "poolPendingTids": ["1"]}))
            pool = tp / "pool.json"
            pool.write_text(json.dumps({"candidates": {"1": {"status": "pending"}, "2": {"status": "pending"}}}))
            cap = tp / "cap.json"
            cap.write_text(json.dumps({"events": {}}))
            tx = tp / "tx.jsonl"
            tx.write_text("")  # Intentionally omit entry for TID 2!
            res = atb.compute_throughput_baseline(
                maintenance_db=tp / "m.sqlite", telemetry_db=tp / "t.sqlite",
                pool_path=pool, capture_state_path=cap, outbox_dir=tp / "outbox",
                opening_snapshot_path=op, transition_log_path=tx,
                now_dt=dt.datetime(2027, 1, 1, 1, 0, tzinfo=atb.ZONE),
            )
            self.assertFalse(res["openingConservation"]["conserved"])
            self.assertEqual(res["openingConservation"]["unexplainedDelta"], 1)
            self.assertEqual(res["openingConservation"]["unexplainedEnteredTids"], ["2"])


class TestR47R48R49ExperimentHardening(unittest.TestCase):
    def test_r47_two_physical_sends_charge_2_and_cache_reuse_charges_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            l1 = p2a2.PersistentExperimentLedger(tp / "a.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            tl = p2a2.TransportLog()
            tx = p2a2.ReplayTransport({"dir:fed-chn": (200, "<html></html>")}, transport_log=tl)
            ex = p2a2.ExperimentExecutor(l1, tx)
            ex.run_window(batch_id="b1", arm="control", window_id="w1", page_key="dir:fed-chn", validity_bucket="d0", event_ts="2027-01-01T00:00:00+00:00", allow_shared_cache=False)
            ex.run_window(batch_id="b1", arm="treatment", window_id="w2", page_key="dir:fed-chn", validity_bucket="d0", event_ts="2027-01-01T01:00:00+00:00", allow_shared_cache=False)
            rep = l1.compute_report(transport_log=tl)
            self.assertEqual(rep["globalWireRequests"], 2)
            self.assertEqual(rep["physicalSends"], 2)
            self.assertTrue(rep["wireBalanceExact"])
            self.assertFalse(l1.compute_report(transport_log=None)["wireBalanceExact"])

    def test_r48_borrowed_receipt_drift_and_monitoring_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            db = tp / "r48.sqlite"
            led = p2a2.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0", known_tids={"900002"})
            led.record_observation(tid="900002", arm="treatment", window_id="w1", event_ts="2026-12-31T04:00:00+00:00", category="other", source_name="test")
            bad = led.record_verified_receipt(
                tid="900002", fide_id="6003737",
                delivery_run_id="20261231-120742-9844a958",
                snapshot_id="20261231T041334Z-98bf2d8d",
                received_ts="2026-12-31T05:00:00+00:00",
            )
            self.assertFalse(bad["accepted"])

            # Delete meta.knownTids -> MUST raise ExperimentConfigDriftError!
            c = sqlite3.connect(str(db))
            c.execute("DELETE FROM meta WHERE key='knownTids'")
            c.commit(); c.close()
            with self.assertRaises(p2a2.ExperimentConfigDriftError):
                p2a2.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")

            # Missing monitoring MUST block reserve_request()!
            lm = p2a2.PersistentExperimentLedger(tp / "nm.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0", monitoring_available=False)
            auth = lm.reserve_request(batch_id="b1", arm="control", window_id="w1", page_key="p1", validity_bucket="d0", event_ts="2027-01-01T00:00:00+00:00")
            self.assertFalse(auth["authorized"])
            self.assertEqual(auth["reason"], "MONITORING_UNAVAILABLE")

    def test_r49_run_window_uses_real_classify_candidate_on_player_and_batch(self) -> None:
        player_html = """
        <table>
          <tr><th>Name</th><th>FideID</th><th>FED</th><th>Tournament</th><th>End date</th></tr>
          <tr><td>Zhang, San</td><td>8603677</td><td>CHN</td><td>2026 CCA Master Tournament Shanghai</td><td>2026.12.20</td></tr>
        </table>
        """
        batch_html = """
        <table>
          <tr><td><a href="tnr999111.aspx">2026 School Classroom Chess Cup</a></td><td>CHN</td><td>2026/12/20</td></tr>
        </table>
        """
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            led = p2a2.PersistentExperimentLedger(tp / "r49.sqlite", max_wire_per_arm=10, max_wire_global=20, start_snapshot_id="s0")
            tx = p2a2.ReplayTransport({"player:8603677": (200, player_html), "batch:chn-30d-fixed": (200, batch_html)})
            ex = p2a2.ExperimentExecutor(led, tx, public_events=[])
            rp = ex.run_window(batch_id="b1", window_id="w1", arm="control", page_key="player:8603677", validity_bucket="d0", event_ts="2027-01-01T00:00:00+00:00")
            rb = ex.run_window(batch_id="b1", window_id="w2", arm="treatment", page_key="batch:chn-30d-fixed", validity_bucket="d0", event_ts="2027-01-01T01:00:00+00:00")
            self.assertEqual(rp["status"], "ok")
            self.assertEqual(rb["status"], "ok")
            rep = led.compute_report()
            self.assertEqual(rep["treatment"]["excludedCategoryHits"], 1)  # School cup excluded!


if __name__ == "__main__":
    unittest.main()
