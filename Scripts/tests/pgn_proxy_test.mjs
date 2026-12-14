import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {gzipSync} from "node:zlib";
import {onRequestGet,onRequestHead} from "../../functions/data/pgn/[[path]].js";
import {siteAsset} from "../../site-assets.mjs";

const hash = bytes => createHash("sha256").update(bytes).digest("hex");
const bucketPath = "data/index/by-player-buckets/34.json";
let packed, corrupt=false;
const env = {ASSETS:{fetch:async url=>{
  const shard = [...bucketPath].reduce((sum,c)=>sum+c.charCodeAt(0),0)%32;
  assert.equal(url.pathname,"/data/site-objects/"+shard+".json");
  const bytes = Buffer.from(JSON.stringify({players:{"8622388":{packages:[packageMetadata]}}}));
  packed = gzipSync(bytes);
  return Response.json({snapshotId:"test",assets:{[bucketPath]:[hash(packed),hash(bytes),bytes.length]}});
}}};

const sha256 = "a".repeat(64);
const logicalPath = "data/pgn/by-player/fide-8622388/all.pgn";
const objectURL = `https://data.chessdb.aigclabs.cc/data/pgn/objects/sha256/aa/${sha256}.pgn`;
const calls = [];
const packageMetadata = {
  pgnPath: logicalPath,
  publicURL: objectURL,
  sha256,
  pgnBytes: 24
};
globalThis.fetch = async (url, options) => {
  calls.push({ url: String(url), options });
  if (String(url).endsWith(".bin")) {
    assert.equal(options.redirect,"manual");
    return new Response(corrupt ? "corrupt" : packed);
  }
  return new Response('[Event "Test"]\n\n1. e4 *\n', {
    status: 200,
    headers: { etag: '"abc123"', "content-length": "24" }
  });
};

const getResponse = await onRequestGet({
  env, params: { path: "by-player/fide-8622388/all.pgn" },
  request: new Request("https://4chess.cc/data/pgn/by-player/fide-8622388/all.pgn?sha=40ac2c4f1873200d")
});
assert.equal(getResponse.status, 200);
assert.equal(getResponse.headers.get("content-type"), "application/x-chess-pgn; charset=utf-8");
assert.equal(getResponse.headers.get("access-control-allow-origin"), "*");
assert.equal(getResponse.headers.get("cache-control"), "public, max-age=60, must-revalidate");
assert.equal(getResponse.headers.get("etag"), `"sha256-${sha256}"`);
assert.match(await getResponse.text(), /^\[Event/);
assert.equal(calls[0].url, `https://data.chessdb.aigclabs.cc/data/site/v1/sha256/${hash(packed).slice(0,2)}/${hash(packed)}.bin`);
assert.equal(calls[1].url, objectURL);
assert.equal(calls[1].options.method, "GET");

const headResponse = await onRequestHead({
  env, params: { path: ["by-player", "fide-8622388", "all.pgn"] },
  request: new Request("https://4chess.cc/data/pgn/by-player/fide-8622388/all.pgn")
});
assert.equal(headResponse.status, 200);
assert.equal(await headResponse.text(), "");
assert.equal(calls[3].url, objectURL);
assert.equal(calls[3].options.method, "HEAD");

const invalidResponse = await onRequestGet({
  env, params: { path: "../secret.pgn" },
  request: new Request("https://4chess.cc/data/pgn/../secret.pgn")
});
assert.equal(invalidResponse.status, 400);
assert.equal(calls.length, 4);

packageMetadata.publicURL = `${objectURL}?unexpected=1`;
const queryMetadataResponse = await onRequestGet({
  env, params: { path: "by-player/fide-8622388/all.pgn" },
  request: new Request("https://4chess.cc/data/pgn/by-player/fide-8622388/all.pgn")
});
assert.equal(queryMetadataResponse.status, 503);

packageMetadata.publicURL = objectURL;
packageMetadata.pgnBytes = 25;
const wrongLengthResponse = await onRequestGet({
  env, params: { path: "by-player/fide-8622388/all.pgn" },
  request: new Request("https://4chess.cc/data/pgn/by-player/fide-8622388/all.pgn")
});
assert.equal(wrongLengthResponse.status, 502);

console.log("PGN compatibility proxy tests passed");

const get = (headers={},method="GET")=>siteAsset({env,request:new Request("https://db.chessdiff.com/"+bucketPath,{headers,method})},"/"+bucketPath);
const first = await get();
const etag = first.headers.get("etag");
assert.equal((await get({"If-None-Match":etag})).status,304);
assert.equal((await get({},"HEAD")).headers.get("etag"),etag);
assert.equal((await get({Range:"bytes=0-3"})).status,206);
assert.equal((await get({Range:"bytes=999999-"})).status,416);
assert.equal((await get({},"POST")).status,405);
assert.equal((await get({Range:"bytes=-4"})).headers.get("content-length"),"4");
packageMetadata.pgnBytes = 26;
assert.notEqual((await get()).headers.get("etag"),etag);
packageMetadata.pgnBytes = 25;
assert.equal((await get()).headers.get("etag"),etag);
corrupt=true;
assert.equal((await get()).status,503);
assert.equal((await get()).headers.get("cache-control"),"no-store");

// Two releases share compressed bytes while retaining byte-exact JSON, ETags and ranges.
const store = new Map();
globalThis.caches = {default:{
  match: async k=>store.get(k.url)?.clone(), put:async(k,v)=>store.set(k.url,v)
}};
const template = gzipSync('{"snapshotId":"__CHESSDB_snapshotId__"}');
let downloads=0;
globalThis.fetch=async()=>{downloads++;return new Response(template);};
const read = (snapshotId,headers={})=>{
  const body=Buffer.from(JSON.stringify({snapshotId}));
  return siteAsset({
    request:new Request('https://db.chessdiff.com/'+bucketPath,{headers}),
    env:{ASSETS:{fetch:async()=>Response.json({snapshotId,
      tokens:{[bucketPath]:{__CHESSDB_snapshotId__:snapshotId}},
      assets:{[bucketPath]:[hash(template),hash(body),body.length]}})}},
    waitUntil:promise=>promise
  },'/'+bucketPath);
};
for(const v of ['one','two','one']) assert.deepEqual(await (await read(v)).json(),{snapshotId:v});
assert.equal(await (await read('one',{Range:'bytes=0-1'})).text(), '{"');
assert.equal(downloads,2);
