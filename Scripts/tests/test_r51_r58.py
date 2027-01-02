"""Regression suite for ChessDB R51–R58 hardening."""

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

import audit_throughput_baseline as atb
import build_event_catalog as bec
import build_event_details as bed
import build_master_series_summary as bmss
import build_player_facts as bpf
import maintenance
import p2a2_experiment as exp
import validate_snapshot_consistency as vsc


class TestR51StatusConsistencyAndAssets(unittest.TestCase):
    def test_mapping_only_event_propagates_detail_replay_and_status(self) -> None:
        detail = {
            "path": "data/index/event-details/tnr759984.json",
            "standingCount": 195,
            "pgnAvailability": "not-published",
            "pgnSourceStatus": "not-published",
            "replayCoverage": {"version": 1, "code": "none", "label": "赛果完整 · 来源未公开棋谱"},
            "eventStatus": {"eventLifecycle": "finished", "standingsFinal": True, "standingsThroughRound": 9},
            "eventComplete": False,
        }
        ev = bec.build_mapping_only_event(
            "chess-results",
            "759984",
            {"chineseName": "2023年全国国际象棋棋协大师赛（南京站）男子一级棋士组"},
            {"year": "2023", "station": "南京站", "group_code": "LEVEL_1_M"},
            detail,
        )
        self.assertEqual(ev["replayCoverage"]["label"], "赛果完整 · 来源未公开棋谱")
        self.assertEqual(ev["eventStatus"]["standingsThroughRound"], 9)
        pub = bec.public_event(ev, "chess-association-master", {"year": "2023", "station": "南京站", "group_code": "LEVEL_1_M"})
        self.assertIsNotNone(pub)
        self.assertTrue(pub["standingsFinal"])
        self.assertEqual(pub["standingsThroughRound"], 9)
        self.assertFalse(pub["standingsLagging"])
        self.assertEqual(pub["replayCoverage"]["label"], "赛果完整 · 来源未公开棋谱")

    def test_public_event_missing_detail_uses_none_status(self) -> None:
        ev = bec.build_mapping_only_event("chess-results", "999999", {"chineseName": "测试赛事"}, {"year": "2025"}, {})
        pub = bec.public_event(ev, "other", {})
        self.assertIsNotNone(pub)
        self.assertIsNone(pub["eventStatus"])
        self.assertIsNone(pub["standingsFinal"])
        self.assertIsNone(pub["standingsLagging"])
        self.assertIsNone(pub["standingsThroughRound"])

    def test_classify_raw_event_suppresses_unverified_final_round(self) -> None:
        payload_1501582 = {
            "dateEnd": "2026-09-20",
            "roundCount": 6,
            "rounds": [{"round": r} for r in range(1, 7)],
            "roundEvidence": {
                "sourceDeclaredRounds": 7,
                "poolPlannedRounds": 7,
                "standingsThroughRound": 6,
                "standingsLagging": False,
                "emptyOrUnplayedRounds": [7],
                "officialFinished": False,
                "probeErrors": [],
            },
        }
        st = bpf.classify_raw_event_standings_status(payload_1501582, reference_date=dt.date(2027, 1, 1))
        self.assertEqual(st["eventLifecycle"], "unverified-final-round")
        self.assertFalse(st["standingsFinal"])
        self.assertEqual(st["standingsThroughRound"], 6)

    def test_master_series_summary_propagates_status_fields(self) -> None:
        row = bmss.group_row(
            {"tournamentID": "759984", "station": "南京站", "groupLabel": "男子一级棋士组", "year": 2023},
            {
                "pgnIngestStatus": "not-published",
                "replayCoverage": {"version": 1, "code": "none", "label": "赛果完整 · 来源未公开棋谱"},
                "eventStatus": {"eventLifecycle": "finished", "standingsFinal": True, "standingsThroughRound": 9},
                "resultsStatus": "results-complete",
                "counts": {"players": 195, "roundsExpected": 9, "playedGames": 855, "archivedGames": 0},
            },
        )
        self.assertTrue(row["standingsFinal"])
        self.assertEqual(row["standingsThroughRound"], 9)
        self.assertFalse(row["standingsLagging"])

    def test_asset_version_hashes_match_current_files(self) -> None:
        self.assertEqual(vsc.asset_version_errors(), [])


class TestR52LegacyVsNewIdentityGate(unittest.TestCase):
    def _build_fixture(self, tmp: pathlib.Path, players: list[dict], *, legacy_a=None, legacy_s=None, reviewed=None):
        det = tmp / "tnr990001.json"
        det.write_text(json.dumps({
            "tournamentID": "990001",
            "sourceName": "New Test Event",
            "dateBegin": "2026-12-01",
            "dateEnd": "2026-12-02",
            "roundCount": 1,
            "players": players,
            "standings": [{"playerNo": p["playerNo"], "rank": "1", "score": "1"} for p in players],
            "rounds": [],
        }))
        registry = {
            "8600001": {"fideID": "8600001", "name": "Zhang San", "federation": "CHN"},
            "8600002": {"fideID": "8600002", "name": "Li Si", "federation": "CHN"},
        }
        names = {"zhangsan": "8600001", "lisi": "8600002"}
        _ctx, facts = bpf.detail_contexts(
            registry,
            names,
            legacy_name_keys=set(legacy_a or ()),
            explicit_s_keys=set(legacy_s or ()),
            reviewed_links=set(reviewed or ()),
            event_details_dir=tmp,
            reference_date=dt.date(2027, 1, 1),
        )
        return facts

    def test_four_new_event_counterexamples_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            # Case A: no ID, same name, same fed
            # Case B: no ID, same name, diff fed
            # Case C: non-registry explicit ID, same name
            # Case D: known registry explicit ID, diff fed
            players = [
                {"playerNo": "1", "name": "Zhang San", "federation": "CHN"},
                {"playerNo": "2", "name": "Li Si", "federation": "USA"},
                {"playerNo": "3", "name": "Zhang San", "fideID": "99999999", "federation": "CHN"},
                {"playerNo": "4", "name": "Li Si", "fideID": "8600002", "federation": "USA"},
            ]
            facts = self._build_fixture(tp, players)
            self.assertEqual(facts, [])

    def test_exact_legacy_retained_and_reviewed_s_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            players = [
                {"playerNo": "1", "name": "Zhang San", "federation": "CHN"},
                {"playerNo": "2", "name": "Wang Wu", "federation": "CHN"},
                {"playerNo": "3", "name": "Li Si", "fideID": "8600002", "federation": "CHN"},
            ]
            facts = self._build_fixture(
                tp, players,
                legacy_a={("990001", "1", "8600001")},
                reviewed={("8600002", "990001")},
            )
            by_fid = {f["fideID"]: f for f in facts}
            self.assertEqual(by_fid["8600001"]["playerNo"], "1")
            self.assertTrue(by_fid["8600001"]["legacyRetained"])
            self.assertEqual(by_fid["8600001"]["identityTier"], "A")
            self.assertEqual(by_fid["8600002"]["identityTier"], "S")
            self.assertNotIn("legacyRetained", by_fid["8600002"])

    def test_prepare_event_people_blocks_non_registry_and_unconfirmed_names(self) -> None:
        payload = {
            "tournamentID": "990001",
            "players": [
                {"playerNo": "1", "name": "Zhang San", "fideID": "99999999", "federation": "CHN"},
                {"playerNo": "2", "name": "Zhang San", "federation": "CHN"},
                {"playerNo": "3", "name": "Li Si", "fideID": "8600002", "federation": "USA"},
            ],
            "standings": [],
            "rounds": [],
        }
        registry = {
            "8600001": {"fideID": "8600001", "name": "Zhang San", "federation": "CHN"},
            "8600002": {"fideID": "8600002", "name": "Li Si", "federation": "CHN"},
        }
        bed.prepare_event_people(
            payload, {"zhangsan": "8600001", "lisi": "8600002"}, registry,
            tournament_id="990001", legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set(),
        )
        self.assertEqual(payload["players"][0]["fideIdSource"], "blocked-non-registry-explicit-id")
        self.assertEqual(payload["players"][1]["fideIdSource"], "blocked-unconfirmed-name-match")
        self.assertNotIn("fideID", payload["players"][1])
        self.assertEqual(payload["players"][2]["fideIdSource"], "blocked-explicit-federation-conflict")
        self.assertNotIn("fideID", payload["players"][2])


class TestR53WindowRecoveryAndPriority(unittest.TestCase):
    def test_recovers_checkedAt_and_evidence_store_with_zero_extra_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            ev_db = tp / "index.sqlite"
            con = sqlite3.connect(str(ev_db))
            con.execute("CREATE TABLE records (source_type TEXT, page_kind TEXT, run_id TEXT, target_id TEXT)")
            for i in range(25):
                con.execute("INSERT INTO records VALUES ('chess-results-player-search','search-result',?,?)",
                            ("r1" if i < 10 else ("r2" if i < 20 else "r3"), f"574000{i:03d}"))
            con.commit(); con.close()
            _ws, pw = maintenance.reconcile_player_window_state(
                {}, 1798758000, [f"999000{i:03d}" for i in range(25)],
                [("r1", "ok", ""), ("r2", "ok", ""), ("r3", "ok", "")],
                tp / "missing_runs", max_per_window=25, player_history={}, evidence_db_path=ev_db,
            )
            self.assertEqual(len(pw["queriedPlayers"]), 25)
            self.assertEqual(pw["completedOffsets"], [0, 10, 20])
            self.assertEqual(pw["uncertainQuotaUsed"], 0)

    def test_missing_evidence_freezes_uncertain_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            _ws, pw = maintenance.reconcile_player_window_state(
                {}, 1798758000, [f"999000{i:03d}" for i in range(25)],
                [("r1", "ok", ""), ("r2", "ok", ""), ("r3", "ok", "")],
                tp / "missing_runs", max_per_window=25, player_history={},
            )
            self.assertEqual(pw["uncertainQuotaUsed"], 30)
            self.assertEqual(pw["completedOffsets"], [0, 10, 20])

    def test_deferred_lock_busy_never_consumes_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = pathlib.Path(tmp)
            _ws, pw = maintenance.reconcile_player_window_state(
                {}, 1798758000, [f"999000{i:03d}" for i in range(25)],
                [("", "deferred", "COLLECTOR_BUSY")],
                tp / "missing_runs", max_per_window=25, player_history={},
            )
            self.assertEqual(pw["uncertainQuotaUsed"], 0)
            self.assertEqual(pw["completedOffsets"], [])

    def test_ongoing_event_outranks_starved_pgn_retry(self) -> None:
        # 2027-01-01 16:00 +08:00, inside 2026-12-27..2027-01-05 ongoing window
        now_ts = 1_798_790_400
        now_dt = dt.datetime.fromtimestamp(now_ts, tz=maintenance.ZONE)
        pool = {
            "1560576": {"status": "pending", "date": "2026-12-01", "fideIDs": ["1"], "eventName": "PGN Retry Event"},
            "1475608": {"status": "pending", "date": "2027-01-05", "dateBegin": "2026-12-27", "rounds": 9, "fideIDs": ["2"], "eventName": "Ongoing Cup"},
        }
        cap = {
            "1560576": {"status": "retry-wait", "errorCode": "PGN_COLLECTION_INCOMPLETE", "updatedAt": "2026-12-30T00:00:00+00:00", "nextRetryAt": "2026-12-30T01:00:00+00:00"},
            "1475608": {"status": "complete", "dateBegin": "2026-12-27", "dateEnd": "2027-01-05", "lastSourceCheckAt": "2026-12-31T00:00:00+00:00"},
        }
        # Case 1: unpublished active ongoing event
        q1, skipped1 = maintenance.select_event_queue(
            pool, {"1560576"}, cap, set(), lambda _k: (0, "", ""),
            now_ts, now_dt, pathlib.Path("/tmp/nonexistent-q"),
        )
        self.assertEqual(min(q1)[2], "1475608")
        self.assertEqual(min(q1)[0], 0.25)
        self.assertEqual(skipped1["reasons"]["1475608"], "ongoing-started")
        self.assertEqual(skipped1["reasons"]["1560576"], "pgn-retry")

        # Case 2: published active ongoing event with round_gap=True (e.g. 5r published vs 9r planned)
        q2, skipped2 = maintenance.select_event_queue(
            pool, {"1560576", "1475608"}, cap, set(), lambda _k: (0, "", ""),
            now_ts, now_dt, pathlib.Path("/tmp/nonexistent-q"),
            published_meta={"1475608": {"rounds": 5}},
        )
        self.assertEqual(min(q2)[2], "1475608")
        self.assertEqual(min(q2)[0], 0.25)
        self.assertEqual(skipped2["reasons"]["1475608"], "round-gap")


class TestR54ChronologicalBacklogReplay(unittest.TestCase):
    def _run_audit(self, tp: pathlib.Path, op: dict, tx_lines: list[dict], cur_pending: list[str], *, expected_snap=None):
        mdb = tp / "m.sqlite"
        tdb = tp / "t.sqlite"
        pool = tp / "pool.json"
        cap = tp / "cap.json"
        ob = tp / "outbox"
        ob.mkdir(exist_ok=True)
        pool.write_text(json.dumps({"candidates": {t: {"status": "pending"} for t in cur_pending}}))
        cap.write_text(json.dumps({"events": {}}))
        op_p = tp / "open.json"
        op_p.write_text(json.dumps(op))
        tx_p = tp / "tx.jsonl"
        tx_p.write_text("\n".join(json.dumps(x) for x in tx_lines) + "\n")
        return atb.compute_throughput_baseline(
            maintenance_db=mdb, telemetry_db=tdb, pool_path=pool, capture_state_path=cap,
            outbox_dir=ob, opening_snapshot_path=op_p, transition_log_path=tx_p,
            expected_snapshot_id=expected_snap,
            now_dt=dt.datetime(2027, 1, 1, 18, 0, tzinfo=atb.ZONE),
        )

    def test_missing_snapshot_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rep = self._run_audit(
                pathlib.Path(tmp),
                {"capturedAt": "2027-01-01T10:00:00+08:00", "poolPendingTids": ["1"]},
                [], ["1"], expected_snap="snap-1",
            )
            self.assertEqual(rep["openingConservation"]["openingStatus"], "invalid")
            self.assertFalse(rep["openingConservation"]["conserved"])
            self.assertIn("missing-snapshotId", rep["openingConservation"]["validationErrors"])

    def test_complete_then_redue_and_out_of_order_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx = [
                # Out of order: re-due listed before completion
                {"ts": "2027-01-01T14:00:00+08:00", "tid": "100", "kind": "re-due", "cycle": 2, "eventId": "e2"},
                {"ts": "2027-01-01T12:00:00+08:00", "tid": "100", "kind": "effective-completion", "cycle": 1, "eventId": "e1"},
                # Duplicate business event
                {"ts": "2027-01-01T12:00:00+08:00", "tid": "100", "kind": "effective-completion", "cycle": 1, "eventId": "e1"},
                # Enter then complete within window
                {"ts": "2027-01-01T11:00:00+08:00", "tid": "200", "kind": "first-eligible-entry", "cycle": 1, "eventId": "e3"},
                {"ts": "2027-01-01T15:00:00+08:00", "tid": "200", "kind": "effective-completion", "cycle": 1, "eventId": "e4"},
            ]
            rep = self._run_audit(
                pathlib.Path(tmp),
                {"capturedAt": "2027-01-01T10:00:00+08:00", "liveSnapshotId": "snap-1", "poolPendingTids": ["100"]},
                tx, ["100"], expected_snap="snap-1",
            )
            oc = rep["openingConservation"]
            self.assertTrue(oc["conserved"])
            self.assertEqual(oc["effectiveCompletion"], 2)
            self.assertEqual(oc["reDue"], 1)
            self.assertEqual(oc["firstEligibleEntry"], 1)
            self.assertEqual(oc["dedupedDuplicateEvents"], 1)
            self.assertEqual(oc["unexplainedEnteredTids"], [])

    def test_equal_count_tid_swap_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rep = self._run_audit(
                pathlib.Path(tmp),
                {"capturedAt": "2027-01-01T10:00:00+08:00", "liveSnapshotId": "snap-1", "poolPendingTids": ["100"]},
                [], ["999"], expected_snap="snap-1",
            )
            oc = rep["openingConservation"]
            self.assertFalse(oc["conserved"])
            self.assertEqual(oc["unexplainedEnteredTids"], ["999"])
            self.assertEqual(oc["unexplainedExitedTids"], ["100"])


class TestR55R56LedgerAndVerifier(unittest.TestCase):
    def test_isolated_verify_passes_all_r55_r56_r57_gates(self) -> None:
        rep = exp.run_isolated_verify()
        self.assertFalse(rep["liveAuthorized"])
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


if __name__ == "__main__":
    unittest.main()
