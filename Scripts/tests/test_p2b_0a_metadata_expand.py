#!/usr/bin/env python3
"""Unit tests for P2B-0A cb_alleDetails historical metadata expansion."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import sync_chess_results_event as sce  # noqa: E402

STARTING_HTML = (
    "<html><body><h2>Frozen Open</h2>"
    "<table><tr><th>No.</th><th>Name</th><th>Rtg</th><th>FED</th></tr>"
    "<tr><td>1</td><td>Alice</td><td>1700</td><td>CHN</td></tr>"
    "<tr><td>2</td><td>Bob</td><td>1650</td><td>ENG</td></tr></table>"
    "<a href='tnr1554627.aspx?lan=1&art=2&rd=1'>Rd 1</a></body></html>"
)
STANDINGS_HTML = (
    "<html><body><h2>Frozen Open</h2><h3>Final Ranking after 1 Rounds</h3>"
    "<table><tr><th>Rk.</th><th>SNo</th><th>Name</th><th>Rtg</th><th>FED</th><th>Pts.</th></tr>"
    "<tr><td>1</td><td>1</td><td>Alice</td><td>1700</td><td>CHN</td><td>1</td></tr>"
    "<tr><td>2</td><td>2</td><td>Bob</td><td>1650</td><td>ENG</td><td>0</td></tr></table></body></html>"
)
COLLAPSED_DETAILS = (
    "<html><body><h2>Frozen Open</h2>"
    "<form action='tnr1554627.aspx?lan=1&art=0&turdet=YES'>"
    "<input type='hidden' name='__VIEWSTATE' value='VS'/>"
    "<input type='submit' name='cb_alleDetails' value='Show tournament details'/>"
    "</form><div>older than 5 days</div></body></html>"
)
EXPANDED_DETAILS = (
    "<html><body><h2>Frozen Open</h2>"
    "<table><tr><td>Date</td><td>2026/12/19 to 2026/12/20</td></tr></table>"
    "<a href='https://ratings.fide.com/tournament_information.phtml?event=499622'>499622</a>"
    "</body></html>" + (" " * 200)
)
ROUND1_HTML = (
    "<html><body><h2>Frozen Open</h2><h3>Pairing/Results Round 1</h3>"
    "<table><tr><th>Bo.</th><th>No.</th><th>White</th><th>Result</th><th>Black</th><th>No.</th></tr>"
    "<tr><td>1</td><td>1</td><td>Alice</td><td>1 - 0</td><td>Bob</td><td>2</td></tr></table></body></html>"
)


class P2B0AMetadataExpandTests(unittest.TestCase):
    def _run_with_expanded(self, expanded_ret):
        def fake_fetch(tid, art, round_no, timeout, retries):
            if art == 0 and round_no is None:
                return STARTING_HTML, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0"
            if art == 1:
                return STANDINGS_HTML, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=1"
            if art == sce.TOURNAMENT_DETAILS_ART:
                return COLLAPSED_DETAILS, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES"
            return ROUND1_HTML, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=2&rd=1"

        with tempfile.TemporaryDirectory() as tmp:
            store = sce.PageStore(pathlib.Path(tmp) / "raw", [], offline=False, reuse_cache=False)
            collector = sce.EventCollector("1554627", sce.CollectOptions(delay=0), store)
            with mock.patch.object(sce, "fetch_page_body", side_effect=fake_fetch), \
                 mock.patch.object(sce, "expand_tournament_details_body", return_value=expanded_ret):
                payload = collector.collect()
            saved = sorted(p.name for p in (pathlib.Path(tmp) / "raw" / "tnr1554627").glob("*.html.gz"))
            return payload, saved

    def test_recovers_fide_event_id_and_dates_and_saves_both_pages(self) -> None:
        payload, saved = self._run_with_expanded((EXPANDED_DETAILS, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES"))
        self.assertEqual(payload["fideEventID"], "499622")
        self.assertEqual(payload["dateBegin"], "2026-12-19")
        self.assertEqual(payload["dateEnd"], "2026-12-20")
        self.assertIn("tournament-details.html.gz", saved)
        self.assertIn("tournament-details-expanded.html.gz", saved)

    def test_unchanged_or_still_missing_triggers_r20_protection(self) -> None:
        payload, _ = self._run_with_expanded((COLLAPSED_DETAILS + (" " * 200), "https://s2.chess-results.com/tnr1554627.aspx"))
        self.assertIsNone(payload["fideEventID"])
        existing = {**payload, "fideEventID": "499622", "captureStatus": "complete"}
        with self.assertRaises(sce.EventCaptureError) as ctx:
            sce.merge_event_payload(existing, payload)
        self.assertEqual(ctx.exception.code, "EVENT_DATA_REGRESSION")

    def test_different_fide_event_id_blocked_by_r20(self) -> None:
        diff_html = EXPANDED_DETAILS.replace("499622", "999999")
        payload, _ = self._run_with_expanded((diff_html, "https://s2.chess-results.com/tnr1554627.aspx"))
        self.assertEqual(payload["fideEventID"], "999999")
        existing = {**payload, "fideEventID": "499622", "captureStatus": "complete"}
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(existing, payload)

    def test_truncated_html_falls_back_safely(self) -> None:
        payload, saved = self._run_with_expanded(None)
        self.assertIsNone(payload["fideEventID"])
        self.assertNotIn("tournament-details-expanded.html.gz", saved)

    def test_extract_details_form_real_attribute_order(self) -> None:
        html = (
            "<html><body><form action='tnr1554627.aspx?lan=1&amp;art=0&amp;turdet=YES'>"
            "<input type='hidden' name='__VIEWSTATE' value='VS123'/>"
            "<input type='hidden' name='__EVENTVALIDATION' value='EV456'/>"
            '<input type="submit" value="Show tournament details" id="cb_alleDetails" name="cb_alleDetails" style="width:250px;" />'
            "</form></body></html>"
        )
        res = sce._extract_details_form(html, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES")
        self.assertIsNotNone(res)
        action_url, fields, btn_val = res
        self.assertEqual(action_url, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES")
        self.assertEqual(fields["__VIEWSTATE"], "VS123")
        self.assertEqual(fields["__EVENTVALIDATION"], "EV456")
        self.assertEqual(btn_val, "Show tournament details")

    def test_expand_tournament_details_body_posts_form_end_to_end(self) -> None:
        import email.message
        import urllib.parse

        captured = {}
        headers = email.message.Message()
        headers["Content-Type"] = "text/html; charset=utf-8"

        def fake_fetch_bytes(req, **kwargs):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["data"] = urllib.parse.parse_qs(req.data.decode("utf-8"))
            return EXPANDED_DETAILS.encode("utf-8"), req.full_url, headers

        html = (
            "<html><body><form action='tnr1554627.aspx?lan=1&amp;art=0&amp;turdet=YES'>"
            "<input type='hidden' name='__VIEWSTATE' value='VS123'/>"
            '<input type="submit" value="Show tournament details" id="cb_alleDetails" name="cb_alleDetails" />'
            "</form></body></html>"
        )
        with mock.patch.object(sce, "fetch_bytes", side_effect=fake_fetch_bytes):
            res = sce.expand_tournament_details_body(
                "1554627", html, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES", 30, 1
            )
        self.assertIsNotNone(res)
        body, final_url = res
        self.assertIn("499622", body)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["data"]["__VIEWSTATE"], ["VS123"])
        self.assertEqual(captured["data"]["cb_alleDetails"], ["Show tournament details"])
        self.assertEqual(final_url, "https://s2.chess-results.com/tnr1554627.aspx?lan=1&art=0&turdet=YES")


if __name__ == "__main__":
    unittest.main()
