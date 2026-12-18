"""Verify the public index against a full scan using the browser search module."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class SearchTests(unittest.TestCase):
    def test_browser_query_contract(self):
        sys.path.insert(0,str(ROOT/'.github/actions/prepare-static-site'))
        try:
            from archive import slot
            from search_index import publish_search
        finally:
            sys.path.pop(0)
        rows = [([str(9000+i),"王明" if i%2 else "王明远",2000,"CHN",150,
                  ["123"] if i%2 else [],[]],"Wang Ming") for i in range(300)]
        rows.append((["r1-9","甲乙",None,"",1,[],[]],"abc bcd"))
        events = [["123","杭州站","2025-02-01","公开"]]
        data = {}
        publish_search(data.__setitem__,slot,rows,events,[dict(t="123",s="杭州站",y=2025)])
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/"package.json").write_text('{"type":"module"}')
            for name in ("search.js","data.js"):
                (Path(tmp)/name).write_bytes((ROOT/"docs/archive"/name).read_bytes())
            folder = Path(tmp)/"archive-data/v"
            folder.mkdir(parents=True)

            def write(value):
                raw = json.dumps(value).encode()
                digest = hashlib.sha256(raw).hexdigest()[:32]
                (folder/(digest+".json")).write_bytes(raw)
                return [digest,len(raw)]

            index = write({k:write(v) for k,v in data.items()})
            (folder.parent/"manifest.json").write_text(json.dumps({"index":index}))
            subprocess.run(["node","--input-type=module","-e","""
import fs from "node:fs";
import assert from "node:assert/strict";
globalThis.fetch=async path=>({ok:true,json:async()=>JSON.parse(fs.readFileSync(process.argv[1]+path))});
const {candidates}=await import("./search.js");
for(const q of ["王明","Wang M","ming","9",""]){
 const a=await candidates(q,"","players",20,0);
 assert.equal(a.rows.length,20);
 const b=await candidates(q,"","players",180,0);
 assert.equal(b.rows.length,180);
 assert.deepEqual(b.rows.slice(0,20),a.rows);
}
assert.equal((await candidates("王明","","players",20,0)).rows[0][0],"9001");
assert.equal((await candidates("王","2025/杭州站","players",20,0)).count,150);
assert.equal((await candidates("abcd","","players",20,0)).count,0);
assert.equal((await candidates("乙","","players",20,0)).count,1);
assert.equal((await candidates("2025 杭州","","events",20,0)).catalog.length,1);
""",tmp],cwd=tmp,check=True)
