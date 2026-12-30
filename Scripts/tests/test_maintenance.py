from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from Scripts.local.maintenance import interval, rank_players, select_event_queue, window, ZONE


class MaintenanceTest(unittest.TestCase):
    def test_future_results(self):
        import sys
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

    def test_h10_team_complete_skipped_but_active_and_failed_kept(self):
        now_dt = datetime(2026, 12, 30, 14, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {
            "1489163": {"status": "pending", "date": "2026-09-13", "fideIDs": ["8600001"], "eventName": "Historical Team Complete"},
            "1489164": {"status": "pending", "date": "2026-12-29", "fideIDs": ["8600001"], "eventName": "Recent Team Active Window"},
            "1489165": {"status": "pending", "date": "2026-09-13", "fideIDs": ["8600001"], "eventName": "Old Parser Team"},
            "1489166": {"status": "pending", "date": "2026-09-13", "fideIDs": ["8600001"], "eventName": "Failed Team"},
            "1489167": {"status": "pending", "date": "2026-09-13", "fideIDs": ["8600001"], "eventName": "Delivered Individual"},
            "1489168": {"status": "pending", "date": "2026-10-01", "fideIDs": ["8600001"], "eventName": "Unseen Ordinary"},
        }
        capture = {
            "1489163": {"status": "complete", "format": "team", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-13"},
            "1489164": {"status": "complete", "format": "team", "parserVersion": "chess-results-v9", "dateEnd": "2026-12-29"},
            "1489165": {"status": "complete", "format": "team", "parserVersion": "chess-results-v8", "dateEnd": "2026-09-13"},
            "1489166": {"status": "retry-wait", "format": "team", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-13"},
            "1489167": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-13", "runPrivateRoot": "/tmp/runs/run-delivered"},
        }
        deliveries = [{"runId": "run-delivered", "status": "ingested-to-main"}]
        with tempfile.TemporaryDirectory() as tmp:
            queue, skipped = select_event_queue(
                pool,
                set(),
                capture,
                set(),
                lambda _k: (0, "", ""),
                now_ts,
                now_dt,
                Path(tmp),
                deliveries=deliveries,
                current_parser_version="chess-results-v9",
            )
        ids = [item[2] for item in queue]
        self.assertNotIn("1489163", ids)
        self.assertNotIn("1489167", ids)
        self.assertIn("1489164", ids)
        self.assertIn("1489165", ids)
        self.assertIn("1489166", ids)
        self.assertIn("1489168", ids)
        self.assertEqual(skipped["teamCapturedUnpublished"], 1)
        self.assertEqual(skipped["deliveredPendingSnapshot"], 1)
