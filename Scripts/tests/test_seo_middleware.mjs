import assert from 'node:assert/strict';
import {onRequest} from '../../functions/_middleware.js';
const target = 'https://db.chessdiff.com';
const old = 'https://chessdb.aigclabs.cc';
const alias = 'https://china-chess-player-pgn.pages.dev';
const routes = {players:{'8602980':'/players/fide-8602980'},events:{'1234567':'/events/1234567'}};
const run = (url,method='GET') => onRequest({request:new Request(url,{method}),env:{ASSETS:{fetch:async()=>Response.json(routes)}},next:async()=>new Response('original',{headers:{'Content-Type':'text/html'}})});
const root = await run(old+'/');
assert.ok([302,301].includes(root.status));
const legacyStatus = root.status;
if (legacyStatus === 302) assert.equal(root.headers.get('cache-control'),'no-store');
for (const [source,path,status] of [
  [old,'/',legacyStatus],
  [old,'/events/1234567/',legacyStatus],
  [old,'/players/fide-8602980.html',legacyStatus],
  [old,'/?fideID=8602980&utm_source=bookmark',legacyStatus],
  [old,'/?event=1234567&round=2&gameId=abc&ply=54',legacyStatus],
  [alias,'/?event=1234567',308],
  [alias,'/names/name-abc',308],
  [target,'/?fideID=8602980',308],
]) {
  const response = await run(source+path,'HEAD');
  assert.equal(response.status,status,path);
  const expected = ({
    '/events/1234567/':'/events/1234567',
    '/players/fide-8602980.html':'/players/fide-8602980',
    '/?fideID=8602980&utm_source=bookmark':'/players/fide-8602980?utm_source=bookmark',
    '/?event=1234567':'/events/1234567',
    '/?fideID=8602980':'/players/fide-8602980',
  })[path] ?? path;
  assert.equal(response.headers.get('location'),target+expected);
  assert.equal((await run(target+expected)).status,200);
}
for (const path of ['/api/v1/manifest.json','/data/pgn/a.pgn','/robots.txt','/sitemap.xml','/indexnow-key.txt','/assets/logo.svg','/players/fide-8602980.json']) {
  assert.equal((await run(old+path)).status,200);
  assert.equal((await run(alias+path)).status,200);
}
assert.equal((await run(old+'/', 'POST')).status,200);
assert.equal((await run(target+'/')).headers.get('x-robots-tag'),null);
assert.equal((await run('https://4chess.cc/events')).status,200);
assert.match((await run('https://preview.china-chess-player-pgn.pages.dev/players')).headers.get('x-robots-tag'),/noindex/);
for (const query of ['view=interactive','game=abc&ply=54','gameId=abc','ply=54','round=2']) {
  const path = '/?fideID=8602980&'+query;
  const migrated=await run(old+path);
  assert.equal(migrated.headers.get('location'),target+path);
  const landed=await run(target+path);
  assert.equal(await landed.text(),'original');
  assert.match(landed.headers.get('x-robots-tag'),/noindex/);
}
console.log('SEO middleware: both hosts, one hop, interactive context and API compatibility passed');
