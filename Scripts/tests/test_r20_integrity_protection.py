#!/usr/bin/env python3
"""Comprehensive regression tests for R20/R28 integrity & exact reviewed-revision protection."""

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


def _base_event(tid: str = "1554627", fide_event_id: str = "499622") -> dict:
    return {
        "schemaVersion": 2,
        "parserVersion": "chess-results-v9",
        "tournamentID": tid,
        "captureStatus": "complete",
        "fideEventID": fide_event_id,
        "dateBegin": "2026-12-19",
        "dateEnd": "2026-12-20",
        "players": [
            {"playerNo": "1", "name": "Alice", "fideID": "8600001"},
            {"playerNo": "2", "name": "Bob", "fideID": "8600002"},
            {"playerNo": "3", "name": "Carol", "fideID": "8600003"},
        ],
        "standings": [
            {"rank": "1", "playerNo": "1", "score": "1"},
            {"rank": "2", "playerNo": "2", "score": "1"},
            {"rank": "3", "playerNo": "3", "score": "0.5"},
        ],
        "rounds": [
            {
                "round": 1,
                "sourceURL": "https://s3.chess-results.com/tnr1554627.aspx?lan=1&art=2&rd=1&SNode=S0",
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
                        "black": {"playerNo": "", "name": "not paired"},
                        "result": "½",
                        "hasPGN": False,
                    },
                ],
            },
        ],
    }


def _make_proof(base: dict, fresh: dict, regs: list[dict], *, reason: str = "arbiter", reviewer: str = "maint", source_ev: str = "sha256:abc") -> dict:
    approved = []
    for d in regs:
        kind, key = sce._diff_identity_key(d)
        approved.append({
            "kind": kind,
            "key": key,
            "existing": d.get("existing", d.get("old")),
            "fresh": d.get("fresh", d.get("new")),
        })
    return {
        "tournamentID": base["tournamentID"],
        "baselineSha256": sce._canonical_event_sha256(base),
        "targetSha256": sce._canonical_event_sha256(fresh),
        "approvedDiffs": approved,
        "reason": reason,
        "reviewedBy": reviewer,
        "sourceEvidence": source_ev,
    }


class R28IntegrityProtectionTests(unittest.TestCase):
    def test_positive_growth_unknown_fill_and_standings_reorder(self) -> None:
        base = _base_event()
        base["rounds"][0]["pairings"][0]["result"] = "*"
        fresh = copy.deepcopy(base)
        fresh["rounds"][0]["pairings"][0]["result"] = "1-0"
        fresh["rounds"].append({
            "round": 2,
            "sourceURL": "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=2&rd=2&SNode=S0",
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
            {"rank": "3", "playerNo": "3", "score": "0.5"},
        ]
        _, changed = sce.merge_event_payload(base, fresh)
        self.assertTrue(changed)

    def test_blocks_approved_111111_vs_actual_222222_target_drift(self) -> None:
        base = _base_event("1554627", "499622")
        approved_target = copy.deepcopy(base)
        approved_target["fideEventID"] = "111111"
        actual_target = copy.deepcopy(base)
        actual_target["fideEventID"] = "222222"
        proof = _make_proof(base, approved_target, sce.check_event_regression(base, approved_target))
        with self.assertRaises(sce.EventCaptureError) as ctx:
            sce.merge_event_payload(base, actual_target, reviewed_revision=proof)
        self.assertEqual(ctx.exception.code, "REVIEWED_REVISION_TARGET_DRIFT")

    def test_blocks_board_cleared_to_empty_and_board_swap(self) -> None:
        base = _base_event()
        cleared = copy.deepcopy(base)
        cleared["rounds"][0]["pairings"][0]["board"] = ""
        regs = sce.check_event_regression(base, cleared)
        self.assertTrue(any(r["kind"] == "board-changed" and r["existing"] == "1" and r["fresh"] == "" for r in regs))
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, cleared)

        swapped = copy.deepcopy(base)
        swapped["rounds"][0]["pairings"][0]["board"] = "5"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, swapped)

    def test_single_player_semantics_half_to_one_label_change_and_anomalous_swap(self) -> None:
        base = _base_event()
        # ½ -> 1 must be blocked!
        f_half_one = copy.deepcopy(base)
        f_half_one["rounds"][0]["pairings"][1]["result"] = "1"
        regs = sce.check_event_regression(base, f_half_one)
        self.assertTrue(any(r["kind"] == "single-player-result-changed" for r in regs))
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f_half_one)

        # Label change ("not paired" -> "forfeit") must be blocked!
        f_lbl = copy.deepcopy(base)
        f_lbl["rounds"][0]["pairings"][1]["black"]["name"] = "forfeit"
        regs_lbl = sce.check_event_regression(base, f_lbl)
        self.assertTrue(any(r["kind"] == "single-player-label-changed" for r in regs_lbl))

        # Valid single -> two-player fill with real rostered opponent is allowed
        f_fill = copy.deepcopy(base)
        f_fill["players"].append({"playerNo": "4", "name": "Dave", "fideID": "8600004"})
        f_fill["standings"].append({"rank": "4", "playerNo": "4", "score": "0"})
        f_fill["rounds"][0]["pairings"][1] = {
            "board": "2",
            "white": {"playerNo": "3", "name": "Carol"},
            "black": {"playerNo": "4", "name": "Dave"},
            "result": "1-0",
        }
        _, changed = sce.merge_event_payload(base, f_fill)
        self.assertTrue(changed)

        # Equal-count single-player replacement must be blocked!
        f_rep = copy.deepcopy(base)
        f_rep["players"].append({"playerNo": "4", "name": "Dave", "fideID": "8600004"})
        f_rep["standings"].append({"rank": "4", "playerNo": "4", "score": "0"})
        f_rep["rounds"][0]["pairings"][1] = {
            "board": "2",
            "white": {"playerNo": "4", "name": "Dave"},
            "black": {"playerNo": "", "name": "not paired"},
            "result": "½",
        }
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, f_rep)

    def test_no_truncation_at_20_diffs_and_blocks_21st_diff(self) -> None:
        base = _base_event()
        base["players"] = [{"playerNo": str(i), "name": f"P{i}", "fideID": f"8600{i:03d}"} for i in range(1, 26)]
        base["standings"] = [{"rank": str(i), "playerNo": str(i), "score": "0"} for i in range(1, 26)]
        fresh_20 = copy.deepcopy(base)
        for i in range(20):
            fresh_20["players"][i]["fideID"] = f"9900{i:03d}"
        regs_20 = sce.check_event_regression(base, fresh_20)
        self.assertEqual(len(regs_20), 20)

        fresh_21 = copy.deepcopy(fresh_20)
        fresh_21["players"][20]["fideID"] = "9900020"
        regs_21 = sce.check_event_regression(base, fresh_21)
        self.assertEqual(len(regs_21), 21)

        # Proof for 20 MUST reject 21!
        proof_20 = _make_proof(base, fresh_20, regs_20)
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base, fresh_21, reviewed_revision=proof_20)

    def test_bare_allow_flag_missing_source_ev_and_exact_proof_pass(self) -> None:
        base = _base_event()
        fresh = copy.deepcopy(base)
        fresh["rounds"][0]["pairings"][0]["result"] = "0-1"

        with self.assertRaises(sce.EventCaptureError) as ctx:
            sce.merge_event_payload(base, fresh, allow_reviewed_revision=True)
        self.assertEqual(ctx.exception.code, "REVIEWED_REVISION_PROOF_REQUIRED")

        regs = sce.check_event_regression(base, fresh)
        bad_proof = _make_proof(base, fresh, regs, source_ev="")
        with self.assertRaises(sce.EventCaptureError) as ctx2:
            sce.merge_event_payload(base, fresh, reviewed_revision=bad_proof)
        self.assertEqual(ctx2.exception.code, "REVIEWED_REVISION_INVALID")

        # Valid exact proof passes
        good_proof = _make_proof(base, fresh, regs)
        merged, changed = sce.merge_event_payload(base, fresh, reviewed_revision=good_proof)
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
        self.assertTrue(any(i["kind"] == "pgn-move-divergence" for i in fep.check_pgn_move_prefix_regression(old_pgn, diverged)))

        truncated = (
            '[Event "Open"]\n[Round "8"]\n[Board "18"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n'
            '1. e4 e5 *\n'
        )
        self.assertTrue(any(i["kind"] == "pgn-moves-truncated" for i in fep.check_pgn_move_prefix_regression(old_pgn, truncated)))

        decided_rev = extended.replace("1-0", "0-1")
        self.assertTrue(any(i["kind"] == "pgn-result-changed" for i in fep.check_pgn_move_prefix_regression(extended, decided_rev)))


if __name__ == "__main__":
    unittest.main()
