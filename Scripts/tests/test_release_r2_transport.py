import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

LOCAL = pathlib.Path(__file__).resolve().parents[1] / "local"
sys.path.insert(0, str(LOCAL))
import publish_data_via_api as publish
import release_r2_transport as transport
import run_manager


class Missing(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 404}}


class Bucket:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.fail_at = None

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise Missing()
        data = self.objects[Key]
        return {"Body": io.BytesIO(data), "ContentLength": len(data)}

    def put_object(self, *, Bucket, Key, Body):
        if len(self.puts) == self.fail_at:
            raise OSError("simulated interruption")
        self.puts.append(Key)
        self.objects[Key] = Body


PATH = "data/generated/chess-results-event-details/tnr1533745.json"


def item(path, data):
    return {"path": path, "operation": "upsert", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "deliveryBaseBlobOid": None, "deliveryBaseSha256": None}


class ReleaseR2Test(unittest.TestCase):
    def test_restart_only_uploads_missing_chunks_and_rejects_corruption(self):
        bucket = Bucket()
        data = b"x" * transport.CHUNK_SIZE + b"y" * transport.CHUNK_SIZE + b"last"
        prepared = [(item(PATH, data), data, None)]
        bucket.fail_at = 1
        with self.assertRaises(OSError):
            transport.upload(prepared, bucket, "chess-data")
        bucket.fail_at = None
        p = transport.upload(prepared, bucket, "chess-data")
        self.assertEqual(len(bucket.puts), 3)
        self.assertEqual(len(p["files"][PATH]), 3)
        self.assertEqual(transport.upload(prepared, bucket, "chess-data"), p)
        self.assertEqual(len(bucket.puts), 3)
        bucket.objects[bucket.puts[-1]] = b"bad!"
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            transport.upload(prepared, bucket, "chess-data")
        self.assertEqual(len(bucket.puts), 3)

    def test_synthetic_release_reuses_original_hash_and_conflict_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = pathlib.Path(temp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo).decode().strip()
            git("init", "-q")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@localhost")
            git("commit", "--allow-empty", "-qm", "base")
            base = git("rev-parse", "HEAD")
            data = b"{" + b" " * transport.CHUNK_SIZE + b"}\n"
            manifest = {"schemaVersion": 1, "runId": "test-release", "baseCommit": base,
                        "deliveryBaseCommit": base, "source": {"source": "Chess-Results", "releasePolicy": "full-data"},
                        "files": [item(PATH, data)]}
            bucket = Bucket()
            manifest[transport.FIELD] = transport.upload([(manifest["files"][0], data, None)], bucket, "chess-data")
            marker = repo / run_manager.MANIFEST_PATH
            marker.parent.mkdir(parents=True)
            marker.write_text(json.dumps(manifest))
            git("add", run_manager.MANIFEST_PATH)
            git("commit", "-qm", "transport pointer")
            incoming = git("rev-parse", "HEAD")
            git("checkout", "--detach", "-q", base)
            candidate = transport.materialize(repo, incoming, bucket, "chess-data")
            self.assertEqual(git("status", "--porcelain"), "")
            self.assertEqual(git("rev-parse", "HEAD"), base)
            target = repo / PATH
            target.parent.mkdir(parents=True)
            target.write_bytes(b"another publication")
            git("add", PATH)
            git("commit", "-qm", "different input")
            with self.assertRaisesRegex(run_manager.RunManagerError, "main"):
                run_manager.apply_release(repo, candidate, None)
            self.assertEqual(target.read_bytes(), b"another publication")
            self.assertEqual(git("status", "--porcelain"), "")
            git("checkout", "--detach", "-q", base)
            result = run_manager.apply_release(repo, candidate, None)
            self.assertEqual(result["runId"], "test-release")
            self.assertEqual(target.read_bytes(), data)

    def test_selected_tree_requests_only_necessary_directories(self):
        def lookup(repo, method, path):
            self.assertEqual(method, "GET")
            return {"tree": {
                "/git/trees/root": [{"path":"data","type":"tree","sha":"data"},
                                    {"path":"docs","type":"tree","sha":"not-requested"}],
                "/git/trees/data": [{"path":"x","mode":"100644","type":"blob","sha":"present"}],
            }[path]}
        with mock.patch.object(publish, "api", side_effect=lookup):
            self.assertEqual(publish.selected_tree_oids("o/r", "root", ["data/x", "data/missing"]), {"data/x":"present"})


if __name__ == "__main__":
    unittest.main()
