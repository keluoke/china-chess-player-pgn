#!/usr/bin/env python3
"""Offline public HTML projections; authority stays in registry and snapshot inputs."""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import quote
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://db.chessdiff.com'
SITEMAP_LIMIT = 20000
SITEMAP_BYTES = 48_000_000
NAME_PAGE_LIMIT = 730  # Preserve the published name directory independently of event growth.
CONTROLS = {'standard': '标准棋', 'rapid': '快棋', 'blitz': '超快棋'}
TEMPLATES = ('index.html', 'events.html', 'leaderboards.html', 'master-series.html', 'brilliancies.html')

def esc(value): return html.escape(str(value if value is not None else ''), quote=True)
def digest(raw): return hashlib.sha256(raw).hexdigest()
def read(path): return json.loads(path.read_text())
def dump(value): return json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
def anchor(url, label): return f'<a href="{esc(url)}">{esc(label)}</a>'
def route_file(route): return 'index.html' if route == '/' else route.strip('/') + '.html'
def table(headers, rows):
    return '<div class="seo-table-wrap"><table><thead><tr>' + ''.join(f'<th scope="col">{esc(h)}</th>' for h in headers) + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{v}</td>' for v in row) + '</tr>' for row in rows) + '</tbody></table></div>'
def external_url(value):
    value = str(value or '')
    if value.startswith('/') and not value.startswith('//'): return value
    if value.startswith('https://data.chessdb.aigclabs.cc/'): return value
    return ''
def sitemap_group(route):
    for name in ('players', 'events'):
        if route == '/'+name or route.startswith('/'+name+'/'):
            return name + ('-en' if route.split('/')[2:3] == ['en'] else '-zh')
    section = route.split('/')[1]
    return section if section in ('names','brilliancies') else 'general'


def build_sitemaps(pages, previous, now):
    namespace = 'http://www.sitemaps.org/schemas/sitemap/0.9'
    def start(tag):
        return f'<?xml version="1.0" encoding="utf-8"?><{tag} xmlns="{namespace}">'
    groups = {}
    for page in sorted(pages, key=lambda p:p['route']):
        groups.setdefault(sitemap_group(page['route']), []).append(page)
    files, dates, index = {}, {}, []
    old = {row['file']:row['sha256'] for row in previous.get('files', [])}
    overhead = len(start('urlset')+'</urlset>')
    def emit(name, entries):
        body = start('urlset')+''.join(entries)+'</urlset>'
        files[name] = body
        unchanged = old.get(name) == digest(body.encode())
        dates[name] = previous.get('sitemapDates',{}).get(name,now) if unchanged else now
        index.append(f'<sitemap><loc>{ORIGIN}/{name}</loc><lastmod>{dates[name]}</lastmod></sitemap>')
    for group, rows in sorted(groups.items()):
        entries, size, part = [], overhead, 1
        for row in rows:
            entry = f"<url><loc>{escape(ORIGIN+row['route'])}</loc><lastmod>{row['lastmod']}</lastmod></url>"
            length = len(entry.encode())
            if overhead+length > SITEMAP_BYTES:
                raise ValueError('SEO_SITEMAP_ENTRY_TOO_LARGE')
            if len(entries) >= SITEMAP_LIMIT or size+length > SITEMAP_BYTES:
                emit(f'sitemap-{group}-{part:03}.xml',entries)
                entries, size, part = [], overhead, part+1
            entries.append(entry)
            size += length
        emit(f'sitemap-{group}-{part:03}.xml',entries)
    files['sitemap.xml'] = start('sitemapindex')+''.join(index)+'</sitemapindex>'
    if len(index)>50000 or len(files['sitemap.xml'].encode())>SITEMAP_BYTES:
        raise ValueError('SEO_SITEMAP_INDEX_TOO_LARGE')
    return files, dates


def event_key(event):
    value = str(event.get('tournamentID') or event.get('id') or event.get('eventID') or '')
    match = re.fullmatch(r'chess-results(?::|-tnr)(\d+)', value)
    return match[1] if match else value
def event_slug(key):
    return key if key not in ('en','page') and re.fullmatch(r'[a-zA-Z0-9_-]+', key) else 'event-' + digest(key.encode())[:20]

def metadata(route, title, description, graph, english=False):
    url = ORIGIN + route
    return f'''<title>{esc(title)} · ChessDB</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(url)}">
<meta property="og:type" content="website"><meta property="og:locale" content="{'en_US' if english else 'zh_CN'}">
<meta property="og:site_name" content="{'ChessDB' if english else 'ChessDB 中国国际象棋棋手数据库'}">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(url)}"><meta property="og:image" content="{ORIGIN}/assets/chessdb-logo-light.png">
<meta name="twitter:card" content="summary"><meta name="twitter:title" content="{esc(title)}">
<script type="application/ld+json">{dump({'@context':'https://schema.org','@graph':graph})}</script>'''

def footer():
    return '<footer class="seo-footer"><p><a href="https://chessdiff.com/zh/">ChessDiff 国际象棋复盘</a> · <a href="/players/en">Chess players in English</a></p><p>包含 Lichess 广播棋谱的部分保留 <a href="https://lichess.org/broadcast">Lichess</a> 署名与 <a href="https://creativecommons.org/licenses/by-sa/4.0/">CC BY-SA 4.0</a> 许可。</p>' + ' · '.join(anchor(p,t) for p,t in [('/players','FIDE 棋手目录'),('/names','中文姓名目录'),('/about','关于本站'),('/methodology','数据与更新方法'),('/developers','数据接口'),('/contribute?type=privacy-request','勘误与隐私请求')]) + '</footer>'

def render_page(route, title, description, body, sid, graph=None):
    graph = list(graph or [])
    graph.append({'@type':'WebPage','@id':ORIGIN+route+'#page','url':ORIGIN+route,'name':title,'inLanguage':'zh-CN'})
    graph.append({'@type':'BreadcrumbList','itemListElement':[{'@type':'ListItem','position':1,'name':'首页','item':ORIGIN+'/'},{'@type':'ListItem','position':2,'name':title,'item':ORIGIN+route}]})
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
{metadata(route,title,description,graph)}<meta name="chessdb-snapshot" content="{esc(sid)}">
<link rel="icon" href="/assets/chessdb-favicon-light.png"><script src="/theme.js?v=20260727-1"></script>
<link rel="stylesheet" href="/styles.css?v=20260916-quality"><link rel="stylesheet" href="/seo.css?v=20260918-1"><link rel="stylesheet" href="/ui.css?v=20261003-1"></head>
<body class="coverage-page"><a class="skip-link" href="#pageContent">跳到主要内容</a><main class="seo-shell" id="pageContent"><nav class="page-nav" aria-label="页面导航"><a class="compact-brand" href="/" aria-label="ChessDB 首页"><span class="theme-logo compact-brand-logo" aria-hidden="true"><img class="logo-on-light" src="/assets/chessdb-logo-light.png" width="726" height="157" alt=""><img class="logo-on-dark" src="/assets/chessdb-logo-dark.png" width="726" height="157" alt=""></span></a><nav class="topnav" aria-label="主要页面">{anchor('/','查棋手')}{anchor('/events','赛事与棋谱')}{anchor('/leaderboards','排行榜')}{anchor('/master-series','棋协大师赛')}{anchor('/brilliancies','实战妙手')}</nav><div class="theme-switcher" role="group" aria-label="外观主题"><button type="button" data-theme-choice="auto" aria-label="跟随系统主题">自动</button><button type="button" data-theme-choice="light" aria-label="使用浅色主题">☀</button><button type="button" data-theme-choice="dark" aria-label="使用深色主题">☾</button></div></nav>
<header><h1>{esc(title)}</h1><p>{esc(description)}</p></header>{body}{footer()}</main></body></html>'''

def english_name(player):
    return ' '.join((player.get('name') or player['displayName']).replace(',', ' ').split())

def alternates(zh, en):
    return ''.join(f'<link rel="alternate" hreflang="{lang}" href="{ORIGIN}{route}">'
                   for lang, route in [('zh-CN', zh), ('en', en), ('x-default', zh)])

def english_page(route, title, description, body, sid, graph, alternate=''):
    url = ORIGIN + route
    graph.append({'@type':'BreadcrumbList','itemListElement':[
        {'@type':'ListItem','position':1,'name':'Chess players','item':ORIGIN+'/players/en'},
        {'@type':'ListItem','position':2,'name':title,'item':url}
    ]} if route.startswith('/players/en/fide-') else {'@type':'CollectionPage','url':url,'name':title,'inLanguage':'en'})
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{metadata(route, title, description, graph, english=True)}{alternate}
<meta name="chessdb-snapshot" content="{esc(sid)}">
<link rel="stylesheet" href="/styles.css?v=20260916-quality"><link rel="stylesheet" href="/seo.css?v=20260918-1">
<link rel="stylesheet" href="/ui.css?v=20261003-1"></head>
<body class="coverage-page"><main class="seo-shell" style="overflow-wrap:anywhere">
<nav class="seo-links" aria-label="Main"><a href="/players/en">ChessDB · Players</a><a href="/events/en">Events</a>
<a href="https://chessdiff.com/en/">ChessDiff</a><a href="https://chessdiff.com/en/pgn-analysis/">PGN analysis</a></nav>
<header><h1>{esc(title)}</h1><p>{esc(description)}</p></header>{body}
<footer class="seo-footer">Ratings reflect the published FIDE list. Missing ratings are not zero. Archive coverage varies by event.
Games from <a href="https://lichess.org/broadcast">Lichess Broadcasts</a> retain their
<a href="https://creativecommons.org/licenses/by-sa/4.0/">CC BY-SA 4.0</a> license.
<a href="/methodology">Sources and coverage (中文)</a> · <a href="/contribute?type=privacy-request">Corrections and privacy</a></footer>
</main></body></html>'''

def english_profile(player, api, month, zh, en, sid, event_routes):
    ident = str(player['fideID'])
    name = english_name(player)
    count = api.get('playableGameCount', 0)
    title = f'{name} (FIDE {ident}) – ratings' + (' and chess games' if count else '')
    cn = player.get('chineseName') or ''
    heading = ' · '.join(filter(None, [player.get('title') or player.get('womenTitle'), name, cn]))
    desc = f'{heading} (FIDE ID {ident}). Standard, rapid and blitz ratings for {month[:7]}.'
    if count:
        desc += f' Explore {count} archived games and download PGN files.'
    body = '<nav class="seo-links">' + anchor(zh, '中文档案') + anchor('https://ratings.fide.com/profile/'+ident, 'FIDE profile') + '</nav>'
    body += table(['Rating list', 'Elo'], [[control.title(), esc(player.get(control) or 'Unrated / unavailable')] for control in CONTROLS])
    if player.get('federation'):
        body += '<p>Federation · ' + esc(player['federation']) + '</p>'
    body += '<h2>Chess games</h2>'
    if count:
        body += '<p>' + anchor('/?fideID='+ident+'&view=interactive', 'Browse games on the board (中文)') + '</p>'
        for pkg in api.get('packages', []):
            url = external_url(pkg.get('publicURL')) or external_url(pkg.get('pgnPath'))
            if url and pkg.get('gameCount', 0):
                label = {'all':'All games','adult':'Adult games'}.get(pkg.get('id'), pkg.get('id'))
                body += '<p>'+anchor(url, f'{label} · Download PGN ({pkg["gameCount"]} games)')+'</p>'
        body += '<p>Choose a completed game on the board and select ChessDiff to review it, or <a href="https://chessdiff.com/analysis/?lang=en">import a PGN in ChessDiff</a>.</p>'
    else:
        body += '<p>No playable games are currently archived for this player.</p>'
    rows = []
    for e in api.get('events', [])[:15]:
        key = event_key(e)
        rows.append([esc(e.get('date') or '—'), anchor(event_routes.get(key, '/?event='+quote(key)), e.get('displayName') or e.get('name') or key), esc(e.get('rank') or '—')])
    if rows:
        body += '<h2>Recorded events</h2>'+table(['Date','Event (original title)','Rank'], rows)
    person = {'@type':'Person','@id':ORIGIN+zh+'#person','name':name,'identifier':ident,
              'sameAs':'https://ratings.fide.com/profile/'+ident}
    if cn:
        person['alternateName'] = cn
    graph = [{'@type':'ProfilePage','url':ORIGIN+en,'inLanguage':'en','mainEntity':person}]
    return title, english_page(en, title, desc, body, sid, graph, alternates(zh, en))

def build(root: Path, sid: str, now=None):
    now = now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    docs = root/'docs'; target = docs/'data/seo'
    previous=read(target/'manifest.json') if (target/'manifest.json').is_file() else {}
    players = {str(p['fideID']): p for p in read(docs/'data/registry/players.json')}
    registry = read(docs/'data/registry/manifest.json'); month = registry.get('listDate','')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',month): raise ValueError('SEO_REGISTRY_MONTH_MISSING')
    catalog = read(docs/'data/index/public-events.json'); master = read(docs/'data/master-series-summary.json')
    metrics = read(docs/'data/public-metrics.json'); ranks = read(docs/'data/leaderboards.json')
    for data in (catalog,master,metrics):
        if data.get('snapshotId') != sid: raise ValueError('SEO_INPUT_SNAPSHOT_MISMATCH')
    apis = {}
    for path in sorted((docs/'api/v1/player-buckets').glob('*.json')):
        data = read(path)
        if data.get('snapshotId') != sid: raise ValueError('SEO_API_SNAPSHOT_MISMATCH')
        apis.update(data.get('players',{}))
    if not apis: raise ValueError('SEO_PLAYER_BUCKETS_MISSING')
    selected = list(players.values())
    if any(not re.fullmatch(r'[0-9]+', ident) for ident in players): raise ValueError('SEO_INVALID_FIDE_ID')
    selected.sort(key=lambda p:(-int(p.get('standard') or 0),str(p['fideID'])))
    player_routes = {str(p['fideID']):'/players/fide-'+str(p['fideID']) for p in selected}
    def player_link(p):
        ident = str(p.get('fideID','')); authoritative = players.get(ident,p)
        return anchor(player_routes.get(ident,'/?fideID='+quote(ident)),authoritative.get('displayName') or authoritative.get('name') or ident)
    selected_events = sorted(catalog['events'], key=lambda e:(str(e.get('date') or ''),event_key(e)), reverse=True)
    event_routes = {event_key(e):'/events/'+event_slug(event_key(e)) for e in selected_events}
    if '' in event_routes or len(set(event_routes.values())) != len(selected_events):
        raise ValueError('SEO_EVENT_ID_COLLISION')
    event_en = {key:'/events/en/'+event_slug(key) for key in event_routes}
    def event_title_en(e):
        return e.get('name') or e.get('displayName') or event_key(e)
    def event_link(e):
        key=event_key(e);return anchor(event_routes.get(key,'/?event='+quote(key)),e.get('displayName') or e.get('name') or key)
    def coverage(e): return (e.get('replayCoverage') or {}).get('label') or e.get('pgnStatusLabel') or '棋谱覆盖待核验'
    def event_table(rows):
        return table(['日期','赛事 / 组别','可复盘棋谱','覆盖说明'],[[esc(e.get('date') or '日期未记录'),event_link(e),esc(e.get('gameCount',e.get('playableGames','未统计'))),esc(coverage(e))] for e in rows])
    outputs={}; page_specs={}
    archive_events = {"/events/"+str(g["tournamentID"]) for y in master["years"]
                      for station in y["stations"] for g in station["groups"]}
    def add(route,title,description,body,graph=None):
        if route in archive_events or route.startswith("/players/fide-"):
            body += '<script type="module" src="/archive-entry.js?v=f42a5bb249"></script>'

        outputs[route_file(route)] = render_page(route,title,description,body,sid,graph)
        page_specs[route]={'title':title}
    info = {
      '/about':('关于 ChessDB','社区维护的中国国际象棋棋手与棋谱数据库。','<h2>我们提供什么</h2><p>查找棋手、了解 FIDE 等级分、按赛事查看成绩并下载可复盘棋谱。本站是社区数据库，不是 FIDE 或中国国际象棋协会的官方网站。</p><h2>更正与反馈</h2><p>如发现姓名、身份或对局记录有误，请通过'+anchor('/contribute','贡献与勘误入口')+'提交线索。未核实的信息不会写成确定事实。</p>'),
      '/methodology':('数据与更新方法','了解等级分月份、棋谱覆盖、统计范围和数据许可。','<h2>姓名与等级分</h2><p>棋手姓名和等级分以已验证的 FIDE 注册表及审核勘误为准。标准棋、快棋、超快棋分别显示；缺失等级分不代表零分。官方榜单生效月与网站更新时间分别记录。排行榜由本站按注册表和自然年龄分组，不代表赛事名次。</p><h2>棋谱覆盖</h2><p>成绩完整不等于棋谱完整。“公开直播范围完整”仅指实际公开的直播台次均已匹配，不代表全台棋谱完整。未公开棋谱、尚待归档、部分棋谱无法复盘分别标注。</p><h2>统计口径</h2><p>独立可复盘棋局按去重后的公共可用棋谱计数；棋手与棋局的关联次数可能把同一局计入双方名下，不能当作独立局数。归档记录包含未进入默认复盘的记录。</p><h2>时间与范围</h2><p>赛事日期是比赛发生时间，榜单月份是等级分生效月份，数据快照时间是本站生成时间。本站收录范围不代表全国全部赛事。</p><h2>许可与署名</h2><p>社区原创审核数据按 CC BY 4.0 提供；Lichess Broadcast 派生数据按 CC BY-SA 4.0 保留署名。其他数据依各自许可与记录处理，不能将整个数据库视为统一授权。</p><p>'+anchor('/PUBLIC_METRICS.md','完整指标定义')+' · '+anchor('/contribute','提交勘误或隐私请求')+'</p>'),
      '/developers':('数据接口与 PGN 使用','公开只读 API、棋谱下载与版本说明。','<h2>开始使用</h2><p>先读取 '+anchor('/api/v1/manifest.json','API manifest')+'，再按棋手详情中的 packages 选择下载。优先使用内容寻址的 publicURL，保留许可和署名。</p><p>'+anchor('/API.md','API 字段与兼容性文档')+' · '+anchor('/data/public-metrics.json','机器可读指标')+'</p><h2>避免误读</h2><p>playableUniqueGames 是独立可复盘棋局；games 保留棋手关联次数口径。榜单生效月不能用文件生成时间替代。请利用缓存，勿因下载失败重新采集赛事来源。</p><h2>PGN 如何使用</h2><p>打开棋手或赛事页面，选择下载棋谱，将 PGN 导入支持国际象棋复盘的软件。可在本站交互式棋盘中先确认所需赛事与对局。</p>')}
    for route,(title,description,body) in info.items(): add(route,title,description,body)
    curated_file = docs / 'data/brilliancies/items.json'
    brilliancies_by_player = {}
    brilliancies_by_event = {}
    brilliancy_rows = []
    if curated_file.is_file():
        curated_data = read(curated_file)
        for item in curated_data:
            b_id = item['id']
            w_name = item.get('white', {}).get('displayName', 'White')
            b_name = item.get('black', {}).get('displayName', 'Black')
            mv = item.get('move', {}).get('san', '')
            title = item.get('title', '')
            summary = item.get('summary', '')
            link = anchor(f'/brilliancies?id={b_id}', title)
            brilliancy_rows.append([link, esc(f"{w_name} vs {b_name}"), esc(f"{mv} !!"), esc(summary)])
            for side in ('white', 'black'):
                pid = item.get(side, {}).get('playerId')
                if pid:
                    clean_id = str(pid).replace('fide-', '')
                    brilliancies_by_player.setdefault(clean_id, []).append((b_id, title, mv))
            ev_id = item.get('event', {}).get('id')
            if ev_id and ev_id != 'event-unknown':
                brilliancies_by_event.setdefault(ev_id, []).append((b_id, title, mv))
            ev_name = item.get('event', {}).get('name')
            if ev_name:
                brilliancies_by_event.setdefault(ev_name, []).append((b_id, title, mv))
    # URLs are independent of titles, ratings and game coverage. Only the
    # final Pages artifact packs the certified HTML into shared assets.
    english_routes = {fid: '/players/en/fide-'+fid for fid in players}
    ordered_players = sorted(selected, key=lambda p: (english_name(p).casefold(), str(p['fideID'])))
    chunks_en = [ordered_players[i:i+100] for i in range(0, len(ordered_players), 100)]
    def english_directory(index):
        return '/players/en' if index == 0 else f'/players/en/page/{index+1}'
    for index, group in enumerate(chunks_en):
        route = english_directory(index)
        title = 'Chinese chess players – FIDE ratings and games' + (f' · Page {index+1}' if index else '')
        description = f'{english_name(group[0])} – {english_name(group[-1])}. Browse {len(players):,} FIDE profiles by name, with ratings and available PGNs.'
        links = []
        for j, label in [(0, 'First'), (index-1, 'Previous'), (index+1, 'Next'), (len(chunks_en)-1, 'Last')]:
            if 0 <= j < len(chunks_en) and j != index:
                links.append(anchor(english_directory(j), label))
        nav = f'<nav class="seo-links" aria-label="Directory pages">Page {index+1} of {len(chunks_en)} '+ ' '.join(links)+'</nav>'
        directory = []
        for player in group:
            fid = str(player['fideID'])
            directory.append('<li>'+anchor(english_routes[fid], english_name(player))+' · FIDE '+esc(fid)+'</li>')
        body = '<p>'+anchor('/players','Full registry (中文)')+'</p>'+nav+'<ul>'+''.join(directory)+'</ul>'+nav
        if index == 0 and len(chunks_en) > 1:
            body += '<details><summary>Browse by name range</summary><ul>'+''.join(
                '<li>'+anchor(english_directory(j), f'{english_name(chunk[0])} – {english_name(chunk[-1])}')+'</li>'
                for j, chunk in enumerate(chunks_en[1:], 1))+'</ul></details>'
        outputs[route_file(route)] = english_page(route, title, description, body, sid, [])
        page_specs[route] = {'title': title}
    for p in selected:
        ident=str(p['fideID']); api=apis.get(ident,{}); name=p.get('displayName') or p.get('name') or ident
        count=api.get('playableGameCount',0); desc=f'{name}（FIDE ID {ident}）的官方等级分与本站可复盘棋谱。榜单生效月 {month[:7]}。'
        body=f'<p>已收录可复盘棋谱 <strong>{count}</strong> 局。联邦：{esc(p.get("federation") or "未提供")}。</p>'
        body+=table(['棋种','官方等级分'],[[esc(label),esc(p.get(control) if p.get(control) is not None else '未提供')] for control,label in CONTROLS.items()])
        if p.get('name') and p['name']!=name: body+=f'<p>注册表姓名：{esc(p["name"])}。</p>'
        body+='<p>'+anchor('/?fideID='+ident+'&view=interactive','打开交互式棋手看板与棋盘')+'</p><h2>棋谱下载</h2>'
        body+=('<p>本站暂未收录可复盘棋谱；这不代表该棋手没有参加比赛。</p>' if not count else '')+'<ul>'
        for pkg in api.get('packages',[]):
            url=external_url(pkg.get('publicURL')) or external_url(pkg.get('pgnPath'))
            if url and pkg.get('gameCount',0)>0: body+='<li>'+anchor(url,('全部棋谱' if pkg.get('id')=='all' else ('成年期' if pkg.get('id')=='adult' else str(pkg.get('id'))))+f' · {pkg["gameCount"]} 局 PGN')+'</li>'
        body+='</ul><h2>已收录参赛记录</h2>'
        historical=api.get('events',[])[:15]
        body+=event_table(historical) if historical else '<p>本站暂未提供该棋手的结构化参赛记录。</p>'
        if ident in brilliancies_by_player:
            b_links = [anchor(f'/brilliancies?id={bid}', f'{btitle}（{bmv} !!）') for bid, btitle, bmv in brilliancies_by_player[ident]]
            body += '<h2>实战妙手</h2><p>收录该棋手的经引擎复核实战妙手：' + ' · '.join(b_links) + '</p>'
        body+='<p>'+anchor('/players','浏览全部 FIDE 棋手')+' · '+anchor('/methodology','了解统计范围与棋谱许可')+'</p>'
        zh = player_routes[ident]
        person = {'@type':'Person','@id':ORIGIN+zh+'#person','name':name,'identifier':ident}
        if english_name(p) != name:
            person['alternateName'] = english_name(p)
        if count:
            body += '<p>'+anchor('https://chessdiff.com/zh/pgn-analysis/', '如何用 ChessDiff 复盘 PGN 棋谱')+'</p>'
        en = english_routes[ident]
        body = '<p>'+anchor(en, 'English · '+english_name(p))+'</p>'+body
        en_title, outputs[route_file(en)] = english_profile(p, api, month, zh, en, sid, event_en)
        page_specs[en] = {'title': en_title}
        add(zh, name+('棋谱与 FIDE 等级分' if count else ' · FIDE 等级分与棋手资料'), desc, body,
            [{'@type':'ProfilePage','mainEntity':person}])
        outputs[route_file(zh)] = outputs[route_file(zh)].replace('</head>', alternates(zh, en)+'</head>')
    def directory_pages(base, title, entries, description):
        chunks=[entries[i:i+100] for i in range(0,len(entries),100)] or [[]]
        routes=[base if i==0 else f'{base}/page/{i+1}' for i in range(len(chunks))]
        for i,chunk in enumerate(chunks):
            # Adjacent pagination makes every entry reachable without giant nav blocks.
            nav=' · '.join(anchor(routes[j],label) for j,label in [(0,'首页'),(i-1,'上一页'),(i+1,'下一页'),(len(chunks)-1,'末页')] if 0<=j<len(routes) and j!=i)
            body=f'<p>第 {i+1} / {len(chunks)} 页，共 {len(entries)} 项。</p><ul>'+''.join('<li>'+item+'</li>' for item in chunk)+'</ul><nav aria-label="目录分页">'+nav+'</nav>'
            add(routes[i],title+(f' · 第 {i+1} 页' if i else ''),description,body)
    directory_pages('/players','FIDE 棋手目录',[player_link(p)+' · FIDE ID '+esc(p['fideID']) for p in sorted(selected,key=lambda p:int(p['fideID']))],'本站注册表内的全部 FIDE 棋手；有无棋谱均提供身份与官方榜单资料。')

    # A name directory is a collection of observations, never an inferred Person.
    domestic_manifest=docs/'data/registry/domestic/manifest.json'
    name_rows={}
    if domestic_manifest.is_file():
        if read(domestic_manifest).get('snapshotId')!=sid: raise ValueError('SEO_DOMESTIC_SNAPSHOT_MISMATCH')
        public_events={event_key(e):e for e in catalog['events'] if e.get('detailStatus')=='published'}
        for shard in sorted((docs/'data/registry/domestic/shards').glob('*.json')):
            for person in read(shard):
                name=person.get('chineseName') or person.get('displayName','')
                if not re.fullmatch(r'[\u4e00-\u9fff]{2,6}',name): continue
                for sighting in person.get('sightings',[]):
                    key=event_key(sighting);event=public_events.get(key)
                    number=str(sighting.get('playerNo') or '')
                    if not event or not number.isdigit():continue
                    # A public event roster row is a fact, not cross-event identity proof.
                    name_rows.setdefault(name,{})[(key,number)]={'event':event,'playerNo':number,'rank':sighting.get('rank'),'score':sighting.get('score')}
    eligible_names=sorted(((name,list(rows.values())) for name,rows in name_rows.items() if len(rows)>=2),key=lambda item:(-len(item[1]),item[0]))[:NAME_PAGE_LIMIT]
    name_routes={name:'/names/name-'+digest(name.encode())[:20] for name,_ in eligible_names}
    for name,rows in eligible_names:
        rows.sort(key=lambda r:(str(r['event'].get('date') or ''),event_key(r['event']),r['playerNo']),reverse=True)
        body=f'<p>已收录 {len(rows)} 条同名参赛记录。姓名相同不代表同一人；以下记录不合并为个人履历，也不推断 FIDE 身份。</p>'
        # Exact registry names only, no presentation suggestions promoted to authority.
        matches=[p for p in selected if name in (p.get('chineseName'),p.get('displayName'))]
        if matches:body+='<h2>注册表中的同名棋手</h2><p>'+ ' · '.join(player_link(p)+'（'+esc(p['fideID'])+'）' for p in matches)+'</p><p>同名参赛记录不自动归属于以上棋手。</p>'
        body+='<h2>同名参赛记录</h2>'+table(['日期','赛事 / 组别','名单编号','名次','积分'],[[esc(r['event'].get('date') or '日期未记录'),event_link(r['event']),esc(r['playerNo']),esc(r['rank'] or '—'),esc(r['score'] if r['score'] is not None else '—')] for r in rows])
        body+='<p>'+anchor('/?q='+quote(name),'在站内继续检索此姓名')+' · '+anchor('/names','中文姓名目录')+'</p>'
        add(name_routes[name],name+' · 国际象棋同名参赛记录','按公开赛事与名单编号区分记录；此页为姓名目录，不是已确认的个人档案。',body,[{'@type':'CollectionPage','name':name+'同名参赛记录'}])
    directory_pages('/names','中文姓名目录',[anchor(name_routes[name],name)+f' · {len(rows)} 条参赛记录' for name,rows in sorted(eligible_names)],'有公开赛事记录的中文姓名索引；同名不代表同一棋手。')
    for e in selected_events:
        key=event_key(e); title=e.get('displayName') or e.get('name') or key
        desc=f'{title}的已收录赛事信息与棋谱。{coverage(e)}。'
        body=table(['日期','组别','参赛人数','轮次','可复盘棋谱'],[[esc(e.get('date') or '未记录'),esc(e.get('groupLabel') or '未标注'),esc(e.get('participants') if e.get('participants') is not None else '未记录'),esc(e.get('rounds') or '未记录'),esc(e.get('gameCount',0))]])
        zh, en = event_routes[key], event_en[key]
        title_en = event_title_en(e)
        interactive = '/?event='+quote(key)+'&view=interactive'
        details = e.get('detailStatus') == 'published'
        games = e.get('gameCount')
        desc_en = f"Chess event archive · {e.get('date') or 'Date unknown'} · {title_en}. "
        desc_en += f"{games} recorded games." if games else "No games available for replay."
        body_en = '<p>'+anchor(zh,'中文')+' · '+anchor('/events/en','All events')+'</p>'
        body_en += table(['Date','Time control','Participants','Rounds','Games'],
                         [[esc(e.get(field) if e.get(field) not in (None,'') else '—')
                           for field in ('date','timeControl','participants','rounds','gameCount')]])
        if not details:
            body += '<p>暂无成绩详情。</p>'
            body_en += '<p>Standings are unavailable.</p>'
        if not games:
            body += '<p>暂无可复盘棋谱。</p>'
        if details or games:
            body += '<p>'+anchor(interactive,'打开交互式赛事记录')+'</p>'
            body_en += '<p>'+anchor(interactive,'Interactive event record (中文)')+'</p>'

        if e.get('pgnPath'):
            url='/'+str(e['pgnPath']).lstrip('/')
            if url.startswith('/api/event-pgn?'):
                body += '<p>'+anchor(url,'下载本赛事 PGN')+'</p>'
                body_en += '<p>'+anchor(url,'Download event PGN')+'</p>'
        for field in ('attribution','license'):
            if e.get(field): body_en += '<p>'+esc(e[field])+'</p>'
        if e.get('attribution'):body+='<p>'+esc(e['attribution'])+'</p>'
        if e.get('license'):body+='<p>许可：'+esc(e['license'])+'</p>'
        # Copy only explicitly public structured rows, never raw capture evidence.
        detail_path=e.get('detailPath') or ''
        if re.fullmatch(r'data/index/event-details/[A-Za-z0-9_-]+\.json',detail_path) and (docs/detail_path).is_file():
            detail=read(docs/detail_path)
            if detail.get('snapshotId')!=sid: raise ValueError('SEO_DETAIL_SNAPSHOT_MISMATCH')
            ev_status=detail.get('eventStatus') if isinstance(detail.get('eventStatus'),dict) else {}
            st_non_final=(detail.get('standingsFinal') is False) or bool(detail.get('standingsLagging')) or (ev_status.get('standingsFinal') is False)
            st_through=detail.get('standingsThroughRound') if detail.get('standingsThroughRound') is not None else ev_status.get('standingsThroughRound')
            st_heading_zh=ev_status.get('standingsHeading') or (f'暂列排名 · 截至第 {st_through} 轮' if (st_non_final and st_through is not None) else ('暂列排名' if st_non_final else '成绩摘要'))
            st_heading_en=(f'Provisional Standings (through Round {st_through})' if (st_non_final and st_through is not None) else ('Provisional Standings' if st_non_final else 'Standings'))
            notices=[str(x) for x in (detail.get('standingsNotice'), ev_status.get('roundStatusNote')) if x]
            if notices:
                body+='<p class="seo-status-notice">'+esc(' · '.join(notices))+'</p>'
                body_en+='<p class="seo-status-notice">Standings are provisional or pending verification; see Chinese event details for notes.</p>'
            standings=detail.get('standings',[])[:15]
            roster={str(p.get('playerNo')):p for p in detail.get('players',[])}
            rows=[]
            rows_en=[]
            for r in standings:
                rp=roster.get(str(r.get('playerNo')),{})
                ident=str(rp.get('fideID') or '');name=players.get(ident,{}).get('displayName') or rp.get('name') or r.get('name') or '姓名未记录'
                rows.append([esc(r.get('rank') or r.get('place') or '—'),player_link(players[ident]) if ident in players else esc(name),esc(r.get('points',r.get('score')) if r.get('points',r.get('score')) is not None else '—')])
                label = anchor(english_routes[ident],english_name(players[ident])) if ident in players else esc(rp.get('name') or r.get('name') or '—')
                rows_en.append([rows[-1][0],label,rows[-1][2]])
            if rows_en: body_en += f'<h2>{esc(st_heading_en)}</h2>'+table(['Rank','Player','Points'],rows_en)
            if rows:body+=f'<h2>{esc(st_heading_zh)}</h2>'+table(['名次','棋手','积分'],rows)
        ev_matches = brilliancies_by_event.get(key) or brilliancies_by_event.get(e.get('id', '')) or brilliancies_by_event.get(e.get('name', '')) or []
        if ev_matches:
            b_links = [anchor(f'/brilliancies?id={bid}', f'{btitle}（{bmv} !!）') for bid, btitle, bmv in ev_matches]
            body += '<h2>赛事妙手</h2><p>本赛事收录的实战妙手：' + ' · '.join(b_links) + '</p>'
        body+='<p>'+anchor('/events','查找其他赛事')+' · '+anchor('/methodology','棋谱覆盖如何计量')+'</p>'
        # Results archives have no verified venue or ticket inventory.
        graph=[{'@type':'CollectionPage','name':title,'url':ORIGIN+event_routes[key],
                'description':desc,'inLanguage':'zh-CN','@id':ORIGIN+event_routes[key]+'#page'}]
        add(zh,title,desc,'<p>'+anchor(en,'English')+'</p>'+body,graph)
        alternate = alternates(zh,en)
        outputs[route_file(zh)] = outputs[route_file(zh)].replace('</head>',alternate+'</head>')
        outputs[route_file(en)] = english_page(en,title_en+' · Chess event',desc_en,body_en,sid,[],alternate)
        page_specs[en] = {'title':title_en+' · Chess event'}
    rank_links=[]
    for g in ranks['groups']:
        for control,label in CONTROLS.items():
            rows=g.get('rankings',{}).get(control,{}).get('all',{}).get('players',[])[:30]
            if not rows:continue
            route=f'/leaderboards/{control}/{str(g["id"]).lower()}'
            title=f'中国棋手 {g["label"]} {label}等级分榜'
            desc=f'榜单生效月 {month[:7]}。按 {ranks["basisYear"]} 年自然年龄分组（{g["minAge"]} 岁'+(f'至 {g["maxAge"]} 岁' if g.get('maxAge') is not None else '及以上')+'），排除标记为不活跃的棋手；包含注册表覆盖的转出棋手。'
            body=table(['排序','棋手','等级分'],[[str(i),player_link(p),esc(players[str(p['fideID'])].get(control) if players[str(p['fideID'])].get(control) is not None else '未提供')] for i,p in enumerate(rows,1)])
            body+='<p>'+anchor('/leaderboards?cohort='+quote(str(g['id']))+'&control='+control,'切换年龄、性别和出生年份')+'</p>'
            add(route,title,desc,body);rank_links.append((route,g['label']+' · '+label))
    year_links=[];station_links={}
    for year in master['years']:
        yr=str(year['year']); route='/master-series/'+yr; year_links.append((route,yr+' 年'))
        station_rows=[]
        for station in year['stations']:
            label=station['station']
            # Unknown stations stay in the existing diagnostic area, not landing pages.
            if '待核' in label or '未知' in label: continue
            slug='station-'+digest((yr+'|'+label).encode())[:12]; sr=route+'/'+slug
            station_links[(yr,label)]=sr
            groups=[{**g,'displayName':g.get('groupLabel') or '组别待核','gameCount':g.get('playableGames',0)} for g in station['groups']]
            body=event_table(groups)+'<p>'+anchor(route,'查看本年度其他赛站')+'</p>'
            add(sr,yr+' 棋协大师赛'+label,'已收录组别的成绩与棋谱覆盖；本站记录不代表全部赛站。',body)
            station_rows.append([anchor(sr,label),esc(station['groupCount']),esc(station.get('latestDate') or '日期未记录')])
        body=table(['赛站','已收录组别','最近比赛日期'],station_rows)+'<p>'+anchor('/master-series','全部年份与交互筛选')+'</p>'
        add(route,yr+' 棋协大师赛','按赛站查看已收录组别、赛事成绩与棋谱覆盖。',body)
    catalog_rows=selected_events;chunks=[catalog_rows[i:i+25] for i in range(0,len(catalog_rows),25)] or [[]]
    def directory(base, index):
        return base if not index else f'{base}/page/{index+1}'
    def event_paging(index, english=False):
        base = '/events/en' if english else '/events'
        labels = ('First','Previous','Next','Last') if english else ('首页','上一页','下一页','末页')
        links = [anchor(directory(base,i),label) for i,label in zip((0,index-1,index+1,len(chunks)-1),labels)
                 if 0<=i<len(chunks) and i!=index]
        if index == 0 and len(chunks)>1:
            links.append('<details><summary>'+('All pages' if english else '全部页码')+'</summary>'+
                         ' '.join(anchor(directory(base,i),str(i+1)) for i in range(1,len(chunks)))+'</details>')
        return f'<nav class="seo-links">{index+1} / {len(chunks)} · '+' · '.join(links)+'</nav>'
    for i,chunk in enumerate(chunks):
        zh, en = directory('/events',i), directory('/events/en',i)
        if i:
            add(zh,f'赛事目录 · 第 {i+1} 页','按日期查找赛事、成绩与可用棋谱。',
                '<p>'+anchor(en,'English')+'</p>'+event_table(chunk)+event_paging(i))
            outputs[route_file(zh)] = outputs[route_file(zh)].replace('</head>',alternates(zh,en)+'</head>')
        title = 'Chess event archive' + (f' · Page {i+1}' if i else '')
        listing = table(['Date','Event','Games'],[[esc(e.get('date') or '—'),anchor(event_en[event_key(e)],event_title_en(e)),
                                                  esc(e.get('gameCount',0))] for e in chunk])
        body = '<p>'+anchor(zh,'中文')+'</p>'+listing+event_paging(i,True)
        outputs[route_file(en)] = english_page(en,title,f'Browse {len(selected_events):,} chess events by date, with available results and PGNs.',body,sid,[],alternates(zh,en))
        page_specs[en] = {'title':title}
    totals=metrics["totals"]
    blocks={
      'index.html':('<h2>查找棋手与比赛</h2><p>已收录 '+esc(totals['playersWithGames'])+' 名有棋谱棋手，公共目录提供 '+esc(totals['playableUniqueGames'])+' 局独立可复盘棋谱。</p><div class="seo-links">'+''.join(player_link(p) for p in selected[:8])+'</div><p>'+anchor('/players','全部 FIDE 棋手目录')+' · '+anchor('/names','中文姓名目录')+'</p>'),
      'events.html':'<h2>赛事目录</h2>'+event_table(chunks[0])+event_paging(0),
      'leaderboards.html':'<h2>标准棋 · 成年组</h2>'+table(['排序','棋手','等级分'],[[str(i),player_link(p),esc(players[str(p['fideID'])].get('standard'))] for i,p in enumerate(next(g for g in ranks['groups'] if g['id']=='OPEN')['rankings']['standard']['all']['players'][:20],1)])+f'<p>官方榜单生效月：{month[:7]}。自然年龄、非赛事名次；含注册表覆盖的转出棋手。</p>',
      'master-series.html':'<h2>按年份查看赛站</h2><div class="seo-links">'+''.join(anchor(p,l) for p,l in year_links)+'</div>'+''.join('<h3>'+esc(y['year'])+' 年</h3><ul>'+''.join('<li>'+anchor(station_links[(str(y['year']),s['station'])],s['station'])+' · '+esc(s['groupCount'])+' 个已收录组别</li>' for s in y['stations'] if (str(y['year']),s['station']) in station_links)+'</ul>' for y in master['years']),
      'brilliancies.html':'<h2>精选实战妙手</h2><p>精选实战中的弃子招法，提供引擎复核记录、实际续着和分析变化。</p>'+table(['标题','对阵','妙手','解说'],brilliancy_rows)}
    for template in TEMPLATES:
        route='/' if template=='index.html' else '/'+template.removesuffix('.html')
        raw=(docs/template).read_text(); title=re.search(r'<title>(.*?)</title>',raw,re.S)[1].split(' · ')[0]
        description=re.search(r'<meta name="description" content="([^"]*)"',raw)[1]
        raw=re.sub(r'<title>.*?</title>','',raw,flags=re.S);raw=re.sub(r'\s*<meta name="(?:description|robots)"[^>]*>','',raw)
        raw=raw.replace('</head>',metadata(route,title,description,[{'@type':'WebSite' if route=='/' else 'CollectionPage','@id':ORIGIN+route,'url':ORIGIN+route,'name':title}])+f'<meta name="chessdb-snapshot" content="{esc(sid)}"><link rel="stylesheet" href="/seo.css?v=20260918-1"><script src="/seo.js?v=20260918-1" defer></script></head>')
        extra=('<details class="seo-directory"><summary>按年龄与棋种查看榜单</summary><div class="seo-links">'+''.join(anchor(p,l) for p,l in rank_links)+'</div></details>') if template=='leaderboards.html' else ''
        fragment=f'<noscript><style>#eventsStatus,#reportLoading,.events-toolbar,#timeTabs,.leaderboard-filters,#refreshButton,.br-toolbar,#brListContainer{{display:none!important}}</style></noscript><section id="seo-content" class="seo-content">{blocks[template]}</section>{extra}{footer()}'
        if template=='events.html':
            raw=raw.replace('</head>',alternates('/events','/events/en')+'</head>')
            fragment='<p class="seo-links">'+anchor('/events/en','English event archive')+'</p>'+fragment
        if template=='master-series.html':
            fragment+='<nav class="seo-links" aria-label="年度赛事页面">'+''.join(anchor(p,l) for p,l in year_links)+'</nav>'
        if template=='index.html':
            raw=raw.replace('</body>','<div class="seo-home-directory">'+fragment+'</div></body>',1)
        else:
            raw=raw.replace('</main>',fragment+'</main>',1)
        outputs[template]=raw;page_specs[route]={'title':title}
    # Previous metadata preserves published URL allocation and semantic dates, never facts.
    old={p['route']:p for p in previous.get('pages',[])};pages=[]
    for route, spec in page_specs.items():
        path=route_file(route);raw=outputs[path].encode();semantic=re.sub(r'<meta name="chessdb-snapshot"[^>]*>','',outputs[path])
        # Snapshot cache-busting values are excluded only from the metadata comparison.
        sh=digest(semantic.encode());prev=old.get(route,{})
        lastmod=prev.get('lastmod',now) if prev.get('contentSha256')==sh else now
        pages.append({'route':route,'file':path,'sha256':digest(raw),'bytes':len(raw),'contentSha256':sh,'lastmod':lastmod,**spec})
    maps, dates = build_sitemaps(pages, previous, now)
    outputs.update(maps)
    outputs['llms.txt']='# ChessDB 中国国际象棋棋手数据库\n\n公开棋手、FIDE 等级分、赛事成绩与棋谱；完整性以各页标注为准。\n\n'+''.join(f'- [{label}]({ORIGIN}{route})\n' for route,label in [('/players/en','Chess players in English'),('/players','全部 FIDE 棋手'),('/names','中文姓名目录'),('/events','查棋谱'),('/events/en','Chess events in English'),('/leaderboards','棋手排行榜'),('/master-series','棋协大师赛'),('/brilliancies','实战妙手'),('/methodology','口径与许可'),('/developers','API 与 PGN')])
    templates={name:digest((docs/name).read_bytes()) for name in TEMPLATES}
    assets={name:digest((docs/name).read_bytes()) for name in ('seo.css','seo.js','ui.css')}
    manifest={'schemaVersion':1,'snapshotId':sid,'origin':ORIGIN,'generatedAt':now,'registryListDate':month,'templates':templates,'assets':assets,'builderSha256':digest(Path(__file__).read_bytes()),'pages':sorted(pages,key=lambda p:p['route']),'routes':{'players':player_routes,'english':english_routes,'events':event_routes,'eventsEnglish':event_en,'names':name_routes},'coverage':{'registryPlayers':len(players),'playerPages':len(player_routes),'eventPages':len(event_routes),'englishEventPages':len(event_en),'namePages':len(name_routes),'englishProfiles':len(english_routes),'sitemapShardLimit':SITEMAP_LIMIT},'sitemapDates':dates,'files':[{'file':name,'sha256':digest(body.encode()),'bytes':len(body.encode())} for name,body in sorted(outputs.items())]}
    target.parent.mkdir(parents=True,exist_ok=True)
    staging=Path(tempfile.mkdtemp(prefix='.seo-',dir=target.parent))
    try:
        for name,body in outputs.items():
            p=staging/'output'/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(body)
        (staging/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        # Validate before touching the previous generated tree.
        from validate_seo_pages import validate
        validate(root,seo_root=staging,expected_snapshot=sid,check_snapshot=False)
        if target.exists():shutil.rmtree(target)
        staging.rename(target)
    finally:
        if staging.exists():shutil.rmtree(staging)
    print(json.dumps({'snapshotId':sid,'seoPages':len(pages)},ensure_ascii=False))
    return manifest

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=ROOT);args=parser.parse_args()
    from snapshot_context import snapshot_id
    build(args.root,snapshot_id())
if __name__=='__main__':main()
