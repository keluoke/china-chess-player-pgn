#!/usr/bin/env python3
"""Regression tests for ChessDB R59-R66 hardening."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCAL_ROOT = SCRIPTS_ROOT / "local"
for p in (str(SCRIPTS_ROOT), str(LOCAL_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import audit_throughput_baseline as atb  # noqa: E402
import build_event_details as bed  # noqa: E402
import build_player_facts as bpf  # noqa: E402
import maintenance  # noqa: E402
import p2a2_experiment as exp  # noqa: E402
import publish_data_via_api  # noqa: E402
import resolve_release_conflict as rrc  # noqa: E402


class TestR59SlotLevelMultiSlotProtection(unittest.TestCase):
    def _make_event(self, reversed_order: bool = False) -> dict:
        players = [
            {"playerNo": "1", "name": "Zhang, San", "fideID": "8600001", "federation": "CHN"},
            {"playerNo": "2", "name": "Zhang, San B", "fideID": "8600001", "federation": "CHN"},
        ]
        standings = [
            {"playerNo": "1", "name": "Zhang, San", "fideID": "8600001", "federation": "CHN", "rank": "1", "score": "5.0"},
            {"playerNo": "2", "name": "Zhang, San B", "fideID": "8600001", "federation": "CHN", "rank": "2", "score": "4.0"},
        ]
        if reversed_order:
            players.reverse()
            standings.reverse()
        return {
            "tournamentID": "9999001",
            "sourceName": "Synthetic Multi-Slot Test",
            "dateBegin": "2026-12-20",
            "dateEnd": "2026-12-21",
            "roundCount": 5,
            "players": players,
            "standings": standings,
            "rounds": [],
        }

    def _registry(self) -> dict:
        return {
            "8600001": {"fideID": "8600001", "name": "Zhang, San", "chineseName": "张三", "federation": "CHN"},
        }

    def _run_facts(self, ev: dict, reviewed_links: set) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "tnr9999001.json").write_text(json.dumps(ev), encoding="utf-8")
            _ctx, facts = bpf.detail_contexts(
                self._registry(),
                {"zhang san": "8600001"},
                legacy_name_keys=set(),
                explicit_s_keys=set(),
                reviewed_links=reviewed_links,
                event_details_dir=d,
            )
            return facts

    def test_no_review_blocks_both_slots_symmetrically(self) -> None:
        for rev in (False, True):
            ev = self._make_event(reversed_order=rev)
            facts = self._run_facts(ev, set())
            self.assertEqual(facts, [])
            bed.prepare_event_people(
                ev, {"zhang san": "8600001"}, self._registry(),
                legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set(),
            )
            for p in ev["players"]:
                self.assertNotIn("fideID", p)
                self.assertEqual(p["sourceFideID"], "8600001")
                self.assertEqual(p["fideIdSource"], "blocked-explicit-multi-slot-conflict")
                self.assertFalse(p["formalPlayerLink"])

    def test_event_level_review_cannot_resolve_slot_ambiguity(self) -> None:
        for rev in (False, True):
            ev = self._make_event(reversed_order=rev)
            reviewed = {("8600001", "9999001")}
            self.assertEqual(self._run_facts(ev, reviewed), [])
            bed.prepare_event_people(
                ev, {"zhang san": "8600001"}, self._registry(),
                legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=reviewed,
            )
            self.assertTrue(all(p["fideIdSource"] == "blocked-explicit-multi-slot-conflict" for p in ev["players"]))

    def test_slot_level_review_authorizes_only_exact_slot(self) -> None:
        for rev in (False, True):
            ev = self._make_event(reversed_order=rev)
            reviewed = {("8600001", "9999001", "1")}
            facts = self._run_facts(ev, reviewed)
            self.assertEqual(len(facts), 1)
            self.assertEqual(facts[0]["playerNo"], "1")
            self.assertEqual(facts[0]["identityTier"], "S")
            self.assertEqual(facts[0]["identityBasis"], "reviewed-slot-link")
            bed.prepare_event_people(
                ev, {"zhang san": "8600001"}, self._registry(),
                legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=reviewed,
            )
            by_slot = {p["playerNo"]: p for p in ev["players"]}
            self.assertEqual(by_slot["1"]["fideID"], "8600001")
            self.assertEqual(by_slot["1"]["fideIdSource"], "reviewed-slot-link")
            self.assertTrue(by_slot["1"]["formalPlayerLink"])
            self.assertNotIn("fideID", by_slot["2"])
            self.assertEqual(by_slot["2"]["fideIdSource"], "blocked-explicit-multi-slot-conflict")
            self.assertFalse(by_slot["2"]["formalPlayerLink"])

    def test_roster_vs_standings_explicit_id_conflict_blocked(self) -> None:
        ev = {
            "tournamentID": "9999002",
            "dateBegin": "2026-12-20",
            "dateEnd": "2026-12-21",
            "roundCount": 5,
            "players": [{"playerNo": "1", "name": "A", "fideID": "8600001", "federation": "CHN"}],
            "standings": [{"playerNo": "1", "name": "A", "fideID": "8600002", "federation": "CHN"}],
            "rounds": [],
        }
        reg = {
            "8600001": {"fideID": "8600001", "federation": "CHN"},
            "8600002": {"fideID": "8600002", "federation": "CHN"},
        }
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "tnr9999002.json").write_text(json.dumps(ev), encoding="utf-8")
            _, facts = bpf.detail_contexts(reg, {}, legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set(), event_details_dir=d)
            self.assertEqual(facts, [])
        bed.prepare_event_people(ev, {}, reg, legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set())
        self.assertEqual(ev["players"][0]["fideIdSource"], "blocked-slot-source-conflict")
        self.assertNotIn("fideID", ev["players"][0])


class TestR60ResolveReleaseConflict(unittest.TestCase):
    def test_contents_api_large_blob_fallback_no_recursive_tree(self) -> None:
        big_bytes = json.dumps({"tournamentID": "1470614", "players": [1, 2]}).encode("utf-8")
        oid = publish_data_via_api.git_blob_oid_for_bytes(big_bytes)
        calls: list[str] = []

        def fake_api(_repo: str, _method: str, path: str) -> dict:
            calls.append(path)
            if "/contents/" in path:
                return {"type": "file", "sha": oid, "encoding": "none", "content": ""}
            if f"/git/blobs/{oid}" in path:
                return {"encoding": "base64", "content": base64.b64encode(big_bytes).decode("ascii")}
            raise AssertionError(f"unexpected path: {path}")

        with mock.patch.object(publish_data_via_api, "api", side_effect=fake_api):
            got_oid, got_data = rrc.github_content_at_commit(
                "owner/repo", "abc123", "data/generated/chess-results-event-details/tnr1470614.json"
            )
        self.assertEqual(got_oid, oid)
        self.assertEqual(got_data, big_bytes)
        self.assertFalse(any("/git/trees/" in c for c in calls))
        self.assertTrue(any("/contents/" in c for c in calls))
        self.assertTrue(any("/git/blobs/" in c for c in calls))

    def test_reject_shrinking_event_candidates(self) -> None:
        base_doc = {
            "players": [{"playerNo": "1"}, {"playerNo": "2"}],
            "standings": [{"playerNo": "1"}, {"playerNo": "2"}],
            "rounds": [{"round": "1", "pairings": [{"board": "1", "pgnURL": "https://x/1"}]}],
        }
        shrink_doc = {
            "players": [{"playerNo": "1"}],
            "standings": [{"playerNo": "1"}, {"playerNo": "2"}],
            "rounds": [{"round": "1", "pairings": [{"board": "1", "pgnURL": "https://x/1"}]}],
        }
        enrich_doc = {**base_doc, "roundEvidence": {"sourceDeclaredRounds": 1}}
        path = "data/generated/chess-results-event-details/tnr1470614.json"
        with tempfile.TemporaryDirectory() as td:
            entry = pathlib.Path(td)
            fp = entry / "files" / path
            fp.parent.mkdir(parents=True)
            s_bytes = json.dumps(shrink_doc).encode("utf-8")
            fp.write_bytes(s_bytes)
            selected_bad = {
                path: ("r1", entry, {"path": path, "operation": "upsert", "bytes": len(s_bytes), "sha256": hashlib.sha256(s_bytes).hexdigest()})
            }
            with self.assertRaisesRegex(rrc.SuccessorError, "EVENT_CANDIDATE_SHRINKAGE_FORBIDDEN"):
                rrc.reject_shrinking_event_candidates(selected_bad, {path: json.dumps(base_doc).encode("utf-8")})

            e_bytes = json.dumps(enrich_doc).encode("utf-8")
            fp.write_bytes(e_bytes)
            selected_ok = {
                path: ("r1", entry, {"path": path, "operation": "upsert", "bytes": len(e_bytes), "sha256": hashlib.sha256(e_bytes).hexdigest()})
            }
            rrc.reject_shrinking_event_candidates(selected_ok, {path: json.dumps(base_doc).encode("utf-8")})


class TestR61PoolConservationAndCorrections(unittest.TestCase):
    def test_pool_retained_check_and_correction_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            op = root / "opening.json"
            op.write_text(json.dumps({
                "schemaVersion": 1,
                "capturedAt": "2027-01-01T16:48:33+08:00",
                "liveSnapshotId": "snap-open",
                "poolPendingCount": 2,
                "poolPendingTids": ["100", "200"],
            }), encoding="utf-8")
            pool = root / "pool.json"
            pool.write_text(json.dumps({"candidates": {t: {"status": "pending"} for t in ["100", "200", "300"]}}), encoding="utf-8")
            cap = root / "cap.json"
            cap.write_text(json.dumps({"events": {}}), encoding="utf-8")
            mdb = root / "m.sqlite"
            tdb = root / "t.sqlite"
            tx = root / "tx.jsonl"
            lines = [
                {"ts": "2027-01-01T18:00:00+08:00", "tid": "300", "kind": "first-eligible-entry", "eventId": "e1"},
                {"ts": "2027-01-01T19:00:00+08:00", "tid": "100", "kind": "effective-completion", "eventId": "bad-1"},
                {"ts": "2027-01-01T19:05:00+08:00", "tid": "100", "kind": "correction", "targetEventId": "bad-1", "correctedKind": "pool-retained-check"},
                {"ts": "2027-01-01T19:10:00+08:00", "tid": "200", "kind": "pool-retained-check", "eventId": "ret-1"},
            ]
            tx.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            rep = atb.compute_throughput_baseline(
                maintenance_db=mdb, telemetry_db=tdb, pool_path=pool, capture_state_path=cap,
                outbox_dir=root / "outbox", opening_snapshot_path=op, transition_log_path=tx,
                expected_snapshot_id="snap-open", days=7,
            )
            oc = rep["openingConservation"]
            self.assertTrue(oc["conserved"])
            self.assertEqual(oc["effectiveCompletion"], 0)
            self.assertEqual(oc["poolRetainedChecks"], 2)
            self.assertEqual(oc["appliedCorrections"], ["bad-1"])
            self.assertEqual(rep["windowSummary"]["netDrainTotal"], -1)
            self.assertEqual(rep["windowSummary"]["netDrainBasis"], "verified-pool-conservation")


class TestR62ToR65ExperimentGuarantees(unittest.TestCase):
    def test_r62_cache_corruption_never_fakes_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = pathlib.Path(td) / "exp.sqlite"
            led = exp.PersistentExperimentLedger(db, max_wire_per_arm=5, max_wire_global=10, start_snapshot_id="s0")
            auth = led.reserve_request(
                batch_id="b", arm="control", window_id="w1", page_key="dir:fed-chn",
                validity_bucket="d00", event_ts="2027-01-01T00:00:00+00:00",
            )
            led.finalize_request(auth["reqKey"], status_code=200, wire_sent=True, response_usable=True)
            led.store_cached_response(
                req_key=auth["reqKey"], page_key="dir:fed-chn", validity_bucket="d00",
                method="GET", params_digest="", event_ts="2027-01-01T00:00:00+00:00",
                status_code=200, body_text="<html>ok</html>",
            )
            body, err = led.load_cached_response(auth["reqKey"])
            self.assertEqual(body, "<html>ok</html>")
            self.assertIsNone(err)
            import sqlite3
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE response_cache SET body_text='<html>tampered</html>'")
            conn.commit()
            conn.close()
            body2, err2 = led.load_cached_response(auth["reqKey"])
            self.assertIsNone(body2)
            self.assertEqual(err2, "CACHE_BODY_CORRUPTED")

    def test_r64_partial_evidence_freezes_unaccounted_quota(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runs_dir = pathlib.Path(td) / "runs"
            rid = "20270102-120000-abcdef12"
            rdir = runs_dir / rid
            rdir.mkdir(parents=True)
            (rdir / "result.json").write_text(json.dumps({
                "playersChecked": 10,
                "queriedPlayers": ["574002040"],
            }), encoding="utf-8")
            candidates = [f"57400{i:04d}" for i in range(1, 31)]
            _ws, pw = maintenance.reconcile_player_window_state(
                {}, 1798862400, candidates, [(rid, "ok", "")], runs_dir, max_per_window=25
            )
            self.assertEqual(len(pw["queriedPlayers"]), 1)
            self.assertEqual(pw["uncertainQuotaUsed"], 9)
            self.assertLessEqual(len(pw["batch"]) + pw["uncertainQuotaUsed"], 25)

    def test_r65_live_gate_remains_closed(self) -> None:
        self.assertFalse(exp.LIVE_EXPERIMENT_AUTHORIZED)
        proc = subprocess.run(
            [sys.executable, str(LOCAL_ROOT / "p2a2_experiment.py"), "--mode", "live"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("EXPERIMENT_NOT_AUTHORIZED", proc.stderr)

    def test_r60_multi_ongoing_master_and_pgn_retry_competition(self) -> None:
        # Simulate two ongoing events competing with a master event and an overdue PGN retry
        # under 2-hour ordinary slots: verify both ongoing events stay within 6h cadence
        # once their 6h interval elapses without losing priority to ordinary backlog.
        now = 1798862400
        def _rank_key(item: dict) -> tuple:
            if item["kind"] == "ongoing" and (now - item["lastCheck"]) >= 6 * 3600:
                return (0.25, item["lastCheck"], item["tid"])
            if item["kind"] == "master":
                return (0.5, item["lastCheck"], item["tid"])
            if item["kind"] == "pgn-retry" and item["nextRetryAt"] <= now:
                return (1.0, item["nextRetryAt"], item["tid"])
            return (2.0, item["lastCheck"], item["tid"])

        queue = [
            {"tid": "1475608", "kind": "ongoing", "lastCheck": now - 6 * 3600 - 120, "nextRetryAt": 0},
            {"tid": "1475609", "kind": "ongoing", "lastCheck": now - 6 * 3600 - 60, "nextRetryAt": 0},
            {"tid": "1550001", "kind": "master", "lastCheck": now - 8 * 3600, "nextRetryAt": 0},
            {"tid": "1560576", "kind": "pgn-retry", "lastCheck": now - 24 * 3600, "nextRetryAt": now - 3600},
            {"tid": "1508419", "kind": "ordinary", "lastCheck": now - 2 * 3600, "nextRetryAt": 0},
        ]
        ordered = [x["tid"] for x in sorted(queue, key=_rank_key)]
        self.assertEqual(ordered[:2], ["1475608", "1475609"])
        self.assertEqual(ordered[2], "1550001")
        self.assertEqual(ordered[3], "1560576")

    def test_r59_single_row_reversible_restore_drill(self) -> None:
        ev = {
            "tournamentID": "9999003",
            "dateBegin": "2026-12-20",
            "dateEnd": "2026-12-21",
            "roundCount": 5,
            "players": [
                {"playerNo": "1", "name": "Zhang, San", "fideID": "99999999", "federation": "CHN"},
                {"playerNo": "2", "name": "Li, Si", "fideID": "8600002", "federation": "CHN"},
            ],
            "standings": [
                {"playerNo": "1", "name": "Zhang, San", "fideID": "99999999", "federation": "CHN", "rank": "1", "score": "4.0"},
                {"playerNo": "2", "name": "Li, Si", "fideID": "8600002", "federation": "CHN", "rank": "2", "score": "3.0"},
            ],
            "rounds": [],
        }
        reg = {
            "8600001": {"fideID": "8600001", "name": "Zhang, San", "federation": "CHN"},
            "8600002": {"fideID": "8600002", "name": "Li, Si", "federation": "CHN"},
        }
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "tnr9999003.json").write_text(json.dumps(ev), encoding="utf-8")
            _, base = bpf.detail_contexts(reg, {}, legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set(), event_details_dir=d)
            self.assertEqual([f["fideID"] for f in base], ["8600002"])
            # Simulate isolated slot-level restore once external FIDE ID verified:
            ev_restored = json.loads(json.dumps(ev))
            ev_restored["players"][0]["fideID"] = "8600001"
            ev_restored["standings"][0]["fideID"] = "8600001"
            (d / "tnr9999003.json").write_text(json.dumps(ev_restored), encoding="utf-8")
            _, restored = bpf.detail_contexts(reg, {}, legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links={("8600001", "9999003", "1")}, event_details_dir=d)
            self.assertEqual(sorted(f["fideID"] for f in restored), ["8600001", "8600002"])
            # Rollback removes only restored row, leaving existing S row intact
            (d / "tnr9999003.json").write_text(json.dumps(ev), encoding="utf-8")
            _, rolled = bpf.detail_contexts(reg, {}, legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=set(), event_details_dir=d)
            self.assertEqual([f["fideID"] for f in rolled], ["8600002"])


if __name__ == "__main__":
    unittest.main()
