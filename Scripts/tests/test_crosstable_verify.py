"""Offline regressions for Scripts/crosstable_verify.py (R09)."""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Scripts"))

import crosstable_verify as cv  # noqa: E402


class CrosstableVerifyTests(unittest.TestCase):
    def test_rank_to_sno_mapping_symmetry_forfeit_and_extra_round_diff(self):
        # Ranks are reversed relative to starting numbers (Rk 1 = SNo 2, Rk 2 = SNo 1).
        html = """
        <html><body>
        <table>
          <tr><th>Rk.</th><th>Name</th><th>Rtg</th><th>FED</th><th>1.Rd</th><th>2.Rd</th><th>Pts.</th></tr>
          <tr><td>1</td><td>Beta, Two</td><td>2100</td><td>CHN</td><td>2w1</td><td>2b1K</td><td>2,0</td></tr>
          <tr><td>2</td><td>Alpha, One</td><td>2000</td><td>CHN</td><td>1b0</td><td>1w0K</td><td>0,0</td></tr>
        </table>
        </body></html>
        """
        m3 = {
            "players": [
                {"playerNo": "1", "name": "Alpha, One", "rating": "2000", "federation": "CHN"},
                {"playerNo": "2", "name": "Beta, Two", "rating": "2100", "federation": "CHN"},
            ],
            "standings": [{}, {}],
            "rounds": [
                {
                    "round": 1,
                    "pairings": [{
                        "board": "1",
                        "white": {"playerNo": "2", "name": "Beta, Two"},
                        "black": {"playerNo": "1", "name": "Alpha, One"},
                        "result": "1-0",
                    }],
                },
            ],
        }
        res = cv.verify_crosstable(html, "https://s3.chess-results.com/tnr1.aspx?art=4", m3_json=m3)
        self.assertEqual(res["idMode"], "mapped-to-sno")
        self.assertEqual(res["unmappedRows"], 0)
        self.assertEqual(res["ambiguousRows"], 0)
        self.assertEqual(res["playedEdges"], 1)
        self.assertEqual(res["forfeitEdges"], 1)
        self.assertEqual(res["symmetricAgree"], 2)
        self.assertEqual(res["symmetricConflict"], 0)
        self.assertEqual(res["scoreAnomalies"], 0)
        diff = res["m3Comparison"]
        self.assertEqual(diff["matchedExactColor"], 1)
        self.assertEqual(diff["flippedColor"], 0)
        self.assertEqual(diff["missingInCrosstable"], 0)
        self.assertEqual(diff["extraInCrosstable"], 1)
        self.assertEqual(diff["extraInCrosstableByRound"], {2: 1})

    def test_ambiguous_names_flagged_not_silently_merged(self):
        html = """
        <html><body>
        <table>
          <tr><th>Rk.</th><th>Name</th><th>Rtg</th><th>FED</th><th>1.Rd</th><th>Pts.</th></tr>
          <tr><td>1</td><td>Zhang, San</td><td>1500</td><td>CHN</td><td>2w1</td><td>1,0</td></tr>
          <tr><td>2</td><td>Li, Si</td><td>1400</td><td>CHN</td><td>1b0</td><td>0,0</td></tr>
        </table>
        </body></html>
        """
        starting = [
            {"playerNo": "1", "name": "Zhang, San", "rating": "1500", "federation": "CHN"},
            {"playerNo": "2", "name": "Zhang, San", "rating": "1500", "federation": "CHN"},
            {"playerNo": "3", "name": "Li, Si", "rating": "1400", "federation": "CHN"},
        ]
        res = cv.verify_crosstable(html, "https://s3.chess-results.com/tnr2.aspx?art=4", starting_players=starting)
        self.assertEqual(res["ambiguousRows"], 1)
        self.assertEqual(res["unmappedRows"], 0)

    def test_r16_unknown_result_not_counted_as_result_match(self):
        html = """
        <html><body>
        <table>
          <tr><th>Rk.</th><th>Name</th><th>Rtg</th><th>FED</th><th>1.Rd</th><th>Pts.</th></tr>
          <tr><td>1</td><td>Alpha, One</td><td>2000</td><td>CHN</td><td>2w1</td><td>1,0</td></tr>
          <tr><td>2</td><td>Beta, Two</td><td>1900</td><td>CHN</td><td>1b0</td><td>0,0</td></tr>
        </table>
        </body></html>
        """
        m3 = {
            "players": [
                {"playerNo": "1", "name": "Alpha, One", "rating": "2000", "federation": "CHN"},
                {"playerNo": "2", "name": "Beta, Two", "rating": "1900", "federation": "CHN"},
            ],
            "standings": [{}, {}],
            "rounds": [{
                "round": 1,
                "pairings": [{
                    "board": "1",
                    "white": {"playerNo": "1", "name": "Alpha, One"},
                    "black": {"playerNo": "2", "name": "Beta, Two"},
                    "result": "*",
                }],
            }],
        }
        res = cv.verify_crosstable(html, "https://s3.chess-results.com/tnr3.aspx?art=4", m3_json=m3)
        diff = res["m3Comparison"]
        self.assertEqual(diff["pairingPresent"], 1)
        self.assertEqual(diff["colorAgree"], 1)
        self.assertEqual(diff["resultUnknown"], 1)
        self.assertEqual(diff["resultAgree"], 0)
        self.assertEqual(diff["matchedExactColor"], 0)
        self.assertEqual(diff["resultConflict"], 0)


if __name__ == "__main__":
    unittest.main()
