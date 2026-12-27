import {isSiteAsset,siteAsset} from '../site-assets.mjs';
const ORIGIN = 'https://db.chessdiff.com';
const LEGACY_HOST = 'chessdb.aigclabs.cc';
const LEGACY_REDIRECT_STATUS = 301;
const PAGES_ALIAS = 'china-chess-player-pgn.pages.dev';
const htmlPath = path => path === '/' || path === '/index.html' || /^\/(?:brilliancies|events|leaderboards|master-series|players|names|about|methodology|developers|coverage|contribute)(?:\/[a-zA-Z0-9_-]+)*\/?(?:\.html)?$/.test(path);
const interactionKeys = ['q', 'eventFocus', 'round', 'player', 'game', 'gameId', 'ply'];
const redirect = (url, status) => new Response(null, {status, headers: {
  Location: url.href,
  ...(status === 302 ? {'Cache-Control': 'no-store'} : {}),
}});
// The deployment packs pre-rendered, certified HTML by FIDE ID or ASCII event slug.
// ASSETS is bound to this release, so a rollback also restores the matching pages.
async function packedPage(context, url, match, event) {
  const [, prefix = '', id] = match;
  const lang = prefix ? 'en' : 'zh';
  const path = (event ? '/events/' + prefix : '/players/' + prefix + 'fide-') + id;
  const group = event ? 'events-' + lang : lang;
  const bucket = event ? [...id].reduce((n, c) => (31 * n + c.charCodeAt(0)) % 256, 0) : Number(id) % 256;
  if (url.pathname !== path) {
    url.pathname = path;
    return redirect(url, 308);
  }
  try {
    const cache = url.origin === ORIGIN && globalThis.caches?.default;
    const folder = '/data/seo-'+group+'/';
    let version;
    let key;
    if (cache) {
      const index = await context.env.ASSETS.fetch(new URL('/data/seo-'+group+'-digests.json',url));
      if (!index.ok) throw new Error('Missing deployment index');
      version = (await index.json())[bucket];
      if (!/^[a-f0-9]{64}$/.test(version)) throw new Error('Invalid bucket digest');
      key = new Request(ORIGIN + path + '?__seo=' + version);
      const hit = await cache.match(key).catch(() => null);
      if (hit) {
        const headers = new Headers(hit.headers);
        headers.set('X-SEO-Cache','HIT');
        return new Response(context.request.method === 'HEAD' ? null : hit.body, {headers});
      }
    }
    const asset = await context.env.ASSETS.fetch(new URL(folder+bucket+'.bin',url));
    if (!asset.ok) throw new Error('Missing bucket');
    const bytes = await asset.arrayBuffer();
    if (cache) {
      const digest = await crypto.subtle.digest('SHA-256',bytes);
      if (Array.from(new Uint8Array(digest), b=>b.toString(16).padStart(2,'0')).join('') !== version)
        throw new Error('Bucket digest mismatch');
    }
    const stream = new Response(bytes).body.pipeThrough(new DecompressionStream('gzip'));
    const pages = await new Response(stream).json();
    if (!Object.hasOwn(pages, id)) return context.next();
    const html = pages[id];
    if (typeof html !== 'string' || !html.includes('<link rel="canonical" href="' + ORIGIN + path + '">')) {
      throw new Error('Mismatched page');
    }
    const response = new Response(html, {headers: {
      'Content-Type':'text/html; charset=utf-8',
      'Cache-Control':'public, max-age=300',
      'X-Content-Type-Options':'nosniff'
    }});
    if (key) context.waitUntil(cache.put(key,response.clone()).catch(() => {}));
    response.headers.set('X-SEO-Cache', key ? 'MISS' : 'BYPASS');
    return context.request.method === 'HEAD' ? new Response(null,{headers:response.headers}) : response;
  } catch {
    return new Response(null, {status:503, headers:{'Cache-Control':'no-store','Retry-After':'60'}});
  }
}

export async function onRequest(context) {
  const url = new URL(context.request.url);
  // The zone rewrites canonical requests to this prefix before selecting a Worker.
  // When those routes are detached, serve the same certified page from this Pages deployment.
  if (url.pathname.startsWith('/_seo-active/') && ['GET', 'HEAD'].includes(context.request.method)) {
    const original = url.pathname.slice('/_seo-active'.length);
    const event = original.match(/^\/events\/(en\/)?((?:archive-|ev-)[a-zA-Z0-9_-]+|[0-9]+)$/);
    const match = event || original.match(/^\/players\/(en\/)?fide-([0-9]{1,12})$/);
    if (!match) return new Response(null, { status: 404 });
    url.pathname = original;
    const response = await packedPage(context, url, match, event);
    if (url.origin === ORIGIN) return response;
    const headers = new Headers(response.headers);
    headers.set('X-Robots-Tag', 'noindex, follow');
    return new Response(response.body, { status: response.status, headers });
  }
  if (isSiteAsset(url.pathname)) return siteAsset(context,url.pathname);
  if (!['GET','HEAD'].includes(context.request.method) || !htmlPath(url.pathname)) return context.next();
  const old = url.hostname === LEGACY_HOST;
  const alias = url.hostname === PAGES_ALIAS;
  const canonical = url.origin === ORIGIN;
  const preview = url.hostname.endsWith('.pages.dev') && !alias;
  const params = url.searchParams;
  const root = url.pathname === '/' || url.pathname === '/index.html';
  if ((canonical || old || alias) && root && params.get('view') !== 'interactive' && !interactionKeys.some(key => params.has(key))) {
    const player = params.get('fideID'); const event = params.get('event');
    if (player || event) {
      try {
        const response = await context.env.ASSETS.fetch(new URL('/data/seo-routes.json', url));
        if (response.ok && response.headers.get('content-type')?.includes('json')) {
          const data = await response.json();
          const target = player ? data.players?.[player] : data.events?.[event];
          if (typeof target === 'string' && /^\/(players|events)\/[a-zA-Z0-9_-]+$/.test(target)) {
            const next = new URL(target, ORIGIN);
            next.search = url.search;
            next.searchParams.delete(player ? 'fideID' : 'event');
            return redirect(next, old ? LEGACY_REDIRECT_STATUS : 308);
          }
        }
      } catch { /* Preserve the legacy interactive fallback on asset failure. */ }
    }
  }
  if (old || alias) {
    const path = root ? '/' : url.pathname.replace(/\/$/, '').replace(/\.html$/, '');
    const next = new URL(path, ORIGIN);
    next.search = url.search;
    return redirect(next, old ? LEGACY_REDIRECT_STATUS : 308);
  }
  const event = url.pathname.match(/^\/events\/(en\/)?(?!en(?:[./]|$)|page(?:[./]|$))([A-Za-z0-9_-]+)(?:\.html|\/)?$/);
  const match = event || url.pathname.match(/^\/players\/(en\/)?fide-([0-9]{1,12})(?:\.html|\/)?$/);
  const response = match ? await packedPage(context, url, match, event) : await context.next();
  const headers = new Headers(response.headers);
  const meaningfulParams = [...params.keys()].filter(k=>!['utm_source','utm_medium','utm_campaign','v'].includes(k));
  if (preview || meaningfulParams.length) headers.set('X-Robots-Tag','noindex, follow');
  return new Response(response.body,{status:response.status,statusText:response.statusText,headers});
}
