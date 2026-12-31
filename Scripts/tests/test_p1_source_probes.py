"""Offline unit tests for the D9 hard wire-budget guard in p1_source_probes."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Scripts"))
sys.path.insert(0, str(ROOT / "Scripts/local"))

import p1_source_probes as p1  # noqa: E402


class WireBudgetTests(unittest.TestCase):
    def test_persistent_budget_blocks_at_cap_and_refuses_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            b1 = p1.WireBudget(root, max_requests=3)
            self.assertEqual(b1.reserve_one("a", "H01", "GET", "https://s3.chess-results.com/fed.aspx"), 1)
            self.assertEqual(b1.reserve_one("b", "H01", "GET", "https://s3.chess-results.com/fed.aspx"), 2)
            # Re-open with a larger requested cap: must retain the lower persisted cap!
            b2 = p1.WireBudget(root, max_requests=30)
            self.assertEqual(b2.max_requests, 3)
            self.assertEqual(b2.reserve_one("c", "H01", "GET", "https://s3.chess-results.com/fed.aspx"), 3)
            with self.assertRaises(p1.BudgetExhaustedError):
                b2.reserve_one("d", "H01", "GET", "https://s3.chess-results.com/fed.aspx")
            self.assertEqual(b2.used, 3)
            self.assertEqual(b2.remaining, 0)

    def test_redirect_hops_are_each_charged(self):
        import io
        import urllib.error
        import urllib.request

        class FakeResp:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"<html><body>ok</body></html>"

            def geturl(self):
                return "https://s3.chess-results.com/final.aspx"

        class FakeOpener:
            def __init__(self):
                self.calls = 0

            def open(self, req, timeout=45):
                self.calls += 1
                if self.calls == 1:
                    raise urllib.error.HTTPError(
                        req.full_url,
                        302,
                        "Found",
                        {"Location": "https://s2.chess-results.com/final.aspx"},
                        io.BytesIO(b""),
                    )
                return FakeResp()

        with tempfile.TemporaryDirectory() as tmp:
            budget = p1.WireBudget(pathlib.Path(tmp), max_requests=5)
            opener = FakeOpener()
            with (
                mock.patch.object(p1, "require_local_collector"),
                mock.patch.object(p1, "reserve_provider_request"),
                mock.patch.object(p1, "record_provider_result"),
                mock.patch.object(p1, "record_http_request"),
                mock.patch.object(p1, "_strip_proxy_opener", return_value=opener),
            ):
                res = p1.wire_fetch(
                    budget,
                    label="redir-test",
                    hypothesis="H01",
                    url="https://s3.chess-results.com/fed.aspx?lan=1&fed=CHN",
                )
            self.assertEqual(res["hops"], 1)
            self.assertEqual(budget.used, 2)
            lines = (pathlib.Path(tmp) / "probe-log.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)

    def test_cross_process_budget_lock_and_campaign_isolation(self):
        import concurrent.futures

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            b1 = p1.WireBudget(root, max_requests=3, campaign="round1")
            b1.reserve_one("r1", "H01", "GET", "https://s3.chess-results.com/fed.aspx")
            b2 = p1.WireBudget(root, max_requests=5, campaign="round2")
            self.assertEqual(b2.used, 0)
            self.assertNotEqual(b1.path, b2.path)

            def _try_reserve(i: int) -> bool:
                try:
                    w = p1.WireBudget(root, max_requests=5, campaign="round2")
                    w.reserve_one(f"t{i}", "H01", "GET", "https://s3.chess-results.com/fed.aspx")
                    return True
                except p1.BudgetExhaustedError:
                    return False

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                outcomes = list(pool.map(_try_reserve, range(20)))
            self.assertEqual(sum(outcomes), 5)
            self.assertEqual(b2.used, 5)
            self.assertEqual(b1.used, 1)

    def test_r17_reconcile_external_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            b = p1.WireBudget(root, max_requests=20, campaign="round2")
            for _ in range(9):
                b.reserve_one("p", "H08", "GET", "https://s3.chess-results.com/fed.aspx")
            r1 = b.reconcile_external("20261230-225848-f2e8023b", 1, "H11 1554627")
            r2 = b.reconcile_external("20261230-225942-d01d3b9e", 1, "H11 1573407")
            r3 = b.reconcile_external("20261230-225848-f2e8023b", 1, "H11 1554627 dup")
            self.assertEqual(r1["used"], 10)
            self.assertEqual(r2["used"], 11)
            self.assertEqual(r3["used"], 11)
            self.assertTrue(r3["alreadyReconciled"])
            self.assertEqual(b.remaining, 9)


if __name__ == "__main__":
    unittest.main()
