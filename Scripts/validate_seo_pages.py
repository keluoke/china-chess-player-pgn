#!/usr/bin/env python3
"""Fail closed on stale templates, mixed snapshots, unsafe paths or incorrect HTML."""
from __future__ import annotations
import argparse, hashlib, json, re
from pathlib import Path, PurePosixPath
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
ORIGIN='https://db.chessdiff.com'

def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
SHARD = re.compile(r'sitemap-(?:(?:events|players)-(?:zh|en)|general|names|brilliancies)-[0-9]{3,5}\.xml')


def validate_maps(manifest, read, allow_legacy=False):
    ns = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
    def parse(name):
        data = read(name)
        if len(data)>48_000_000:
            raise ValueError('SEO_SITEMAP_MISMATCH: size')
        return ET.fromstring(data)
    root = parse('sitemap.xml')
    expected = {ORIGIN+p['route']:p['lastmod'] for p in manifest['pages']}
    if allow_legacy and root.tag == ns+'urlset':
        if sorted(x.text for x in root.iter(ns+'loc')) != sorted(expected):
            raise ValueError('SEO_SITEMAP_MISMATCH: legacy')
        return
    files = {f['file'] for f in manifest['files'] if SHARD.fullmatch(f['file'])}
    dates = manifest.get('sitemapDates',{})
    if root.tag != ns+'sitemapindex' or not 0<len(root)<=50000 or set(dates)!=files:
        raise ValueError('SEO_SITEMAP_MISMATCH: index')
    for item in root:
        loc = item.findtext(ns+'loc','')
        name = loc.removeprefix(ORIGIN+'/')
        if (item.tag!=ns+'sitemap' or name not in files or loc!=ORIGIN+'/'+name
                or item.findtext(ns+'lastmod')!=dates[name]):
            raise ValueError('SEO_SITEMAP_MISMATCH: shard')
        files.remove(name)
        shard = parse(name)
        if shard.tag!=ns+'urlset' or not 0<len(shard)<=20000:
            raise ValueError('SEO_SITEMAP_MISMATCH: bounds')
        for row in shard:
            url = row.findtext(ns+'loc','')
            if row.tag!=ns+'url' or url not in expected or expected.pop(url)!=row.findtext(ns+'lastmod'):
                raise ValueError('SEO_SITEMAP_MISMATCH: URL')
    if files or expected:
        raise ValueError('SEO_SITEMAP_MISMATCH: missing')


def safe_file(value):
    p=PurePosixPath(value)
    if p.is_absolute() or '..' in p.parts or not re.fullmatch(r'[a-zA-Z0-9_./-]+',value):raise ValueError('SEO_UNSAFE_PATH')
    if not (SHARD.fullmatch(value) or value in {'sitemap.xml','llms.txt','brilliancies.html','index.html','events.html','master-series.html','leaderboards.html','about.html','methodology.html','developers.html','players.html','names.html'} or re.fullmatch(r'(?:players|names|events|leaderboards|master-series)/[a-zA-Z0-9_/-]+\.html',value)):raise ValueError('SEO_UNEXPECTED_OUTPUT')
    return p

def reject_event_types(types):
    # Results archives cannot substantiate event listings, even with a venue.
    for value in types if isinstance(types, list) else [types]:
        if isinstance(value, str) and re.split(r'[/#:]', value.strip().rstrip('/'))[-1] in ('Event', 'SportsEvent'):
            raise ValueError('SEO_UNSUPPORTED_EVENT: ' + value)


def check_archive_markup(node):
    if isinstance(node, dict):
        reject_event_types(node.get('@type'))
        for child in node.values():
            check_archive_markup(child)
    elif isinstance(node, list):
        for child in node:
            check_archive_markup(child)


class Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.canonical=[];self.h1=0;self.robots=[];self.sid=[];self.links=[];self.ld=[];self.in_ld=False;self.script=''
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        for attr in ('itemtype', 'typeof'):
            if a.get(attr):
                reject_event_types(a[attr].split())
        if tag=='link' and a.get('rel')=='canonical': self.canonical.append(a.get('href'))
        if tag=='h1':self.h1+=1
        if tag=='meta' and a.get('name')=='robots':self.robots.append(a.get('content',''))
        if tag=='meta' and a.get('name')=='chessdb-snapshot':self.sid.append(a.get('content'))
        if tag=='a':self.links.append(a.get('href',''))
        if tag=='script' and (a.get('type') or '').split(';')[0].strip().lower()=='application/ld+json':self.in_ld=True;self.script=''
    def handle_data(self,data):
        if self.in_ld:self.script+=data
    def handle_endtag(self,tag):
        if tag=='script' and self.in_ld:
            data=json.loads(self.script)
            check_archive_markup(data)
            self.ld.append(data)
            self.in_ld=False

def validate(root=ROOT,seo_root=None,expected_snapshot=None,check_snapshot=True,check_inputs=True):
    docs=root/'docs';seo=seo_root or docs/'data/seo'; manifest=json.loads((seo/'manifest.json').read_text())
    sid=expected_snapshot or json.loads((docs/'data/snapshot.json').read_text())['snapshotId']
    if manifest.get('snapshotId')!=sid or manifest.get('origin')!=ORIGIN:raise ValueError('SEO_SNAPSHOT_MISMATCH')
    if check_inputs and manifest.get('builderSha256')!=sha(Path(__file__).with_name('build_seo_pages.py')):raise ValueError('SEO_BUILDER_REBUILD_REQUIRED')
    for group in (('templates','assets') if check_inputs else ()):
        for name,expected in manifest[group].items():
            if '/' in name or sha(docs/name)!=expected:raise ValueError('SEO_TEMPLATE_REBUILD_REQUIRED: '+name)
    files=manifest['files'];pages=manifest['pages'];paths=[f['file'] for f in files]
    if len(paths)!=len(set(paths)):raise ValueError('SEO_OUTPUT_BUDGET_OR_DUPLICATE')
    paths=set(paths)
    actual={p.relative_to(seo/'output').as_posix() for p in (seo/'output').rglob('*') if p.is_file()}
    if actual!=paths:raise ValueError('SEO_OUTPUT_INVENTORY_MISMATCH')
    for f in files:
        path=seo/'output'/safe_file(f['file'])
        if path.is_symlink() or not path.resolve().is_relative_to((seo/'output').resolve()) or sha(path)!=f['sha256'] or path.stat().st_size!=f['bytes']:raise ValueError('SEO_OUTPUT_HASH_MISMATCH')
    routes={p['route'] for p in pages}
    if len(routes)!=len(pages):raise ValueError('SEO_DUPLICATE_ROUTE')
    directory_links=[]
    event_links=[]
    counterparts={}
    if check_inputs:
        from build_seo_pages import event_key, event_slug
        catalog=json.loads((root/'docs/data/index/public-events.json').read_text())['events']
        expected={event_key(e):'/events/'+event_slug(event_key(e)) for e in catalog}
        english={key:'/events/en/'+event_slug(key) for key in expected}
        if (len(expected)!=len(catalog) or manifest['routes']['events']!=expected
                or manifest['routes'].get('eventsEnglish')!=english):
            raise ValueError('SEO_EVENT_COVERAGE_MISMATCH')
        for key,zh in expected.items():
            counterparts[zh]=counterparts[english[key]]=(zh,english[key])

    for p in pages:
        if p['file'] != ('index.html' if p['route']=='/' else p['route'].strip('/')+'.html') or p['file'] not in paths or not p['file'].endswith('.html'):raise ValueError('SEO_PAGE_MISSING')
        path=seo/'output'/p['file']; raw=path.read_text();doc=Document();doc.feed(raw)
        if sha(path)!=p['sha256'] or path.stat().st_size!=p['bytes']:raise ValueError('SEO_PAGE_HASH_MISMATCH')
        if doc.canonical!=[ORIGIN+p['route']] or doc.h1!=1 or doc.sid!=[sid] or not doc.ld:raise ValueError('SEO_HTML_CONTRACT: '+p['route'])
        if any('noindex' in r or 'nofollow' in r for r in doc.robots):raise ValueError('SEO_PAGE_NOINDEX')
        if any(x in raw.lower() for x in ('chess-results.com','/volumes/','sourcerefs','sourcechinesename','scripts/local/')):raise ValueError('SEO_PRIVATE_CONTENT')
        route=p['route']
        if route in counterparts:
            zh,en=counterparts[route]
            if ((zh if route==en else en) not in doc.links or (route==en and '<html lang="en">' not in raw)
                    or any(f'hreflang="{lang}" href="{ORIGIN}{path}"' not in raw
                           for lang,path in [('zh-CN',zh),('en',en)])):
                raise ValueError('SEO_ALTERNATE_MISMATCH: event')
        if route in ('/events','/events/en') or route.startswith(('/events/page/','/events/en/page/')):
            event_links.extend(link for link in doc.links if link in counterparts)
        if p['route']=='/players/en' or p['route'].startswith('/players/en/page/'):
            directory_links.extend(x for x in doc.links if x.startswith('/players/en/fide-'))
        if p['route'].startswith('/players/en/fide-'):
            fid = p['route'].split('-')[-1]
            zh = '/players/fide-'+fid
            if zh not in doc.links or '<html lang="en">' not in raw or not any(x.startswith('https://chessdiff.com/') for x in doc.links):
                raise ValueError('SEO_ENGLISH_LINKS')
            other = (seo/'output'/('players/fide-'+fid+'.html')).read_text()
            for lang, route in [('en', p['route']), ('zh-CN', zh)]:
                tag = f'hreflang="{lang}" href="{ORIGIN}{route}"'
                if tag not in raw or tag not in other:
                    raise ValueError('SEO_ALTERNATE_MISMATCH')
        for link in doc.links:
            if link.startswith(('javascript:','data:','//')):raise ValueError('SEO_UNSAFE_LINK')
            clean=link.split('?')[0].split('#')[0]
            if clean.startswith(('/players/','/names/','/events/','/master-series/','/leaderboards/')) and clean not in routes:raise ValueError('SEO_DANGLING_ENTITY_LINK: '+clean)
    validate_maps(manifest,lambda name:(seo/'output'/name).read_bytes(),allow_legacy=not check_inputs)
    for mapping in manifest['routes'].values():
        if any(v not in routes for v in mapping.values()):raise ValueError('SEO_ROUTE_MAP_MISMATCH')
    coverage=manifest.get('coverage')
    if coverage and (coverage['registryPlayers']!=len(manifest['routes']['players']) or coverage['playerPages']!=len(manifest['routes']['players'])):raise ValueError('SEO_REGISTRY_COVERAGE_MISMATCH')
    if sorted(event_links)!=sorted(counterparts):
        raise ValueError('SEO_EVENT_DIRECTORY_MISMATCH')
    if check_inputs and coverage:
        registry=json.loads((docs/'data/registry/players.json').read_text())
        expected={str(p['fideID']):'/players/fide-'+str(p['fideID']) for p in registry}
        english={fid:'/players/en/fide-'+fid for fid in expected}
        if (manifest['routes'].get('english')!=english or sorted(directory_links)!=sorted(english.values())
                or {r for r in routes if r.startswith('/players/en/fide-')}!=set(english.values())):
            raise ValueError('SEO_REGISTRY_COVERAGE_MISMATCH: english')
        if manifest['routes']['players']!=expected:raise ValueError('SEO_REGISTRY_COVERAGE_MISMATCH')
    if check_snapshot:
        snapshot=json.loads((docs/'data/snapshot.json').read_text());refs=[r for r in snapshot.get('outputs',[]) if r['path']=='docs/data/seo/manifest.json']
        if len(refs)!=1 or refs[0].get('sha256')!=sha(seo/'manifest.json'):raise ValueError('SEO_MANIFEST_NOT_CERTIFIED')
    return manifest

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,default=ROOT);a=p.parse_args();m=validate(a.root);print(f"SEO verified: {len(m['pages'])} pages, snapshot {m['snapshotId']}")
