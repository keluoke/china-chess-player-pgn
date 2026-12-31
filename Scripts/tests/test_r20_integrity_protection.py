#!/usr/bin/env python3
"""Comprehensive regression tests for R20 integrity & reviewed-revision protection."""

from __future__ import annotations

import copy
import pathlib
import sys
import unittest

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import fetch_event_pgn as fep  # noqa: E402
import sync_chess_results_event as sce  # noqa: E402


def _base_event() -> dict:
    return {
        "schemaVersion": 2,
        "parserVersion": "chess-results-v9",
        "tournamentID": "1571719",
        "captureStatus": "complete",
        "fideEventID": "473232",
        "dateBegin": "2026-12-23",
        "dateEnd": "2026-12-29",
        "players": [
            {"playerNo": "1", "name": "Alice", "fideID": "8600001"},
            {"playerNo": "2", "name": "Bob", "fideID": "8600002"},
            {"playerNo": "3", "name": "Carol", "fideID": "8600003"},
        ],
        "standings": [
            {"rank": "1", "playerNo": "1", "score": "1"},
            {"rank": "2", "playerNo": "2", "score": "1"},
            {"rank": "3", "playerNo": "3", "score": "0"},
        ],
        "rounds": [
            {
                "round": 1,
                "sourceURL": "https://s3.chess-results.com/tnr1571719.aspx?lan=1&art=2&rd=1&SNode=S0",
                "pairings": [
                    {
                        "board": "1",
                        "white": {"playerNo": "1", "name": "Alice"},
                        "black": {"playerNo": "2", "name": "Bob"},
                        "result": "1-0",
                        "hasPGN": True,
                        "pgnURL": "https://s3.chess-results.com/g1.pgn",
                    },
                    {
                        "board": "2",
                        "white": {"playerNo": "3", "name": "Carol"},
                        "black": {"playerNo": "", "name": "bye"},
                        "result": "1",
                        "hasPGN": False,
                    },
                ],
            },
        ],
    }


class R20IntegrityProtectionTests(unittest.TestCase):
    def test_positive_growth_unknown_fill_and_standings_reorder(self) -> None:
        base = _base_event()
        base["rounds"][0]["pairings"][0]["result"] = "*"
        fresh = copy.deepcopy(base)
        fresh["rounds"][0]["pairings"][0]["result"] = "1-0"
        fresh["rounds"].append({
            "round": 2,
            "sourceURL": "https://s2.chess-results.com/tnr1571719.aspx?lan=1&art=2&rd=2&SNode=S0",
            "pairings": [{
                "board": "1",
                "white": {"playerNo": "2", "name": "Bob"},
                "black": {"playerNo": "1", "name": "Alice"},
                "result": "0-1",
            }],
        })
        fresh["standings"] = [
            {"rank": "1", "playerNo": "2", "score": "2"},
            {"rank": "2", "playerNo": "1", "score": "1"},
            {"rank": "3", "playerNo": "3", "score": "0"},
        ]
        _, changed = sce.merge_event_payload(base, fresh)
        self.assertTrue(changed)

    def test_single_to_two_player_transition_allowed(self) -> None:
        base = _base_event()
        fresh = copy.deepcopy(base)
        fresh["players"].append({"playerNo": "4", "name": "Dave", "fideID": "8600004"})
        fresh["standings"].append({"rank": "4", "playerNo": "4", "score": "0"})
        fresh["rounds"][0]["pairings"][1] = {
            "board": "2",
            "white": {"playerNo": "3", "name": "Carol"},
            "black": {"playerNo": "4", "name": "Dave"},
            "result": "1-0",
        }
        _, changed = sce.merge_event_payload(base, fresh)
        self.assertTrue(changed)

    def test_blocks_fide_id_and_event_id_replacement(self) -> None:
        base = _base_event()
        f1 = copy.deepcopy(base)
        f1["players"][0]["fideID"] = "9999999"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f1)

        f2 = copy.deepcopy(base)
        f2["fideEventID"] = "999999"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f2)

    def test_blocks_result_reversal_board_change_and_bye_replacement(self) -> None:
        base = _base_event()
        f_rev = copy.deepcopy(base)
        f_rev["rounds"][0]["pairings"][0]["result"] = "0-1"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f_rev)

        f_board = copy.deepcopy(base)
        f_board["rounds"][0]["pairings"][0]["board"] = "5"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f_board)

        f_bye = copy.deepcopy(base)
        f_bye["players"].append({"playerNo": "4", "name": "Dave", "fideID": "8600004"})
        f_bye["standings"].append({"rank": "4", "playerNo": "4", "score": "0"})
        f_bye["rounds"][0]["pairings"][1] = {
            "board": "2",
            "white": {"playerNo": "4", "name": "Dave"},
            "black": {"playerNo": "", "name": "bye"},
            "result": "1",
        }
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f_bye)

    def test_reviewed_revision_requires_exact_scope_and_baseline(self) -> None:
        base = _base_event()
        fresh = copy.deepcopy(base)
        fresh["rounds"][0]["pairings"][0]["result"] = "0-1"
        sha = sce._canonical_event_sha256(base)

        # Wrong tournament ID
        with self.assertRaises(sce.EventCaptureError) as ctx:
            sce.merge_event_payload(base, fresh, reviewed_revision={
                "tournamentID": "9999999",
                "baselineSha256": sha,
                "approvedDiffs": [{"kind": "result-reversed-or-changed", "key": "r1:1,2"}],
                "reason": "arbiter correction",
                "reviewedBy": "maintainer",
            })
        self.assertEqual(ctx.exception.code, "REVIEWED_REVISION_INVALID")

        # Baseline drift
        with self.assertRaises(sce.EventCaptureError) as ctx2:
            sce.merge_event_payload(base, fresh, reviewed_revision={
                "tournamentID": "1571719",
                "baselineSha256": "0" * 64,
                "approvedDiffs": [{"kind": "result-reversed-or-changed", "key": "r1:1,2"}],
                "reason": "arbiter correction",
                "reviewedBy": "maintainer",
            })
        self.assertEqual(ctx2.exception.code, "REVIEWED_REVISION_BASELINE_DRIFT")

        # Extra unapproved diff
        fresh_extra = copy.deepcopy(fresh)
        fresh_extra["fideEventID"] = "111111"
        with self.assertRaises(sce.EventCaptureError) as ctx3:
            sce.merge_event_payload(base, fresh_extra, reviewed_revision={
                "tournamentID": "1571719",
                "baselineSha256": sha,
                "approvedDiffs": [{"kind": "result-reversed-or-changed", "key": "r1:1,2"}],
                "reason": "arbiter correction",
                "reviewedBy": "maintainer",
            })
        self.assertEqual(ctx3.exception.code, "REVIEWED_REVISION_EXTRA_DIFF")

        # Valid scoped proof passes
        merged, changed = sce.merge_event_payload(base, fresh, reviewed_revision={
            "tournamentID": "1571719",
            "baselineSha256": sha,
            "approvedDiffs": [{"kind": "result-reversed-or-changed", "key": "r1:1,2"}],
            "reason": "arbiter correction",
            "reviewedBy": "maintainer",
        })
        self.assertTrue(changed)
        self.assertEqual(merged["rounds"][0]["pairings"][0]["result"], "0-1")

    def test_pgn_move_prefix_extension_allowed_divergence_and_truncation_blocked(self) -> None:
        old_pgn = (
            '[Event "Open"]\n[Round "8"]\n[Board "18"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n'
            '1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 *\n'
        )
        extended = (
            '[Event "Open"]\n[Round "8"]\n[Board "18"]\n[White "A"]\n[Black "B"]\n[Result "1-0"]\n\n'
            '1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6 1-0\n'
        )
        self.assertEqual(fep.check_pgn_move_prefix_regression(old_pgn, extended), [])

        diverged = (
            '[Event "Open"]\n[Round "8"]\n[Board "18"]\n[White "A"]\n[Black "B"]\n[Result "1-0"]\n\n'
            '1. e4 c5 2. Nf3 Nc6 3. Bb5 a6 1-0\n'
        )
        issues = fep.check_pgn_move_prefix_regression(old_pgn, diverged)
        self.assertTrue(any(i["kind"] == "pgn-move-divergence" for i in issues))

        truncated = (
            '[Event "Open"]\n[Round "8"]\n[Board "18"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n'
            '1. e4 e5 *\n'
        )
        issues2 = fep.check_pgn_move_prefix_regression(old_pgn, truncated)
        self.assertTrue(any(i["kind"] == "pgn-moves-truncated" for i in issues2))

        decided_rev = extended.replace("1-0", "0-1")
        issues3 = fep.check_pgn_move_prefix_regression(extended, decided_rev)
        self.assertTrue(any(i["kind"] == "pgn-result-changed" for i in issues3))


if __name__ == "__main__":
    unittest.main()
