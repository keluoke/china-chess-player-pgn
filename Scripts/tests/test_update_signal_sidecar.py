#!/usr/bin/env python3
"""Unit tests for P2B-0B update-signal sidecar."""

from __future__ import annotations

import pathlib
import sys
import unittest

LOCAL_DIR = pathlib.Path(__file__).resolve().parents[1] / "local"
if str(LOCAL_DIR) not in sys.path:
    sys.path.insert(0, str(LOCAL_DIR))

import update_signal_sidecar as sidecar  # noqa: E402


class UpdateSignalSidecarTests(unittest.TestCase):
    def test_synthetic_suite_zero_fp_zero_fn_and_never_suppresses(self) -> None:
        cases = sidecar.run_synthetic_suite()
        outcomes = {c["label"]: c["outcome"] for c in cases}
        self.assertEqual(outcomes["timestamp-and-viewstate-noise"], "trueNegative")
        self.assertEqual(outcomes["mirror-node-and-snode-shift"], "trueNegative")
        self.assertEqual(outcomes["existing-round-score-edit"], "truePositive")
        self.assertEqual(outcomes["standings-revision"], "truePositive")
        self.assertEqual(outcomes["late-pgn-added"], "truePositive")
        self.assertEqual(outcomes["withdraw-and-reupload"], "truePositive")
        rep = sidecar.build_report(pathlib.Path("/nonexistent/evidence-store"))
        self.assertFalse(rep["suppressesFormalRecheck"])


if __name__ == "__main__":
    unittest.main()
