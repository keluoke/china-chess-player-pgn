#!/usr/bin/env python3
"""Tests for Work Package A2 (conflicting slot reviews) and Work Package B live probe steps."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCAL_ROOT = SCRIPTS_ROOT / "local"
for p in (str(SCRIPTS_ROOT), str(LOCAL_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import build_event_details as bed  # noqa: E402
import build_player_facts as bpf  # noqa: E402
import p1_source_probes as probes  # noqa: E402


class TestWorkPackageA2ConflictingSlotReviews(unittest.TestCase):
    def _make_event(self, n_slots: int, reversed_order: bool = False) -> dict:
        players = [
            {"playerNo": str(i), "name": f"Zhang, San {i}", "fideID": "8600001", "federation": "CHN"}
            for i in range(1, n_slots + 1)
        ]
        standings = [
            {"playerNo": str(i), "name": f"Zhang, San {i}", "fideID": "8600001", "federation": "CHN", "rank": str(i), "score": "3.0"}
            for i in range(1, n_slots + 1)
        ]
        if reversed_order:
            players.reverse()
            standings.reverse()
        return {
            "tournamentID": "9999010",
            "dateBegin": "2026-12-20",
            "dateEnd": "2026-12-21",
            "roundCount": 5,
            "players": players,
            "standings": standings,
            "rounds": [],
        }

    def _reg(self) -> dict:
        return {"8600001": {"fideID": "8600001", "name": "Zhang, San", "federation": "CHN"}}

    def _facts(self, ev: dict, reviewed: set) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "tnr9999010.json").write_text(json.dumps(ev), encoding="utf-8")
            _, facts = bpf.detail_contexts(
                self._reg(), {}, legacy_name_keys=set(), explicit_s_keys=set(),
                reviewed_links=reviewed, event_details_dir=d,
            )
            return facts

    def test_two_and_three_conflicting_slot_reviews_block_all_slots(self) -> None:
        for n_slots in (2, 3):
            for rev in (False, True):
                ev = self._make_event(n_slots=n_slots, reversed_order=rev)
                reviewed = {("8600001", "9999010", str(i)) for i in range(1, n_slots + 1)}
                facts = self._facts(ev, reviewed)
                self.assertEqual(facts, [], f"Expected 0 facts for {n_slots} conflicting slots (rev={rev})")
                bed.prepare_event_people(
                    ev, {}, self._reg(),
                    legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=reviewed,
                )
                for p in ev["players"]:
                    self.assertNotIn("fideID", p)
                    self.assertEqual(p["sourceFideID"], "8600001")
                    self.assertEqual(p["fideIdSource"], "blocked-conflicting-slot-reviews")
                    self.assertFalse(p["formalPlayerLink"])

    def test_single_trusted_slot_review_allows_only_that_slot(self) -> None:
        ev = self._make_event(n_slots=3)
        reviewed = {("8600001", "9999010", "2")}
        facts = self._facts(ev, reviewed)
        self.assertEqual([(f["playerNo"], f["fideID"], f["identityTier"]) for f in facts], [("2", "8600001", "S")])
        bed.prepare_event_people(ev, {}, self._reg(), legacy_name_keys=set(), explicit_s_keys=set(), reviewed_links=reviewed)
        by_no = {p["playerNo"]: p for p in ev["players"]}
        self.assertTrue(by_no["2"]["formalPlayerLink"])
        self.assertEqual(by_no["2"]["fideID"], "8600001")
        for blocked_no in ("1", "3"):
            self.assertFalse(by_no[blocked_no]["formalPlayerLink"])
            self.assertNotIn("fideID", by_no[blocked_no])

    def test_csv_schema_ignores_domestic_links_and_parses_event_slot_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dom_csv = root / "domestic.csv"
            dom_csv.write_text(
                "from_type,from_id,to_type,to_id,confidence\n"
                "domestic,domestic-123,fide,8600001,reviewed-high\n",
                encoding="utf-8",
            )
            ev_links, sl_links = bpf._parse_reviewed_links_csv(dom_csv)
            self.assertEqual(ev_links, set())
            self.assertEqual(sl_links, set())

            slot_csv = root / "event-slot-identity-reviews.csv"
            slot_csv.write_text(
                "tournament_id,player_no,fide_id,status,evidence,source_url,reviewed_by,reviewed_at,notes\n"
                "tnr9999010,2,8600001,confirmed,ev,https://example.com,ant,2027-01-02,ok\n",
                encoding="utf-8",
            )
            ev_links2, sl_links2 = bpf._parse_reviewed_links_csv(slot_csv)
            self.assertEqual(ev_links2, set())
            self.assertEqual(sl_links2, {("8600001", "9999010", "2")})


class TestWorkPackageBProbeSteps(unittest.TestCase):
    def test_b72h_domestic_refuses_when_remaining_lt_2_without_spending(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            budget_path = root / "budget-round2.json"
            budget_path.write_text(json.dumps({
                "schemaVersion": 1, "campaign": "chessdb-v0.3-p1-round2",
                "maxRequests": 20, "used": 19, "createdAt": "2027-01-01T00:00:00+00:00",
                "updatedAt": "2027-01-01T00:00:00+00:00",
            }), encoding="utf-8")
            with mock.patch.object(probes, "p1_root", return_value=root), \
                 mock.patch.object(probes, "EvidenceStore") as _es, \
                 mock.patch.object(probes, "wire_fetch") as mock_fetch, \
                 mock.patch.object(sys, "argv", ["p1_source_probes.py", "--campaign", "round2", "--max-requests", "20", "--step", "b72h-domestic"]):
                rc = probes.main()
            self.assertEqual(rc, 2)
            mock_fetch.assert_not_called()
            self.assertEqual(json.loads(budget_path.read_text())["used"], 19)

    def test_b72h_domestic_uses_exact_30d_dates_and_charges_2(self) -> None:
        form_html = (
            '<html><body><form action="TurnierSuche.aspx?lan=1" method="post">'
            '<input type="hidden" name="__VIEWSTATE" value="vs"/>'
            '<input type="text" name="ctl00$P1$txt_von_tag" value=""/>'
            '<input type="text" name="ctl00$P1$txt_bis_tag" value=""/>'
            '<select name="ctl00$P1$combo_land"><option value="CHN">CHN</option></select>'
            '<input type="submit" name="ctl00$P1$cb_suchen" value="Search"/>'
            '</form></body></html>'
        )
        result_html = (
            '<html><body><table>'
            '<tr class="CRg1"><td>1</td><td><a href="tnr1579999.aspx?lan=1">2026 Test Open</a></td>'
            '<td>CHN</td><td>2026/12/20</td><td>2026/12/25</td></tr>'
            '</table></body></html>'
        )
        captured_calls: list[dict] = []

        def fake_fetch(budget, **kwargs):
            used = budget.reserve_one(kwargs["label"], kwargs["hypothesis"], kwargs.get("method", "GET"), kwargs["url"])
            captured_calls.append({"used": used, **kwargs})
            txt = form_html if kwargs.get("method", "GET") == "GET" else result_html
            return {
                "statusCode": 200, "hops": 0, "body": txt.encode("utf-8"),
                "text": txt, "finalURL": kwargs["url"], "sha256": "abc123",
            }

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            budget_path = root / "budget-round2.json"
            budget_path.write_text(json.dumps({
                "schemaVersion": 1, "campaign": "chessdb-v0.3-p1-round2",
                "maxRequests": 20, "used": 16, "createdAt": "2027-01-01T00:00:00+00:00",
                "updatedAt": "2027-01-01T00:00:00+00:00",
            }), encoding="utf-8")
            with mock.patch.object(probes, "p1_root", return_value=root), \
                 mock.patch.object(probes, "EvidenceStore") as _es, \
                 mock.patch.object(probes, "wire_fetch", side_effect=fake_fetch), \
                 mock.patch.object(sys, "argv", [
                     "p1_source_probes.py", "--campaign", "round2", "--max-requests", "20",
                     "--date-from", "2026-12-04", "--date-to", "2027-01-02", "--step", "b72h-domestic",
                 ]):
                rc = probes.main()
            self.assertEqual(rc, 0)
            self.assertEqual(len(captured_calls), 2)
            post_body = captured_calls[1]["data"].decode("utf-8")
            self.assertIn("2026-12-04", post_body)
            self.assertIn("2027-01-02", post_body)
            self.assertIn("combo_land=CHN", post_body.replace("%24", "$"))
            self.assertEqual(json.loads(budget_path.read_text())["used"], 18)
            res = json.loads((root / "results-round2.json").read_text())
            self.assertEqual(res["probes"]["B72H_domestic"][0]["uniqueTNRs"], 1)


if __name__ == "__main__":
    unittest.main()
