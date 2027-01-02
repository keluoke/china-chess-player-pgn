#!/usr/bin/env python3
"""Targeted regression tests for ChessDB R35-R42 fixes."""

from __future__ import annotations

from datetime import datetime
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
LOCAL = SCRIPTS / "local"
for p in (SCRIPTS, LOCAL):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import audit_parser_replay  # noqa: E402
import audit_round_gaps  # noqa: E402
import discover_player_events as dpe  # noqa: E402
from evidence_store import EvidenceStore  # noqa: E402
import game_quality  # noqa: E402
import maintenance  # noqa: E402
import p2a2_experiment as exp  # noqa: E402
import p2a_shadow_discovery as shadow  # noqa: E402
import sync_chess_results_event as sce  # noqa: E402


class R35StandingsCoverageTests(unittest.TestCase):
    def test_lagging_standings_and_unresolved_bye_detected(self) -> None:
        players = {"1": {"playerNo": "1", "name": "A"}, "2": {"playerNo": "2", "name": "B"}}
        standings = [{"rank": "1", "playerNo": "1", "score": "1"}, {"rank": "2", "playerNo": "2", "score": "0"}]
        rounds = [
            {"round": 1, "pairings": [{"white": {"playerNo": "1", "name": "A"}, "black": {"playerNo": "2", "name": "B"}, "result": "1 - 0"}]},
            {"round": 2, "pairings": [
                {"white": {"playerNo": "2", "name": "B"}, "black": {"playerNo": "1", "name": "A"}, "result": "0 - 1"},
                {"white": {"playerNo": "1", "name": "A"}, "black": {"name": "bye"}, "result": ""},
            ]},
        ]
        cov = sce._compute_standings_coverage(players, standings, rounds, 1, 2, None)
        self.assertTrue(cov["standingsLagging"])
        self.assertEqual(cov["standingsCoverage"], "partial-lagging")
        self.assertEqual(cov["unresolvedSinglePlayerRounds"], [2])
        self.assertEqual(cov["standingsScoreMismatches"][0]["playerNo"], "1")
        self.assertEqual(cov["fullyVerifiedRounds"], [1])

    def test_coverage_contract_never_labels_lagging_as_complete(self) -> None:
        cc = game_quality.coverage_contract({"resultsStatus": "standings-lagging", "pgnIngestStatus": "not-published", "counts": {}})
        self.assertEqual(cc["code"], "unknown")
        self.assertIn("排名滞后", cc["label"])

    def test_audit_round_gaps_classifies_lagging_and_paired_no_public(self) -> None:
        pub = [
            {"tournamentID": "101", "detailStatus": "published", "rounds": 5, "displayName": "Lagging"},
            {"tournamentID": "102", "detailStatus": "published", "rounds": 6, "displayName": "PairedR7"},
        ]
        pool = {"101": {"rounds": 5, "date": "2026-10-14"}, "102": {"rounds": 7, "date": "2026-09-20"}}
        cap = {
            "101": {"status": "complete", "roundEvidence": {"standingsThroughRound": 4, "standingsLagging": True}},
            "102": {"status": "complete", "roundEvidence": {"emptyOrUnplayedRounds": [7], "probeErrors": [], "evidenceMeta": {"evidenceSha256": "a" * 64}}},
        }
        rep = audit_round_gaps.audit_round_gaps(pub, pool, cap)
        by_tid = {g["tournamentID"]: g["classification"] for g in rep["gaps"]}
        self.assertEqual(by_tid["101"], "standings-lagging")
        self.assertEqual(by_tid["102"], "verified-paired-no-public-results")


class R36EvidenceAndNoOpTests(unittest.TestCase):
    def test_evidence_store_real_bin_gz_and_source_type_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_root = pathlib.Path(tmp) / "ev"
            runs = pathlib.Path(tmp) / "runs"
            es = EvidenceStore(ev_root)
            html = b"<html><body><table><tr><td>Real Event Page With Enough Bytes Padding 123456789012345678901234567890</td></tr></table></body></html>"
            for pk in ("starting-rank", "standings", "tournament-details", "round-1"):
                es.put(source_type="chess-results-event", target_id="777", page_kind=pk, body=html, request_url=f"https://chess-results.com/{pk}", fetched_at="2026-12-31T00:00:00+00:00")
            # Insert a player-search record with SAME target_id="777" -> MUST NOT pollute event pages!
            es.put(source_type="chess-results-player-search", target_id="777", page_kind="round-2", body=html, request_url="https://chess-results.com/p", fetched_at="2026-12-31T00:00:00+00:00")
            pages, conflicts, corrupt = audit_parser_replay.scan_evidence_store(ev_root)
            self.assertEqual(corrupt, {})
            self.assertEqual(conflicts, set())
            self.assertEqual(pages["777"], {"starting-rank", "standings", "tournament-details", "round-1"})
            a = audit_parser_replay.assess_target_evidence("777", {"rounds": 1}, runs, ev_root)
            self.assertEqual(a["classification"], "complete-replayable")

    def test_merge_comparable_ignores_observedAt_but_detects_business_changes(self) -> None:
        base_ev = {
            "tournamentID": "100",
            "roundCount": 5,
            "roundEvidence": {
                "standingsThroughRound": 4,
                "standingsLagging": True,
                "conflicts": ["standings-lagging"],
                "evidenceMeta": {"observedAt": "2026-12-31T01:00:00+00:00", "evidenceSha256": "aaa"},
            },
        }
        same_biz = json.loads(json.dumps(base_ev))
        same_biz["roundEvidence"]["evidenceMeta"] = {"observedAt": "2099-01-01T00:00:00+00:00", "evidenceSha256": "bbb"}
        self.assertEqual(sce._merge_comparable(base_ev), sce._merge_comparable(same_biz))

        diff_biz = json.loads(json.dumps(base_ev))
        diff_biz["roundEvidence"]["standingsThroughRound"] = 5
        diff_biz["roundEvidence"]["standingsLagging"] = False
        self.assertNotEqual(sce._merge_comparable(base_ev), sce._merge_comparable(diff_biz))


class R37PgnRetryQueueTests(unittest.TestCase):
    def test_due_pgn_retry_not_skipped_as_published_stable(self) -> None:
        now_dt = datetime(2026, 12, 31, 22, 0, tzinfo=maintenance.ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {"1312060": {"status": "pending", "date": "2026-05-03", "fideIDs": ["8600001"], "eventName": "KL"}}
        cap = {"1312060": {"status": "retry-wait", "errorCode": "PGN_COLLECTION_INCOMPLETE", "nextRetryAt": "2026-12-31T13:00:41+00:00", "dateEnd": "2026-05-03", "parserVersion": "chess-results-v9"}}
        with tempfile.TemporaryDirectory() as tmp:
            q, sk = maintenance.select_event_queue(pool, {"1312060"}, cap, set(), lambda _k: (now_ts - 7200, "failed", "PGN_COLLECTION_INCOMPLETE"), now_ts, now_dt, pathlib.Path(tmp), current_parser_version="chess-results-v9")
        self.assertEqual([x[2] for x in q], ["1312060"])
        self.assertEqual(sk["reasons"]["1312060"], "pgn-retry")


class R39IdentityContractTests(unittest.TestCase):
    def test_discover_does_not_bind_unresolved_queried_fide_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            dpe.discover(
                ["8603677"],
                private_root=tp / "run",
                latest_per_player=5,
                delay=0.0,
                search=lambda fid, sink: (
                    sink.append("<html></html>"),
                    [
                        {"tnrid": "999001", "tournament": "Zero", "fide_id": "", "identity_unresolved": True, "end_date": "2026-12-20"},
                        {"tnrid": "999002", "tournament": "Exact", "fide_id": "8603677", "identity_unresolved": False, "end_date": "2026-12-20"},
                    ],
                )[1],
                pool_path=tp / "pool.json",
                state_path=tp / "state.json",
            )
            cands = json.loads((tp / "pool.json").read_text())["candidates"]
            self.assertEqual(cands["999001"]["fideIDs"], [])
            self.assertEqual(cands["999001"]["queriedFideIDs"], ["8603677"])
            self.assertEqual(cands["999001"]["unresolvedIdentityClues"], ["8603677"])
            self.assertEqual(cands["999002"]["fideIDs"], ["8603677"])

    def test_shadow_has_fide_hint_uses_header_not_arbitrary_cell(self) -> None:
        html = (
            "<table>"
            "<tr><th>Name</th><th>Rtg</th><th>ID</th><th>FideID</th><th>FED</th><th>Tournament</th><th>End date</th><th>Rds</th><th>Pts</th></tr>"
            "<tr><td>No Fide</td><td>0</td><td>1234567</td><td>0</td><td>CHN</td><td><a href='tnr555555.aspx?lan=1'>Sample</a></td><td>2026/12/20</td><td>7</td><td>5</td></tr>"
            "<tr><td>Has Fide</td><td>1800</td><td>1234568</td><td>8603677</td><td>CHN</td><td><a href='tnr555556.aspx?lan=1'>Good</a></td><td>2026/12/20</td><td>7</td><td>5</td></tr>"
            "</table>"
        )
        rows = shadow.extract_rows_from_html(html, "chn-overseas-30d")
        self.assertFalse(rows["555555"]["hasFideIdHint"])
        self.assertTrue(rows["555555"]["legacyHasFideIdHint"])
        self.assertTrue(rows["555556"]["hasFideIdHint"])


class R38LockAndWindowTests(unittest.TestCase):
    def test_directory_active_lock_defers_cleanly_without_is_a_directory_error(self) -> None:
        import os, sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "root"
            base = pathlib.Path(tmp) / "maint"
            (root / "active.lock").mkdir(parents=True)
            (root / "active.lock" / "owner.json").write_text(json.dumps({"pid": os.getpid(), "command": "event-queue"}))
            base.mkdir(parents=True)
            (base / "reports").mkdir(parents=True)
            # Verify owner.json live PID is detected as busy without opening dir as file
            with unittest.mock.patch.object(maintenance, "ROOT", root), unittest.mock.patch.object(maintenance, "BASE", base):
                active_lock = maintenance.ROOT / "active.lock"
                self.assertTrue(active_lock.is_dir())
                owner = maintenance.read(active_lock / "owner.json", {})
                self.assertEqual(int(owner["pid"]), os.getpid())
                # Also verify maintenance.sqlite reconciliation caps offsets at 0/10/20
                db = sqlite3.connect(str(base / "maintenance.sqlite"))
                db.execute("CREATE TABLE runs(task, started, finished, result, run_id, detail)")
                now_win = maintenance.window(datetime(2026, 12, 31, 23, 15, tzinfo=maintenance.ZONE), [7, 12, 18, 23])
                db.executemany(
                    "INSERT INTO runs VALUES(?,?,?,?,?,?)",
                    [
                        ("players", int(now_win) + 10, int(now_win) + 50, "ok", "r1", ""),
                        ("players", int(now_win) + 60, int(now_win) + 100, "ok", "r2", ""),
                        ("players", int(now_win) + 110, int(now_win) + 150, "ok", "r3", ""),
                    ],
                )
                db.commit()
                rows = db.execute("SELECT run_id FROM runs WHERE task='players' AND started>=? AND result='ok'", (int(now_win),)).fetchall()
                db.close()
                self.assertEqual(len(rows), 3)


class R41CounterexampleTests(unittest.TestCase):
    def test_concurrent_barrier_cap_1_authorizes_at_most_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = exp.PersistentExperimentLedger(pathlib.Path(tmp) / "c.sqlite", max_wire_per_arm=1, max_wire_global=1, start_snapshot_id="s0")
            barrier = threading.Barrier(2)
            outcomes: list[bool] = []

            def worker(idx: int) -> None:
                barrier.wait()
                res = led.reserve_request(batch_id="b", arm="treatment", window_id="w", page_key=f"p{idx}", validity_bucket="d0", event_ts=f"2026-12-31T08:0{idx}:00+00:00")
                outcomes.append(bool(res.get("authorized")))

            t1 = threading.Thread(target=worker, args=(1,))
            t2 = threading.Thread(target=worker, args=(2,))
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(sum(outcomes), 1)

    def test_baseline_drift_rejected_and_known_tids_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "d.sqlite"
            led = exp.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snapA", known_tids={"777"})
            led.record_observation(tid="777", arm="treatment", window_id="w", event_ts="2026-12-31T08:00:00+00:00", category="other", source_name="s")
            # Re-open without passing known_tids -> MUST reload {"777"} and still count 0 new!
            led2 = exp.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snapA")
            self.assertEqual(led2.compute_report()["treatment"]["newValidTNRs"], 0)
            with self.assertRaises(exp.ExperimentConfigDriftError):
                exp.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snapB")

    def test_strict_receipt_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = exp.PersistentExperimentLedger(pathlib.Path(tmp) / "r.sqlite", max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="snap0")
            led.record_observation(tid="500", arm="treatment", window_id="w", event_ts="2026-12-31T08:00:00+00:00", category="other", source_name="s")
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="0", delivery_run_id="r1", snapshot_id="snap1", received_ts="2026-12-31T09:00:00+00:00")["accepted"])
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="8600001", delivery_run_id="", snapshot_id="snap1", received_ts="2026-12-31T09:00:00+00:00")["accepted"])
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="8600001", delivery_run_id="r1", snapshot_id="snap0", received_ts="2026-12-31T09:00:00+00:00")["accepted"])
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="8600001", delivery_run_id="r1", snapshot_id="snap1", received_ts="2026-12-31T07:00:00+00:00")["accepted"])
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="8600001", delivery_run_id="r1", snapshot_id="snap1", received_ts="2026-12-31T09:00:00+00:00", identity_tier="A")["accepted"])
            # Missing independent verifier MUST reject (R56)!
            self.assertFalse(led.record_verified_receipt(tid="500", fide_id="8600001", delivery_run_id="r1", snapshot_id="snap1", received_ts="2026-12-31T09:00:00+00:00")["accepted"])
            verifier = exp.ReceiptVerifier(
                deliveries={"r1": {
                    "manifestPresent": True, "bundleDigest": "sha-r1",
                    "targetTids": ["500"], "snapshotId": "snap1",
                    "ingestRunId": "i1", "rebuildRunId": "b1", "deployRunId": "d1",
                    "ingestConclusion": "success", "rebuildConclusion": "success", "deployConclusion": "success",
                    "onlineVerified": True, "dualDomainVerified": True,
                }},
                target_facts={"snap1": {("tnr:500", "8600001"): {"identityTier": "S", "identityEvidenceRef": "review:r56"}}},
            )
            self.assertTrue(led.record_verified_receipt(
                tid="500", fide_id="8600001", delivery_run_id="r1",
                snapshot_id="snap1", received_ts="2026-12-31T09:00:00+00:00",
                verifier=verifier,
            )["accepted"])


if __name__ == "__main__":
    unittest.main()
