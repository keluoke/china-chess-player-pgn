"""Report-only input identity and downstream binding."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / ".github/scripts/brilliancy_archive_shadow.py"
SPEC = importlib.util.spec_from_file_location("brilliancy_archive_shadow", SOURCE)
shadow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shadow)


class ArchiveShadowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = shadow.ARCHIVE / "fide-42/all.pgn"
        for path in [self.archive, shadow.REGISTRY, shadow.MANUAL / "withdrawals.json",
                     shadow.APPROVED / "manifest.json", shadow.APPROVED / "42.json"]:
            self.write(path, b"old")
        self.write(Path("docs/data/snapshot.json"),
                   json.dumps({"inputCommit": "a" * 40, "snapshotId": "snap"}).encode())

    def write(self, path, data):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def compare(self, token, requested, actual):
        with patch.object(shadow, "checkout", return_value=actual), patch.dict(
            shadow.os.environ, {"GITHUB_STEP_SUMMARY": ""}
        ), contextlib.redirect_stdout(io.StringIO()) as captured:
            shadow.compare(self.root, token, requested)
        return json.loads(captured.getvalue())["status"]

    def test_reference_binds_exact_archive_registry_and_bundle(self):
        a = "a" * 40
        token = shadow.identity(self.root)
        self.assertEqual(self.compare(token, a, a), "reference_matches_rebuild")
        for path in [self.archive, shadow.REGISTRY, shadow.MANUAL / "withdrawals.json",
                     shadow.APPROVED / "42.json"]:
            with self.subTest(path=path):
                self.write(path, b"new")
                self.assertEqual(self.compare(token, a, a), "reference_differs")
                self.write(path, b"old")

    def test_refuses_to_certify_batched_or_stale_runs(self):
        a, b = "a" * 40, "b" * 40
        token = shadow.identity(self.root)
        self.assertEqual(self.compare(token, a, b), "not_comparable")
        self.assertEqual(self.compare(token, b, b), "not_comparable")
        self.assertEqual(self.compare("bogus", a, a), "not_comparable")

    def test_symlink_file_and_empty_reference_are_not_certified(self):
        file = self.root / self.archive
        file.unlink()
        with self.assertRaisesRegex(ValueError, "SHADOW_REFERENCE_INCOMPLETE"):
            shadow.identity(self.root)
        file.symlink_to(self.root / shadow.REGISTRY)
        with self.assertRaisesRegex(ValueError, "SHADOW_REFERENCE_INCOMPLETE"):
            shadow.identity(self.root)
