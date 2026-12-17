from datetime import datetime
import unittest
from Scripts.local.maintenance import interval, rank_players, window, ZONE


class MaintenanceTest(unittest.TestCase):
    def test_future_results(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from sync_chess_results_event import check_event_calendar, EventCaptureError
        with self.assertRaises(EventCaptureError):
            check_event_calendar({"dateBegin":"2027-04-21","rounds":[{}]}, datetime(2026,12,17).date())

    def test_windows(self):
        t = datetime(2026,12,17,6,tzinfo=ZONE)
        self.assertEqual(datetime.fromtimestamp(window(t,[7,23]),ZONE).day,16)
        self.assertEqual(window(t.replace(hour=10),[7,23]),t.replace(hour=7).timestamp())

    def test_intervals(self):
        self.assertEqual([interval(a) for a in (-9,-5,-1,0,2,4,9)], [72,24,6,2,24,72,None])

    def test_recent_and_foreign(self):
        people = [dict(fideID=str(i), federation="CHN" if i < 10003 else "USA") for i in range(10000,10004)]
        self.assertEqual(rank_players(people,{"10001":{"checkedAt":"2026-12-16"}},
            {"x":{"date":"2026-12-14","fideIDs":["10002"]}},datetime(2026,12,17,tzinfo=ZONE).timestamp()),["10002","10000"])
