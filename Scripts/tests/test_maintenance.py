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

    def test_r19_1475608_replay_enters_queue_and_conflict_blocked(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from sync_chess_results_event import record_target_result
        now_dt = datetime(2026, 12, 31, 10, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {
            "1475608": {"status": "pending", "date": "2027-01-05", "fideIDs": ["39922723"], "eventName": "Rilton Cup 2026/2027"},
            "999001": {"status": "pending", "date": "2027-01-15", "fideIDs": ["8600001"], "eventName": "Registration Only Future"},
            "999002": {"status": "pending", "date": "2027-01-20", "fideIDs": ["8600001"], "eventName": "Calendar Conflict"},
        }
        hints = {
            "1475608": {"dateBegin": "2026-12-27", "dateEnd": "2027-01-05", "observedRounds": 4},
            "999002": {"dateBegin": "2027-01-10", "dateEnd": "2027-01-20", "observedRounds": 2},
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue, skipped = select_event_queue(
                pool,
                set(),
                {},
                set(),
                lambda _k: (0, "", ""),
                now_ts,
                now_dt,
                Path(tmp),
                current_parser_version="chess-results-v9",
                evidence_hints=hints,
            )
        self.assertEqual([q[2] for q in queue], ["1475608"])
        self.assertEqual(skipped["reasons"]["1475608"], "ongoing-started")
        self.assertEqual(skipped["calendarConflicts"], 1)

        # Verify record_target_result persists dateBegin & plannedRounds
        events = {}
        entry = record_target_result(
            events, "1475608", status="complete",
            payload={"fetchedAt": "2026-12-31T02:00:00+00:00", "players": [1], "rounds": [1, 2], "roundCount": 2, "roundEvidence": {"poolPlannedRounds": 9, "sourceDeclaredRounds": 9}, "standings": [1], "dateBegin": "2026-12-27", "dateEnd": "2027-01-05", "format": "individual-swiss"},
        )
        self.assertEqual(entry["dateBegin"], "2026-12-27")
        self.assertEqual(entry["plannedRounds"], 9)
        self.assertEqual(entry["poolPlannedRounds"], 9)
        self.assertEqual(entry["sourceDeclaredRounds"], 9)

    def test_r23_and_r24_replay_quota_next_retry_unsupported_and_manual_clear(self):
        now_dt = datetime(2026, 12, 31, 12, 0, tzinfo=ZONE)
        now_ts = int(now_dt.timestamp())
        future_retry = "2026-12-31T15:00:00+08:00"
        pool = {
            "7001": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "Replayable Upgrade"},
            "7002": {"status": "pending", "date": "2026-09-01", "fideIDs": ["8600001"], "eventName": "No-Evidence Upgrade"},
            "7003": {"status": "pending", "date": "2026-12-20", "fideIDs": ["8600001"], "eventName": "Unsupported R20"},
            "7004": {"status": "pending", "date": "2026-12-20", "fideIDs": ["8600001"], "eventName": "Retry Backoff"},
            "7005": {"status": "pending", "date": "2026-12-31", "fideIDs": ["8600001"], "eventName": "Manually Fixed"},
        }
        capture = {
            "7001": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v8", "dateEnd": "2026-09-01"},
            "7002": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v8", "dateEnd": "2026-09-01"},
            "7003": {"status": "unsupported", "errorCode": "EVENT_DATA_REGRESSION", "parserVersion": "chess-results-v9", "dateEnd": "2026-12-20", "updatedAt": "2026-12-31T09:29:00+08:00"},
            "7004": {"status": "retry-wait", "errorCode": "SOURCE_NETWORK_FAILURE", "parserVersion": "chess-results-v9", "dateEnd": "2026-12-20", "nextRetryAt": future_retry},
            "7005": {"status": "complete", "format": "individual-swiss", "parserVersion": "chess-results-v9", "dateEnd": "2026-12-31", "updatedAt": "2026-12-31T10:00:00+08:00"},
        }
        last_map = {
            "event:7005": (int(datetime(2026, 12, 31, 4, 0, tzinfo=ZONE).timestamp()), "failed", "HTTP_404"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue, skipped = select_event_queue(
                pool,
                {"7001", "7002", "7003", "7005"},
                capture,
                set(),
                lambda k: last_map.get(k, (0, "", "")),
                now_ts,
                now_dt,
                Path(tmp),
                current_parser_version="chess-results-v9",
                replayable_tids={"7001"},
                parser_backfill_used_today=True,
            )
        ids = {q[2] for q in queue}
        self.assertIn("7001", ids)
        self.assertNotIn("7002", ids)
        self.assertNotIn("7003", ids)
        self.assertNotIn("7004", ids)
        self.assertIn("7005", ids)
        self.assertEqual(skipped["reasons"]["7001"], "parser-upgrade-replay")
        self.assertEqual(skipped["parserBackfillDeferred"], 1)
        self.assertEqual(skipped["unsupportedBlocked"], 1)
        self.assertEqual(skipped["retryBackoff"], 1)
