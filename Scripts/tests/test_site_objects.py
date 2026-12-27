import gzip
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

script = Path(__file__).resolve().parents[2]/".github/actions/prepare-static-site/r2_assets.py"
spec = importlib.util.spec_from_file_location("r2_assets", script)
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


class SiteObjects(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name)/"site"
        self.staging = Path(tmp.name)/"staging"
        self.detail = f"{assets.EVENTS}/tnr123.json"
        self.pgn = f"{assets.BULK}/pgn/tnr123.pgn"
        self.write("data/snapshot.json", {"snapshotId":"fixture"})
        for n in range(256):
            self.write(f"{assets.PLAYERS}/{n:02x}.json",{"snapshotId":"fixture","players":{}})
        self.write(self.detail,{"snapshotId":"fixture","title":"合成赛事"})
        self.write(f"{assets.EVENTS}/manifest.json",{"snapshotId":"fixture","events":[{"path":self.detail}]})
        self.write(self.pgn,b'[Event "Test"]\n')
        self.write(f"{assets.BULK}/manifest.json",{"events":[{"pgnPath":self.pgn,
                  "sha256":assets.sha((self.site/self.pgn).read_bytes())}]})

    def write(self,path,value):
        f=self.site/path
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_bytes(value if isinstance(value,bytes) else json.dumps(value).encode())

    def test_roundtrip_and_deduplication(self):
        originals={p:(self.site/p).read_bytes() for p in assets.inventory(self.site)}
        assets.pack(self.site,self.staging)
        self.assertEqual(len([p for p in self.staging.iterdir() if p.is_file()]),5)
        self.assertTrue((self.staging/"rendered").is_dir())
        self.assertEqual(len(list((self.staging/"rendered").iterdir())),2)
        for path,data in originals.items():
            self.assertFalse((self.site/path).exists())
            table=json.loads((self.site/assets.MAPS/f"{assets.shard(path)}.json").read_bytes())
            digest,raw,size=table["assets"][path]
            compressed=(self.staging/digest).read_bytes()
            self.assertEqual(assets.sha(compressed),digest)
            payload=gzip.decompress(compressed)
            restored=assets.restore(payload,table["tokens"].get(path,{}))
            self.assertEqual((restored,raw,size),(data,assets.sha(data),len(data)))
            if path.startswith("data/index/") and not path.endswith("/manifest.json"):
                rendered=self.staging/"rendered"/raw
                self.assertTrue(rendered.is_file())
                self.assertEqual(gzip.decompress(rendered.read_bytes()),data)

    def test_only_release_fields_reuse_the_object(self):
        def encode(version,time,title="same"):
            raw=json.dumps({"snapshotId":version,"player":{"snapshotId":version,
                            "generatedAt":time,"name":title}},indent=2).encode()
            payload,fields=assets.template(raw,version)
            self.assertEqual(assets.restore(payload,fields),raw)
            return payload
        old=encode("first","2026-12-13")
        self.assertEqual(old,encode("second","2026-12-14"))
        self.assertNotEqual(old,encode("second","2026-12-14","new"))
        with self.assertRaises(ValueError):
            encode("second","2026-12-14","__CHESSDB_snapshotId__")

    def test_invalid_source_never_removes_files(self):
        for name,value in [(self.detail,{"snapshotId":"stale"}),(self.pgn,b"changed"),
                           (assets.PLAYERS+"/unexpected.json",{})]:
            path=self.site/name
            original=path.read_bytes() if path.exists() else None
            self.write(name,value)
            with self.assertRaises(ValueError):
                assets.pack(self.site,self.staging/name)
            self.assertTrue((self.site/self.detail).is_file())
            self.assertTrue((self.site/self.pgn).is_file())
            if original is None:
                path.unlink()
            else:
                path.write_bytes(original)
