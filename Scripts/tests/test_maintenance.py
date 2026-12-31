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

    def test_r03_parser_upgrade_and_recheck_bypass_previous_ok(self):
        now_dt = datetime(2026, 12, 30, 14, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        recheck_ts_iso = "2026-12-30T12:00:00+08:00"
        pool = {
            "2001": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Parser Up Prev OK"},
            "2002": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Parser Up Prev Fail"},
            "2003": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Recheck Prev OK", "recheckRequestedAt": recheck_ts_iso},
            "2004": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Recheck Prev Fail", "recheckRequestedAt": recheck_ts_iso},
            "2005": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Same Parser Prev OK"},
        }
        capture = {
            "2001": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v8", "dateEnd": "2026-09-01", "updatedAt": "2026-09-02T00:00:00+08:00"},
            "2002": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v8", "dateEnd": "2026-09-01", "updatedAt": "2026-09-02T00:00:00+08:00"},
            "2003": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-01", "updatedAt": "2026-09-02T00:00:00+08:00"},
            "2004": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-01", "updatedAt": "2026-09-02T00:00:00+08:00"},
            "2005": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": "2026-09-01", "updatedAt": "2026-09-02T00:00:00+08:00"},
        }
        recent_start = now_ts - 3600
        old_start = now_ts - 2 * 86400
        last_map = {
            "event:2001": (recent_start, "ok", ""),
            "event:2002": (old_start, "failed", "PARSER_ERROR"),
            "event:2003": (int(datetime(2026, 12, 30, 10, 0, tzinfo=ZONE).timestamp()), "ok", ""),
            "event:2004": (int(datetime(2026, 12, 30, 10, 0, tzinfo=ZONE).timestamp()), "failed", "TIMEOUT"),
            "event:2005": (recent_start, "ok", ""),
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue, _ = select_event_queue(
                pool,
                set(),
                capture,
                set(),
                lambda k: last_map.get(k, (0, "", "")),
                now_ts,
                now_dt,
                Path(tmp),
                current_parser_version="chess-results-v9",
            )
        ids = {item[2] for item in queue}
        self.assertEqual(ids, {"2001", "2002", "2003", "2004"})

    def test_r04_published_active_window_and_round_gap_rechecked(self):
        now_dt = datetime(2026, 12, 30, 14, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {
            "1571719": {"status": "pending", "date": "2026-12-27", "rounds": 9, "fideIDs": ["8600001"], "eventName": "Recently Ended"},
            "1571720": {"status": "pending", "date": "2026-09-01", "rounds": 9, "fideIDs": ["8600001"], "eventName": "Historical Round Gap"},
            "1571721": {"status": "pending", "date": "2026-09-01", "rounds": 9, "fideIDs": ["8600001"], "eventName": "Historical Complete Stable"},
            "1571722": {"status": "pending", "date": "2026-09-01", "rounds": 9, "fideIDs": ["8600001"], "eventName": "Historical Explicit Recheck", "recheckRequestedAt": "2026-12-30T12:00:00+08:00"},
        }
        published = {"1571719", "1571720", "1571721", "1571722"}
        published_meta = {
            "1571719": {"rounds": 8},
            "1571720": {"rounds": 8},
            "1571721": {"rounds": 9},
            "1571722": {"rounds": 9},
        }
        capture = {
            tid: {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": pool[tid]["date"], "updatedAt": "2026-09-02T00:00:00+08:00"}
            for tid in published
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue, skipped = select_event_queue(
                pool,
                published,
                capture,
                set(),
                lambda _k: (now_ts - 4 * 86400, "ok", ""),
                now_ts,
                now_dt,
                Path(tmp),
                current_parser_version="chess-results-v9",
                published_meta=published_meta,
            )
        ids = {item[2] for item in queue}
        self.assertEqual(ids, {"1571719", "1571720", "1571722"})
        self.assertEqual(skipped["publishedStable"], 1)

    def test_r14_ongoing_negative_age_allowed_but_future_blocked(self):
        now_dt = datetime(2026, 12, 31, 9, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {
            "5001": {"status": "pending", "date": "2027-01-05", "fideIDs": ["8600001"], "eventName": "Ongoing Event"},
            "5002": {"status": "pending", "date": "2027-01-10", "fideIDs": ["8600001"], "eventName": "Future Unstarted"},
        }
        capture = {
            "5001": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateBegin": "2026-12-27", "dateEnd": "2027-01-05"},
            "5002": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateBegin": "2027-01-06", "dateEnd": "2027-01-10"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue, _ = select_event_queue(
                pool,
                {"5001"},
                capture,
                set(),
                lambda _k: (0, "", ""),
                now_ts,
                now_dt,
                Path(tmp),
                current_parser_version="chess-results-v9",
            )
        ids = {item[2] for item in queue}
        self.assertEqual(ids, {"5001"})
