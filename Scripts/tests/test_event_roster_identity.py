import copy
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import build_event_details as event


class EventRosterIdentityTest(unittest.TestCase):
    def roster(self, rows):
        return {
            "players": copy.deepcopy(rows),
            "standings": [{k: v for k, v in row.items() if k != "fideID"} for row in rows],
            "rounds": [{"pairings": [{"white": dict(row, club="private"), "black": {}}
                                     for row in rows]}],
        }

    def test_homonyms_remain_distinct_in_every_event_view(self):
        payload = self.roster([{"playerNo": 43, "name": "同名甲"}, {"playerNo": 121, "name": "同名甲"}])
        event.prepare_event_people(payload, {"同名甲": "123456"}, {})
        all_rows = payload["players"] + payload["standings"] + [
            pairing["white"] for pairing in payload["rounds"][0]["pairings"]
        ]
        self.assertTrue(all("fideID" not in row and "club" not in row for row in all_rows))
        self.assertEqual([row["playerNo"] for row in payload["players"]], [43, 121])

    def test_explicit_number_keeps_its_slot_without_spreading(self):
        payload = self.roster([{"playerNo": "7", "name": "同名甲", "fideID": "123456"},
                               {"playerNo": 8, "name": "同名甲"}])
        event.prepare_event_people(payload, {"同名甲": "123456"}, {})
        self.assertEqual([x.get("fideID") for x in payload["standings"]], ["123456", None])

    def test_repeated_views_of_one_slot_do_not_block_unique_match(self):
        payload = self.roster([{"playerNo": 7, "name": "同名甲"}])
        payload["standings"][0]["playerNo"] = "7"
        event.prepare_event_people(payload, {"同名甲": "123456"}, {})
        self.assertEqual(payload["standings"][0]["fideID"], "123456")

    def test_preserves_conflicting_explicit_source_ids_for_quality_gate(self):
        payload = self.roster([{"playerNo": "7", "name": "同名甲", "fideID": "123456"},
                               {"playerNo": "8", "name": "同名甲", "fideID": "123456"}])
        event.prepare_event_people(payload, {"同名甲": "123456"}, {})
        # R59: Conflicting explicit slots preserve raw sourceFideID separately and withhold formal fideID.
        self.assertEqual([x.get("sourceFideID") for x in payload["players"]], ["123456"] * 2)
        self.assertEqual([x.get("fideID") for x in payload["players"]], [None, None])
        self.assertEqual([x.get("fideIdSource") for x in payload["players"]], ["blocked-explicit-multi-slot-conflict"] * 2)
        self.assertEqual([x.get("formalPlayerLink") for x in payload["players"]], [False, False])
        self.assertEqual([x.get("fideID") for x in payload["standings"]], [None, None])
