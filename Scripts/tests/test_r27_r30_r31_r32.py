#!/usr/bin/env python3
"""Focused tests for R27, R29, R30, R31, and R32 fixes."""

from __future__ import annotations

from datetime import datetime
import gzip
import hashlib
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCAL_ROOT = SCRIPTS_ROOT / "local"
for p in (SCRIPTS_ROOT, LOCAL_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import audit_parser_replay  # noqa: E402
import audit_round_gaps  # noqa: E402
import crawl_player_events as cpe  # noqa: E402
import maintenance  # noqa: E402
import p2a_shadow_discovery as shadow  # noqa: E402
import source_http  # noqa: E402
import sync_chess_results_event as sce  # noqa: E402


class R27RoundEvidenceTests(unittest.TestCase):
    def test_extract_declared_rounds_and_mismatch_guard(self) -> None:
        html = (
            "<html><body><h2>Test Open</h2>"
            "<table><tr><td>Number of rounds</td><td>7</td></tr></table>"
            "<a href='tnr1501582.aspx?lan=1&art=2&rd=6'>R6</a>"
            "<a href='tnr1501582.aspx?lan=1&art=2&rd=7'>R7</a>"
            "</body></html>"
        )
        tp = sce.parse_html(html, "https://s2.chess-results.com/tnr1501582.aspx?lan=1&art=0")
        self.assertEqual(sce.extract_declared_rounds(tp), 7)
        self.assertEqual(sce.discovered_pairing_rounds([tp]), [6, 7])
        ok, _ = sce._round_page_matches_request(tp, "1501582", 7, "https://s2.chess-results.com/tnr1501582.aspx?art=2&rd=7")
        self.assertTrue(ok)
        ok_home, reason = sce._round_page_matches_request(tp, "9999999", 7, "https://chess-results.com/")
        self.assertFalse(ok_home)
        self.assertEqual(reason, "wrong-tournament-or-home-redirect")

    def test_round_heading_h3_mismatch_and_ratio_heading_allowed(self) -> None:
        r1 = sce.parse_html(
            "<html><body><h2>Event</h2><h3>Pairings/Results</h3><h3>Round 1</h3></body></html>",
            "https://chess-results.com/tnr1501582.aspx?art=2&rd=1",
        )
        ok_bad, reason = sce._round_page_matches_request(
            r1, "1501582", 7, "https://chess-results.com/tnr1501582.aspx?art=2&rd=7",
        )
        self.assertFalse(ok_bad)
        self.assertEqual(reason, "round-mismatch:expected=7,seen=[1]")

        r7 = sce.parse_html(
            "<html><body><h2>Event</h2><h3>Round 7 on 2026/08/25</h3></body></html>",
            "https://chess-results.com/tnr1501582.aspx?art=2&rd=7",
        )
        self.assertEqual(
            sce._round_page_matches_request(r7, "1501582", 7, "https://chess-results.com/tnr1501582.aspx?art=2&rd=7"),
            (True, ""),
        )

        ratio = sce.parse_html(
            "<html><body><h2>Synthetic Open</h2><h2>Round 1/2</h2></body></html>",
            "https://chess-results.com/tnr999001.aspx?art=2&rd=2",
        )
        self.assertEqual(
            sce._round_page_matches_request(ratio, "999001", 2, "https://chess-results.com/tnr999001.aspx?art=2&rd=2"),
            (True, ""),
        )

    def test_audit_round_gaps_distinguishes_verified_unplayed_and_ongoing(self) -> None:
        pub = [
            {"tournamentID": "1001", "detailStatus": "published", "rounds": 6, "displayName": "Done"},
            {"tournamentID": "1002", "detailStatus": "published", "rounds": 4, "displayName": "Live"},
        ]
        pool = {
            "1001": {"rounds": 7, "date": "2026-09-20"},
            "1002": {"rounds": 9, "date": "2027-01-05"},
        }
        cap = {
            "1001": {
                "status": "complete", "dateEnd": "2026-09-20",
                "roundEvidence": {"emptyOrUnplayedRounds": [7], "evidenceMeta": {"evidenceSha256": "a" * 64}},
            },
            "1002": {"status": "complete", "dateEnd": "2027-01-05"},
        }
        rep = audit_round_gaps.audit_round_gaps(pub, pool, cap)
        by_id = {g["tournamentID"]: g["classification"] for g in rep["gaps"]}
        self.assertEqual(by_id["1001"], "verified-paired-no-public-results")
        self.assertEqual(by_id["1002"], "ongoing-in-progress")


class R29HeaderIdentityTests(unittest.TestCase):
    def test_header_driven_fide_vs_local_id_zero_missing_and_conflict(self) -> None:
        html = """
        <table>
          <tr><th>Name</th><th>ID</th><th>FideID</th><th>Club</th><th>FED</th><th>Tournament</th><th>End-Date</th><th>Rk.</th><th>Rd.</th><th>n</th></tr>
          <tr><td>A</td><td>12345</td><td>0</td><td>C</td><td>CHN</td><td><a href="tnr100.aspx?lan=1">Ev1</a></td><td>2026/12/20</td><td>1</td><td>7</td><td>20</td></tr>
          <tr><td>B</td><td>99999</td><td>8600123</td><td>C</td><td>CHN</td><td><a href="tnr101.aspx?lan=1">Ev2</a></td><td>2026/12/20</td><td>1</td><td>7</td><td>20</td></tr>
        </table>
        """
        rows = cpe.parse_spieler_suche_table(html, "https://chess-results.com/SpielerSuche.aspx")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["local_id"], "12345")
        self.assertEqual(rows[0]["fide_id_seen"], "")
        self.assertEqual(rows[0]["fide_id_status"], "zero-or-empty")
        self.assertEqual(rows[1]["fide_id_seen"], "8600123")
        self.assertEqual(rows[1]["fide_id_status"], "parsed")

        # Missing FideID column -> column-missing (NEVER guess from ID!)
        no_fid_html = """
        <table>
          <tr><th>Name</th><th>ID</th><th>Club</th><th>FED</th><th>Tournament</th><th>End-Date</th><th>Rk.</th><th>Rd.</th><th>n</th></tr>
          <tr><td>A</td><td>8600999</td><td>C</td><td>CHN</td><td><a href="tnr102.aspx?lan=1">Ev3</a></td><td>2026/12/20</td><td>1</td><td>7</td><td>20</td></tr>
        </table>
        """
        rows2 = cpe.parse_spieler_suche_table(no_fid_html, "https://chess-results.com/SpielerSuche.aspx")
        self.assertEqual(rows2[0]["fide_id_status"], "column-missing")
        self.assertEqual(rows2[0]["fide_id_seen"], "")


class R30EvidenceContractTests(unittest.TestCase):
    def test_four_bucket_classification_and_stale_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            runs = root / "runs"
            ev = root / "ev"
            ev.mkdir()
            valid_html = b"<html><body><table><tr><td>ok</td></tr></table>" + (b" " * 200) + b"</body></html>"

            # 1. no-local-evidence even with stale runPrivateRoot string
            a_none = audit_parser_replay.assess_target_evidence("5001", {"rounds": 1, "runPrivateRoot": str(root / "deleted")}, runs, ev)
            self.assertEqual(a_none["classification"], "no-local-evidence")
            self.assertTrue(a_none["staleRunPrivateRoot"])

            # 2. partial-pages (3 of 4 present -> missing round-1)
            d2 = runs / "r1" / "raw" / "chess-results" / "tnr5002"
            d2.mkdir(parents=True)
            for k in ("starting-rank", "standings", "tournament-details"):
                (d2 / f"{k}.html.gz").write_bytes(gzip.compress(valid_html))
            a_part = audit_parser_replay.assess_target_evidence("5002", {"rounds": 1}, runs, ev)
            self.assertEqual(a_part["classification"], "partial-pages")
            self.assertEqual(a_part["missingPages"], ["round-1"])

            # 3. complete-replayable
            (d2 / "round-1.html.gz").write_bytes(gzip.compress(valid_html))
            a_full = audit_parser_replay.assess_target_evidence("5002", {"rounds": 1}, runs, ev)
            self.assertEqual(a_full["classification"], "complete-replayable")

            # 4. conflict-or-corrupt
            d4 = runs / "r1" / "raw" / "chess-results" / "tnr5004"
            d4.mkdir(parents=True)
            (d4 / "starting-rank.html.gz").write_bytes(b"not-valid-gzip")
            a_bad = audit_parser_replay.assess_target_evidence("5004", {"rounds": 1}, runs, ev)
            self.assertEqual(a_bad["classification"], "conflict-or-corrupt")


class R31CircuitAndOngoingCadenceTests(unittest.TestCase):
    def test_circuit_open_checked_before_shared_budget_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bf = pathlib.Path(tmp) / "budget.json"
            bf.write_text(json.dumps({"schemaVersion": 1, "campaign": "val", "maxRequests": 5, "used": 1}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CHINA_CHESS_MAINTAINER_LOCAL": "1", "CHINA_CHESS_RUN_CLASS": "validation", "CHINA_CHESS_BUDGET_FILE": str(bf), "CHINA_CHESS_BUDGET_MAX": "5"}):
                with (
                    mock.patch.object(source_http, "require_local_collector", return_value=None),
                    mock.patch.object(source_http, "_check_circuit_open", side_effect=source_http.SourceHTTPError("SOURCE_CIRCUIT_OPEN", "open")),
                ):
                    with self.assertRaises(source_http.SourceHTTPError) as ctx:
                        source_http.fetch_bytes("https://chess-results.com/tnr1.aspx", retries=0)
                self.assertEqual(ctx.exception.code, "SOURCE_CIRCUIT_OPEN")
            # Budget MUST remain untouched at 1/5!
            self.assertEqual(json.loads(bf.read_text(encoding="utf-8"))["used"], 1)

    def test_active_ongoing_uses_last_source_check_at_not_cache_noop(self) -> None:
        now_dt = datetime(2026, 12, 31, 20, 0, tzinfo=maintenance.ZONE)
        now_ts = int(now_dt.timestamp())
        pool = {"1475608": {"status": "pending", "date": "2027-01-05", "fideIDs": ["39922723"], "eventName": "Rilton Cup"}}
        cap = {
            "1475608": {
                "status": "complete", "dateBegin": "2026-12-27", "dateEnd": "2027-01-05", "rounds": 4,
                "lastSourceCheckAt": "2026-12-31T12:11:00+08:00",  # > 6h ago!
            }
        }
        # Even though a cache-only scheduled run happened 1h ago (19:00), it MUST be due!
        last_fn = lambda _k: (int(datetime(2026, 12, 31, 19, 0, tzinfo=maintenance.ZONE).timestamp()), "ok", "complete")
        with tempfile.TemporaryDirectory() as tmp:
            q, sk = maintenance.select_event_queue(pool, set(), cap, set(), last_fn, now_ts, now_dt, pathlib.Path(tmp))
        self.assertEqual([x[2] for x in q], ["1475608"])
        self.assertEqual(sk["reasons"]["1475608"], "ongoing-started")


class R32SqlPrecedenceTests(unittest.TestCase):
    def test_sql_respects_min_id_and_excludes_cache_hits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "t.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE http_requests (id INTEGER, ts TEXT, provider TEXT, purpose TEXT, target_id TEXT, status_code INTEGER, cache_hit INTEGER, outcome TEXT, run_id TEXT)"
            )
            conn.executemany(
                "INSERT INTO http_requests VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (50, "2026-12-30", "fide", "pgn-search", "111", 200, 0, "ok", "oldrun"),  # id < 196! MUST be excluded
                    (200, "2026-12-31", "cr", "event-detail:round-1", "222", 200, 0, "ok", "r1"),
                    (201, "2026-12-31", "cr", "event-detail:round-2", "222", 302, 0, "redirect", "r1"),
                    (202, "2026-12-31", "cr", "event-detail:round-3", "222", None, 1, "cache-hit", "r1"),  # cache hit excluded
                    (203, "2026-12-31", "cr", "discover-player", None, 200, 0, "ok", "r2"),  # no target_id
                ],
            )
            conn.commit()
            conn.close()
            cal = shadow.calibrate_empirical_cost(db_path, min_id=196)
            self.assertEqual(cal["telemetryEventRunsCount"], 1)
            self.assertEqual(cal["medianWirePerEvent"], 2)
            self.assertEqual(cal["allSourceBreakdown"]["cacheHits"], 1)
            self.assertEqual(cal["allSourceBreakdown"]["wireWithoutTargetId"], 1)


if __name__ == "__main__":
    unittest.main()
