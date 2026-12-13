#!/usr/bin/env python3
"""Verify ordinary URLs, redirects and rendered source after deployment; no source capture."""
from __future__ import annotations
import argparse, hashlib, json, subprocess, tempfile
from pathlib import Path
from xml.etree import ElementTree as ET
from validate_seo_pages import Document, ORIGIN
ROOT=Path(__file__).resolve().parents[1]

def fetch(url,follow=True):
    with tempfile.TemporaryDirectory() as d:
        body=Path(d)/'body';head=Path(d)/'headers'
        cmd=['curl','-sS','--compressed','--max-time','45','--retry','2','-D',str(head),'-o',str(body),'-w','%{json}']
        if follow:cmd.append('-L')
        p=subprocess.run(cmd+[url],capture_output=True,text=True,check=True)
        meta=json.loads(p.stdout);headers=head.read_text();return meta,body.read_bytes(),headers

LEGACY = 'https://chessdb.aigclabs.cc'
ALIAS = 'https://china-chess-player-pgn.pages.dev'

def assert_redirect(source,target,statuses):
    m,_,_=fetch(source,False)
    if m['http_code'] not in statuses or m['redirect_url']!=target:
        raise ValueError(f'SEO_REDIRECT_MISMATCH {source}: {m["http_code"]} {m["redirect_url"]} != {target}')
    end,_,_=fetch(source)
    if end['http_code']!=200 or end['num_redirects']!=1 or end['url_effective']!=target:
        raise ValueError('SEO_REDIRECT_NOT_ONE_HOP '+source)
    return m['http_code']

def verify(root=ROOT,site=ORIGIN,legacy_status=None):
    manifest=json.loads((root/'docs/data/seo/manifest.json').read_text());checks=[]
    def check(path,status=200,mime=None,expected=None):
        m,b,h=fetch(site+path,False)
        if m['http_code']!=status or (mime and mime not in str(m['content_type'])):raise ValueError('SEO_HTTP_MISMATCH '+path+' '+str(m['http_code']))
        if m.get('redirect_url'):raise ValueError('SEO_UNEXPECTED_REDIRECT '+path)
        if expected and hashlib.sha256(b).hexdigest()!=expected:raise ValueError('SEO_BODY_MISMATCH '+path)
        checks.append({'path':path,'status':status,'ok':True});return b,h
    for path,mime in [('/robots.txt','text/plain'),('/sitemap.xml','xml'),('/llms.txt','text/plain')]:check(path,mime=mime)
    robots,_=check('/robots.txt')
    if f'Sitemap: {ORIGIN}/sitemap.xml' not in robots.decode().splitlines():raise ValueError('SEO_ROBOTS_SITEMAP_MISMATCH')
    check('/__seo_missing_page_probe__',404)
    sitemap_body,_=check('/sitemap.xml');sitemap=ET.fromstring(sitemap_body);urls={e.text for e in sitemap.findall('.//{*}loc')}
    if urls!={ORIGIN+p['route'] for p in manifest['pages']}:raise ValueError('SEO_ONLINE_SITEMAP_MISMATCH')
    chosen=[]
    for prefix in ['/','/events','/events/en','/leaderboards','/master-series','/about','/methodology','/developers','/players','/names']:
        chosen.extend(p for p in manifest['pages'] if p['route']==prefix)
    for prefix in ['/players/fide-','/players/en/fide-','/events/en/','/events/','/master-series/','/leaderboards/','/names/']:
        chosen.extend([p for p in manifest['pages'] if p['route'].startswith(prefix)][:2])
    for prefix in ['/players/page/','/players/en/page/','/events/page/','/events/en/page/','/names/page/']:
        extra=[p for p in manifest['pages'] if p['route'].startswith(prefix)]
        if extra:chosen.append(extra[-1])
    for p in chosen:
        body,headers=check(p['route'],mime='text/html',expected=p['sha256'])
        doc=Document();doc.feed(body.decode())
        if doc.canonical!=[ORIGIN+p['route']] or 'x-robots-tag: noindex' in headers.lower():
            raise ValueError('SEO_CANONICAL_OR_INDEXABILITY '+p['route'])
    statuses=(legacy_status,) if legacy_status else (302,301)
    for kind,param in [('players','fideID'),('events','event')]:
        ident,route=next(iter(manifest['routes'][kind].items()))
        query='/?'+param+'='+ident
        assert_redirect(site+query,ORIGIN+route,(308,))
        assert_redirect(LEGACY+query+'&utm_source=canary',ORIGIN+route+'?utm_source=canary',statuses)
        assert_redirect(ALIAS+query,ORIGIN+route,(308,))
        interactive=query+'&view=interactive&round=2&ply=6'
        check(interactive,mime='text/html')
        assert_redirect(LEGACY+interactive,ORIGIN+interactive,statuses)
    for path in ('/','/players/fide-8603405','/brilliancies'):
        old_status=assert_redirect(LEGACY+path,ORIGIN+path,statuses)
        assert_redirect(ALIAS+path,ORIGIN+path,(308,))
        checks.append({'legacyPath':path,'status':old_status,'hops':1})
    event_pgn='/api/event-pgn?tnr=1458883&sha='
    objects=json.loads(check('/data/index/event-pgn-objects.json',mime='json')[0])
    sha=objects['events']['1458883']['sha256']
    for path,code,mime in [
        ('/api/v1/manifest.json',200,'json'),
        ('/api/v1/players/fide-8603006.json',200,'json'),
        (event_pgn+sha[:16],200,'chess-pgn'),
        (event_pgn+'0'*16,409,'text/plain'),
    ]:
        new,_=check(path,status=code,mime=mime)
        m,old,_=fetch(LEGACY+path,False)
        if m['http_code']!=code or m['redirect_url'] or mime not in str(m['content_type']) or new!=old:
            raise ValueError('LEGACY_MACHINE_CONTRACT '+path)
        if path==event_pgn+sha[:16] and hashlib.sha256(old).hexdigest()!=sha:
            raise ValueError('LEGACY_PGN_HASH_MISMATCH')
    _,h=check('/?q=seo-check',mime='text/html')
    if 'x-robots-tag: noindex' not in h.lower():raise ValueError('SEO_QUERY_NOINDEX_MISSING')
    return {'snapshotId':manifest['snapshotId'],'pages':len(manifest['pages']),'checks':checks}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,default=ROOT);p.add_argument('--site',default=ORIGIN);p.add_argument('--output',type=Path,required=True);p.add_argument('--legacy-status',type=int,choices=(301,302));a=p.parse_args()
    result=verify(a.root,a.site,a.legacy_status);a.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');print(json.dumps(result,ensure_ascii=False))
