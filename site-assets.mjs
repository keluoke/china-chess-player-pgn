// Lookup tables are bound to one Pages deployment. Never select an object via a query parameter.
const origin = 'https://data.chessdb.aigclabs.cc/data/site/v1/sha256';
const roots = /^\/data\/(?:index\/(?:event-details|by-player-buckets)|bulk\/lichess-events)\//;
const digestPattern = /^[0-9a-f]{64}$/;
export const isSiteAsset = path => roots.test(path);

async function hash(bytes) {
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,'0')).join('');
}

function error(status,stage="lookup") {
  return new Response(null, {status,headers:{'Cache-Control':'no-store','X-Data-Stage':stage}});
}

export async function siteAsset(context, pathname, request=context.request) {
  if (!isSiteAsset(pathname)) return error(404);
  if (!['GET','HEAD'].includes(request.method)) return error(405);
  const path = pathname.slice(1);
  const part = [...path].reduce((n,c)=>n+c.charCodeAt(0),0) % 32;
  let stage = "lookup";
  try {
    const map = await context.env.ASSETS.fetch(new URL('/data/site-objects/'+part+'.json',request.url));
    if (!map.ok) return error(503);
    const {assets, snapshotId, tokens} = await map.json();
    if (!snapshotId || !assets) return error(503);
    if (!Object.hasOwn(assets,path)) return error(404);
    const [key, raw, size] = assets[path];
    if (!digestPattern.test(key) || !digestPattern.test(raw) ||
        !Number.isSafeInteger(size) || size<1 || size>16*1024*1024) return error(503);
    const etag = '"sha256-'+raw+'"';
    const headers = new Headers({
      'Content-Type':path.endsWith('.json') ? 'application/json; charset=utf-8' : 'application/x-chess-pgn; charset=utf-8',
      'Cache-Control':new URL(request.url).searchParams.get("v") === snapshotId
        ? "public, max-age=31536000, immutable" : "public, no-cache",
      'Access-Control-Allow-Origin':'*',
      'X-Content-Type-Options':'nosniff',
      'X-ChessDB-Snapshot':snapshotId,
      'Accept-Ranges':'bytes',
      ETag:etag
    });
    const condition = request.headers.get('If-None-Match');
    if (condition && condition.split(',').some(v=>v.trim()==='*' || v.trim().replace(/^W\//,'')===etag)) {
      return new Response(null,{status:304,headers});
    }
    headers.set('Content-Length',String(size));
    if (request.method==='HEAD') return new Response(null,{headers});
    const cache = new URL(request.url).origin === 'https://db.chessdiff.com' && globalThis.caches?.default;
    const cacheKey = cache && new Request('https://db.chessdiff.com'+pathname+'?__verified='+encodeURIComponent(snapshotId)+'-'+key+'-'+raw);
    const hit = cache && await cache.match(cacheKey).catch(()=>null);
    headers.set('X-Data-Cache',hit ? 'HIT' : cache ? 'MISS' : 'BYPASS');
    let data;
    if (hit) {
      if (!request.headers.has('Range')) return new Response(hit.body,{headers});
      data = await hit.arrayBuffer();
    } else {
      const url = origin+'/'+key.slice(0,2)+'/'+key+'.bin';
      // Workers supports manual redirects. Reject any non-200 without following it.
      stage = 'fetch';
      const response = await fetch(url,{redirect:'manual',cf:{cacheEverything:true,cacheTtl:86400}});
      if (response.status!==200) return error(503,'object-'+response.status);
      stage = 'compressed';
      const packed = await response.arrayBuffer();
      if (await hash(packed)!==key) return error(503,stage);
      stage = 'inflate';
      const stream = new Response(packed).body.pipeThrough(new DecompressionStream('gzip'));
      data = await new Response(stream).arrayBuffer();
      if (tokens?.[path]) {
        let json = new TextDecoder('utf-8',{fatal:true}).decode(data);
        for (const [token,value] of Object.entries(tokens[path])) json = json.replaceAll(token,()=>value);
        data = new TextEncoder().encode(json).buffer;
      }
      if (data.byteLength!==size || await hash(data)!==raw) return error(503,stage);
      if (cache) context.waitUntil(cache.put(cacheKey,new Response(data,{
        headers:{'Cache-Control':'public, max-age=86400','Content-Type':headers.get('Content-Type')}
      })).catch(()=>{}));
    }
    const range = /^bytes=(\d*)-(\d*)$/.exec(request.headers.get('Range') || '');
    const validator = request.headers.get('If-Range');
    if (range && (range[1] || range[2]) && (!validator || validator===etag)) {
      const start = range[1] ? Number(range[1]) : Math.max(0,size-Number(range[2]));
      const end = range[1] && range[2] ? Math.min(size-1,Number(range[2])) : size-1;
      if (start>end) return new Response(null,{status:416,headers:{'Content-Range':'bytes */'+size,'Cache-Control':'no-store'}});
      headers.set('Content-Range',`bytes ${start}-${end}/${size}`);
      headers.set('Content-Length',String(end-start+1));
      return new Response(data.slice(start,end+1),{status:206,headers});
    }
    return new Response(data,{headers});
  } catch {
    return error(503,stage);
  }
}
