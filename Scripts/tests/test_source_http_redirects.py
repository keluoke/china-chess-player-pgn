"""Offline regressions for R12 cross-domain redirect Host handling and HTTP errors."""

from __future__ import annotations

import io
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Scripts"))

import source_http  # noqa: E402


class FakeResponse:
    def __init__(self, body: bytes, url: str, status: int = 200, content_type: str = "text/html"):
        self._body = body
        self._url = url
        self.status = status
        import email.message
        msg = email.message.Message()
        msg["Content-Type"] = content_type
        self.headers = msg

    def read(self):
        return self._body

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SourceHttpRedirectTests(unittest.TestCase):
    def test_cross_domain_redirect_strips_host_and_sensitive_headers(self):
        req = urllib.request.Request(
            "https://chess-results.com/fed.aspx?lan=1&fed=CHN",
            headers={
                "Host": "chess-results.com",
                "User-Agent": "TestUA",
                "Authorization": "Bearer secret",
                "Cookie": "sid=abc",
            },
        )
        req.add_unredirected_header("Host", "chess-results.com")
        cloned = source_http._clone_redirect_request(req, "https://s3.chess-results.com/fed.aspx?lan=1&fed=CHN", 302)
        self.assertEqual(cloned.full_url, "https://s3.chess-results.com/fed.aspx?lan=1&fed=CHN")
        lower_headers = {k.lower() for k in cloned.headers}
        self.assertNotIn("host", lower_headers)
        self.assertNotIn("authorization", lower_headers)
        self.assertNotIn("cookie", lower_headers)
        self.assertIn("user-agent", lower_headers)
        self.assertNotIn("host", {k.lower() for k in cloned.unredirected_hdrs})

    def test_relative_redirect_and_302_vs_307_method_semantics(self):
        post_req = urllib.request.Request(
            "https://s3.chess-results.com/search.aspx",
            data=b"a=1",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Authorization": "Bearer x"},
            method="POST",
        )
        r302 = source_http._clone_redirect_request(post_req, "/tnr123.aspx?art=0", 302)
        self.assertEqual(r302.full_url, "https://s3.chess-results.com/tnr123.aspx?art=0")
        self.assertEqual(r302.get_method(), "GET")
        self.assertIsNone(r302.data)
        self.assertIn("authorization", {k.lower() for k in r302.headers})  # same origin

        r307 = source_http._clone_redirect_request(post_req, "https://s2.chess-results.com/search.aspx", 307)
        self.assertEqual(r307.get_method(), "POST")
        self.assertEqual(r307.data, b"a=1")
        self.assertNotIn("authorization", {k.lower() for k in r307.headers})  # cross origin

    def test_redirect_loop_404_and_429_no_retry_and_no_false_reset(self):
        results = []

        def fake_record(provider, success, force_circuit=False):
            results.append((success, force_circuit))

        # 1. Redirect loop stops immediately without retrying
        def loop_open(req, timeout=60, context=None):
            loc = "https://s3.chess-results.com/b" if req.full_url.endswith("/a") else "https://chess-results.com/a"
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": loc}, io.BytesIO(b""))

        with (
            mock.patch.object(source_http, "require_local_collector"),
            mock.patch.object(source_http, "_reserve_request"),
            mock.patch.object(source_http, "_record_result", side_effect=fake_record),
            mock.patch.object(source_http, "_emit_telemetry"),
            mock.patch.object(source_http, "_open_url_single_hop", side_effect=loop_open) as m_open,
        ):
            with self.assertRaises(source_http.SourceHTTPError) as ctx:
                source_http.fetch_bytes("https://chess-results.com/a", retries=2)
            self.assertEqual(ctx.exception.code, "SOURCE_REDIRECT_LOOP")
            self.assertEqual(m_open.call_count, 2)
            self.assertEqual(results, [(False, False)])  # 302s never reset consecutiveFailures!

        # 2. 302 -> 404 stops on attempt 0 with SOURCE_HTTP_404
        results.clear()
        calls = []

        def redir_404(req, timeout=60, context=None):
            calls.append((req.full_url, req.headers.get("Host")))
            if "s3." not in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "https://s3.chess-results.com/tnr1.aspx"}, io.BytesIO(b""))
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

        with (
            mock.patch.object(source_http, "require_local_collector"),
            mock.patch.object(source_http, "_reserve_request"),
            mock.patch.object(source_http, "_record_result", side_effect=fake_record),
            mock.patch.object(source_http, "_emit_telemetry"),
            mock.patch.object(source_http, "_open_url_single_hop", side_effect=redir_404),
        ):
            with self.assertRaises(source_http.SourceHTTPError) as ctx:
                source_http.fetch_bytes("https://chess-results.com/tnr1.aspx", retries=2)
            self.assertEqual(ctx.exception.code, "SOURCE_HTTP_404")
            self.assertEqual(len(calls), 2)  # NO retries!
            self.assertEqual(results, [(False, False)])

        # 3. 429 trips circuit breaker immediately without retry
        results.clear()
        with (
            mock.patch.object(source_http, "require_local_collector"),
            mock.patch.object(source_http, "_reserve_request"),
            mock.patch.object(source_http, "_record_result", side_effect=fake_record),
            mock.patch.object(source_http, "_emit_telemetry"),
            mock.patch.object(source_http, "_open_url_single_hop", side_effect=urllib.error.HTTPError("https://s3.chess-results.com/x", 429, "Too Many", {}, io.BytesIO(b""))) as m429,
        ):
            with self.assertRaises(source_http.SourceHTTPError) as ctx:
                source_http.fetch_bytes("https://s3.chess-results.com/x", retries=2)
            self.assertEqual(ctx.exception.code, "SOURCE_BLOCKED_OR_RATE_LIMITED")
            self.assertEqual(m429.call_count, 1)
            self.assertEqual(results, [(False, True)])

    def test_shared_budget_file_blocks_at_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            bpath = pathlib.Path(tmp) / "budget.json"
            with mock.patch.dict(os.environ, {"CHINA_CHESS_BUDGET_FILE": str(bpath), "CHINA_CHESS_BUDGET_MAX": "2"}):
                source_http._reserve_shared_budget("fide", "https://ratings.fide.com/a", "GET")
                source_http._reserve_shared_budget("chess-results", "https://s3.chess-results.com/b", "GET")
                with self.assertRaises(source_http.SourceHTTPError) as ctx:
                    source_http._reserve_shared_budget("fide", "https://ratings.fide.com/c", "GET")
                self.assertEqual(ctx.exception.code, "VISIT_BUDGET_EXHAUSTED")


if __name__ == "__main__":
    unittest.main()
