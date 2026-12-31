#!/usr/bin/env python3
"""Tests for R22 business-diff normalization & R24 fail-closed budget binding."""

from __future__ import annotations

import copy
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import fetch_event_pgn as fep  # noqa: E402
import source_http  # noqa: E402
import sync_chess_results_event as sce  # noqa: E402


class R22BusinessDiffTests(unittest.TestCase):
    def test_1573407_mirror_node_and_volatile_changes_skip_publish(self) -> None:
        existing = {
            "schemaVersion": 2,
            "parserVersion": "chess-results-v9",
            "tournamentID": "1573407",
            "captureStatus": "complete",
            "fetchedAt": "2026-12-27T20:16:38+00:00",
            "fideEventID": "517573",
            "sourceRefs": [{"source": "Chess-Results", "tournamentID": "1573407", "url": "https://S3.chess-results.com/tnr1573407.aspx?lan=1&art=1&zeilen=99999&SNode=S0"}],
            "players": [{"playerNo": "1", "name": "A", "fideID": "8600001"}],
            "standings": [{"rank": "1", "playerNo": "1", "score": "1"}],
            "rounds": [{
                "round": 2,
                "sourceURL": "https://S2.chess-results.com/tnr1573407.aspx?lan=1&art=2&zeilen=99999&rd=2&SNode=S0",
                "pairings": [{"board": "1", "white": {"playerNo": "1"}, "black": {"playerNo": "2"}, "result": "1-0"}],
            }],
            "evidence": {"startingRankURL": "https://S3.chess-results.com/tnr1573407.aspx?art=0"},
            "sourceSnapshots": [{"kind": "r2", "sha256": "a" * 64}],
        }
        fresh = copy.deepcopy(existing)
        fresh["fetchedAt"] = "2026-12-31T02:23:02+00:00"
        fresh["sourceRefs"][0]["url"] = "https://S2.chess-results.com/tnr1573407.aspx?lan=1&art=1&zeilen=99999&SNode=S1"
        fresh["rounds"][0]["sourceURL"] = "https://S1.chess-results.com/tnr1573407.aspx?lan=1&art=2&zeilen=99999&rd=2&SNode=S2"
        fresh["evidence"] = {"startingRankURL": "https://S1.chess-results.com/tnr1573407.aspx?art=0"}
        fresh["sourceSnapshots"] = [{"kind": "r2", "sha256": "b" * 64}]
        _, changed = sce.merge_event_payload(existing, fresh)
        self.assertFalse(changed)

        # Real business change (new round) MUST still trigger publish
        fresh_biz = copy.deepcopy(fresh)
        fresh_biz["rounds"].append({
            "round": 3,
            "sourceURL": "https://S1.chess-results.com/tnr1573407.aspx?lan=1&art=2&rd=3",
            "pairings": [],
        })
        _, changed_biz = sce.merge_event_payload(existing, fresh_biz)
        self.assertTrue(changed_biz)

    def test_write_event_attempt_skips_timestamp_only_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "attempts"
            priv = pathlib.Path(tmp) / "pgn-check-state.json"
            outcome = {"status": "not-published", "errorCode": "FIDE_EVENT_PGN_NOT_PUBLISHED", "via": "fide-event-id", "fideEventID": "517573"}
            self.assertTrue(fep.write_event_attempt(root, "1573407", "2026-12-30T14:59:52+00:00", outcome, private_state_path=priv))
            self.assertFalse(fep.write_event_attempt(root, "1573407", "2026-12-31T02:24:04+00:00", outcome, private_state_path=priv))
            self.assertIn("2026-12-31T02:24:04+00:00", priv.read_text(encoding="utf-8"))
            self.assertIn("2026-12-30T14:59:52+00:00", (root / "tnr1573407.json").read_text(encoding="utf-8"))


class R24BudgetBindingTests(unittest.TestCase):
    def test_validation_and_experiment_fail_closed_without_budget_config(self) -> None:
        source_http.reset_blocked_before_send_count()
        for run_class in ("validation", "experiment"):
            with mock.patch.dict(os.environ, {"CHINA_CHESS_RUN_CLASS": run_class, "CHINA_CHESS_BUDGET_FILE": "", "CHINA_CHESS_BUDGET_MAX": ""}):
                with self.assertRaises(source_http.SourceHTTPError) as ctx:
                    source_http._reserve_shared_budget("chess-results", "https://chess-results.com/", "GET")
                self.assertEqual(ctx.exception.code, "BUDGET_CONFIG_REQUIRED")
        self.assertEqual(source_http.blocked_before_send_count(), 2)

    def test_experiment_exhausted_increments_blocked_before_send(self) -> None:
        source_http.reset_blocked_before_send_count()
        with tempfile.TemporaryDirectory() as tmp:
            bf = pathlib.Path(tmp) / "budget.json"
            bf.write_text('{"schemaVersion":1,"campaign":"exp","maxRequests":1,"used":1}', encoding="utf-8")
            with mock.patch.dict(os.environ, {"CHINA_CHESS_RUN_CLASS": "experiment", "CHINA_CHESS_BUDGET_FILE": str(bf), "CHINA_CHESS_BUDGET_MAX": "1"}):
                with self.assertRaises(source_http.SourceHTTPError) as ctx:
                    source_http._reserve_shared_budget("chess-results", "https://chess-results.com/", "GET")
                self.assertEqual(ctx.exception.code, "VISIT_BUDGET_EXHAUSTED")
        self.assertEqual(source_http.blocked_before_send_count(), 1)


if __name__ == "__main__":
    unittest.main()
