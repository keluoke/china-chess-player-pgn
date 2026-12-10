import contextlib
import copy
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_release_snapshot as snapshot
import display_name_fast_path as fast
import snapshot_context


def registry_row(name="韦奕", **fields):
    return dict(fideID="8603405", name="Wei Yi", displayName=name,
                chineseName=name, aliases=[], rating=2700) | fields


class DisplayEditTests(unittest.TestCase):
    def test_dot_punctuation_preserves_keys(self):
        self.assertEqual(fast.display_edit([registry_row()], [registry_row("韦·奕")]), "8603405")

    def test_other_changes_fail_closed(self):
        for row in (registry_row("不同人"), registry_row("韦·奕", rating=2690),
                    registry_row("韦·奕", fideID="8603006"),
                    registry_row("韦·奕", aliases=["different person"]),
                    registry_row()):
            with self.subTest(row=row), self.assertRaises(fast.NotEligible):
                fast.display_edit([registry_row()], [row])
        with self.assertRaisesRegex(fast.NotEligible, "duplicate"):
            fast.display_edit([registry_row(), registry_row()], [registry_row("韦·奕")])

    def test_csv_must_only_change_same_player(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = (Path(tmp) / name for name in ("a.csv", "b.csv"))
            a.write_text("fide_id,notes\n123,a\n", encoding="utf-8")
            b.write_text("fide_id,notes\n123,b\n", encoding="utf-8")
            fast.changed_correction(a, b, "123")
            with self.assertRaises(fast.NotEligible):
                fast.changed_correction(a, b, "124")
            b.write_text("fide_id,notes\n123,b\n124,c\n", encoding="utf-8")
            with self.assertRaises(fast.NotEligible):
                fast.changed_correction(a, b, "123")

    def test_prior_output_hash_must_be_unique_and_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "one.json"
            f.write_bytes(b"{}")
            row = dict(path=f.name, bytes=2, sha256=fast.sha256_file(f))
            fast.strict_receipt_row({"outputs": [row]}, root, Path(f.name))
            with self.assertRaises(fast.NotEligible):
                fast.strict_receipt_row({"outputs": [row, row]}, root, Path(f.name))
            f.write_bytes(b"[]")
            with self.assertRaises(fast.NotEligible):
                fast.strict_receipt_row({"outputs": [row]}, root, Path(f.name))


class ArchiveMemoTests(unittest.TestCase):
    def test_hit_requires_query_paths_and_pgn_bytes_and_returns_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / fast.PGNS / "fide-42" / "all.pgn"
            p.parent.mkdir(parents=True)
            p.write_bytes(b"one")
            results = {"fp:x": {"a": "one"}}
            provider = mock.Mock(side_effect=lambda *args: copy.deepcopy(results))
            memo = fast.ArchiveMemo(provider)
            moves = [{"movesSan": ["e4"]}]
            first = memo(root, {"fp:x"}, moves)
            first["fp:x"]["a"] = "untrusted"
            self.assertEqual(memo(root, {"fp:x"}, moves), results)
            self.assertEqual(provider.call_count, 1)
            p.write_bytes(b"two")
            memo(root, {"fp:x"}, moves)
            memo(root, {"fp:x"}, [{"movesSan": ["d4"]}])
            memo(root, {"fp:other"}, [{"movesSan": ["d4"]}])
            self.assertEqual(provider.call_count, 4)
            p.unlink()
            memo(root, {"fp:other"}, [{"movesSan": ["d4"]}])
            self.assertEqual(provider.call_count, 5)


class OrchestrationTests(unittest.TestCase):
    def run_main(self, flags):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as log:
            root = Path(tmp)
            destination = root / "snapshot.json"
            registry = root / "docs/data/registry/players.json"
            registry.parent.mkdir(parents=True)
            registry.write_text("[]")
            with (mock.patch.dict(os.environ),
                  mock.patch.object(snapshot_context, "_cached", None),
                  mock.patch.object(snapshot, "ROOT", root),
                  mock.patch.object(sys, "argv", ["build_release_snapshot.py", *flags]),
                  mock.patch.object(snapshot, "SNAPSHOT_JSON", destination),
                  mock.patch.object(snapshot, "preflight_builders"),
                  mock.patch.object(snapshot, "input_facts", return_value=[]),
                  mock.patch.object(snapshot, "output_facts", return_value=[]),
                  mock.patch.object(snapshot.subprocess, "run", return_value=mock.Mock(stdout="abc\n")),
                  mock.patch.object(snapshot, "step", return_value={"status": "built"}) as step,
                  mock.patch.object(fast.ReusePlan, "prepare", side_effect=fast.NotEligible("bad checksum")) as plan):
                self.assertEqual(snapshot.main(), 0)
                return step.call_args_list, plan.call_count, log.getvalue()

    def test_default_does_not_attempt_fast_path(self):
        steps, planned, log = self.run_main([])
        self.assertEqual(planned, 0)
        self.assertEqual(len(steps), 35)
        self.assertNotIn("displayNameFastPath", log)

    def test_bad_baseline_uses_all_original_steps(self):
        steps, planned, log = self.run_main(["--display-name-base", "/tmp/base",
                                            "--display-name-base-sha256", "bad"])
        self.assertEqual(planned, 1)
        self.assertEqual(len(steps), 35)
        self.assertIn('"displayNameFastPath": "full"', log)


if __name__ == "__main__":
    unittest.main()
