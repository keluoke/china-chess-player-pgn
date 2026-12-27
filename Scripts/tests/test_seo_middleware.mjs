import {gzipSync} from 'node:zlib';
const packed = pages => new Response(gzipSync(JSON.stringify(pages)));
import assert from 'node:assert/strict';
import {onRequest} from '../../functions/_middleware.js';
const target = 'https://db.chessdiff.com';
const old = 'https://chessdb.aigclabs.cc';
const alias = 'https://china-chess-player-pgn.pages.dev';
const routes = {players:{'8602980':'/players/fide-8602980'},events:{'1234567':'/events/1234567'}};
const run = (url,method='GET') => onRequest({request:new Request(url,{method}),env:{ASSETS:{fetch:async asset=>asset.pathname.endsWith('.bin') ? packed({}) : Response.json(routes)}},next:async()=>new Response('original',{headers:{'Content-Type':'text/html'}})});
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

for (const [lang, prefix] of [['zh', ''], ['en', 'en/']]) {
  const profile = '/players/'+prefix+'fide-8602980';
  const html = '<link rel="canonical" href="'+target+profile+'"><h1>Hou Yifan</h1>';
  const serve = (path,method='GET',content=html) => onRequest({
    request:new Request(target+path,{method}),
    env:{ASSETS:{fetch:async url=>{
      assert.equal(url.pathname,'/data/seo-'+lang+'/'+(8602980 % 256)+'.bin');
      assert.equal(url.search,'');
      return packed({'8602980':content});
    }}},
    next:async()=>new Response('missing',{status:404})
  });
  assert.equal(await (await serve(profile)).text(),html);
  assert.equal(await (await serve('/_seo-active'+profile)).text(),html);
  assert.equal(await (await serve('/_seo-active'+profile,'HEAD')).text(),'');
  assert.equal((await serve('/_seo-active'+profile,'GET','mismatched')).status,503);
  assert.equal((await serve('/_seo-active'+profile+'.html')).status,404);

  assert.equal((await serve(profile)).headers.get('X-Robots-Tag'),null);
  assert.equal(await (await serve(profile,'HEAD')).text(),'');
  assert.equal((await serve(profile+'?utm_source=test')).headers.get('X-Robots-Tag'),null);
  assert.match((await serve(profile+'?q=1')).headers.get('X-Robots-Tag'),/noindex/);
  assert.equal((await serve(profile+'.html')).headers.get('Location'),target+profile);
  assert.equal((await serve('/players/'+prefix+'fide-'+(8602980+256))).status,404);
  assert.equal((await serve(profile,'GET','mismatched')).status,503);
  assert.equal((await run(old+profile)).headers.get('Location'),target+profile);
  assert.equal((await serve(profile+'/?utm_source=old')).headers.get('Location'),target+profile+'?utm_source=old');
  assert.equal((await serve(profile,'GET',html.replace(profile, '/players/wrong'))).status,503);
  const missing = await onRequest({request:new Request(target+profile),env:{ASSETS:{
    fetch:async()=>new Response('missing',{status:404})
  }}});
  assert.equal(missing.status,503);
  assert.equal(missing.headers.get('Cache-Control'),'no-store');
}
for (const [prefix,lang] of [['','zh'],['en/','en']]) {
  const id = 'ev-c3df84806b2deb01';
  const path = '/events/'+prefix+id;
  const html = '<link rel="canonical" href="'+target+path+'">';
  const get = (suffix,method='GET') => onRequest({
    request:new Request(target+path+suffix,{method}),
    env:{ASSETS:{fetch:async url=>{
      assert.equal(url.pathname,'/data/seo-events-'+lang+'/254.bin');
      return packed({[id]:html});
    }}},
    next:async()=>new Response(null,{status:404})
  });
  assert.equal(await (await get('')).text(),html);
  assert.equal(await (await get('','HEAD')).text(),'');
  assert.equal((await get('.html')).headers.get('Location'),target+path);
  assert.match((await get('?q=test')).headers.get('X-Robots-Tag'),/noindex/);
  assert.equal((await run(old+path+'/')).headers.get('Location'),target+path);
}
for (const path of ['/events/en','/events/en/page/2','/events/page/2']) {
  assert.equal(await (await run(target+path)).text(),'original');
}

const cached = new Map();
globalThis.caches = {default:{
  async match(key) { return cached.get(key.url)?.clone(); },
  async put(key,value) { cached.set(key.url,value); }
}};
const page = '/events/en/42';
let reads=0;
const request = (version, query='', method='GET') => onRequest({
  request:new Request(target+page+query,{method}),
  env:{ASSETS:{fetch:async url=>{
    if (!version) return new Response('broken');
    const body = packed({42:'<link rel="canonical" href="'+target+page+'">'+version});
    if (url.pathname.endsWith('digests.json')) {
      const digest = Buffer.from(await crypto.subtle.digest('SHA-256',await body.arrayBuffer())).toString('hex');
      return Response.json(Array(256).fill(digest));
    }
    reads++;
    return body;
  }}},
  waitUntil:promise=>promise
});
assert.equal((await request('a','?q=1')).headers.get('X-SEO-Cache'),'MISS');
const hit=await request('a');
assert.equal(hit.headers.get('X-SEO-Cache'),'HIT');
assert.equal(hit.headers.get('X-Robots-Tag'),null);
assert.equal(await (await request('a','','HEAD')).text(),'');
assert.match(await (await request('b')).text(),/>b$/);
assert.match(await (await request('a')).text(),/>a$/);
assert.equal((await request(null)).status,503);
assert.equal(cached.size,2);
assert.equal(reads,2);
