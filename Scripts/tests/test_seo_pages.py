import contextlib
import gzip
import copy
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import urlparse
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import verify_seo_online as online
import build_seo_pages as builder
import validate_seo_pages as gate
from notify_search_engines import changed_urls, submit_urls

class SeoReleaseTests(unittest.TestCase):
    def test_host_migration_submits_unchanged_current_paths(self):
        route = {'route':'/players/fide-8602980','contentSha256':'same'}
        previous = {'origin':'https://chessdb.aigclabs.cc','pages':[route,{'route':'/removed','contentSha256':'x'}]}
        current = {'origin':builder.ORIGIN,'pages':[route]}
        self.assertEqual(changed_urls(previous,current),[builder.ORIGIN+route['route']])
        self.assertEqual(changed_urls(current,current),[])

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);self.docs=self.root/'docs';self.docs.mkdir()
        for name in builder.TEMPLATES+('seo.css','seo.js','ui.css'):shutil.copy2(builder.ROOT/'docs'/name,self.docs/name)
        self.sid='fixture-one'; self.player={'fideID':'8602980','displayName':'侯逸凡','name':'Hou, Yifan','standard':2596,'rapid':None,'blitz':2521,'federation':'CHN'}
        self.write('data/registry/players.json',[self.player]);self.write('data/registry/manifest.json',{'listDate':'2026-09-01'})
        self.write('data/public-metrics.json',{'snapshotId':self.sid,'totals':{'playersWithGames':1,'playableUniqueGames':2}})
        event={'id':'chess-results:1234567','tournamentID':'1234567','displayName':'合成大师赛 · 公开组','date':'2026-09-01','series':'chess-association-master','detailStatus':'published','detailPath':'data/index/event-details/tnr1234567.json','gameCount':2,'pgnPath':'api/event-pgn?event=example','replayCoverage':{'label':'仅直播台次完整'}}
        self.write('data/index/public-events.json',{'snapshotId':self.sid,'events':[event]})
        self.write('data/index/event-details/tnr1234567.json',{'snapshotId':self.sid,'players':[{'playerNo':'1','fideID':'8602980','name':'错误来源姓名'}],'standings':[{'playerNo':'1','rank':1,'score':'7,5'}]})
        self.write('data/master-series-summary.json',{'snapshotId':self.sid,'years':[{'year':2026,'stations':[{'station':'合成站','groupCount':1,'groups':[{'tournamentID':'1234567','groupLabel':'公开组','playableGames':2}]}]}]})
        self.write('data/leaderboards.json',{'basisYear':2026,'groups':[{'id':'OPEN','label':'成年组','minAge':19,'maxAge':None,'rankings':{'standard':{'all':{'players':[self.player]}}}}]})
        self.write('api/v1/player-buckets/e4.json',{'snapshotId':self.sid,'players':{'8602980':{**self.player,'displayName':'错误 API 姓名','playableGameCount':2,'packages':[{'id':'all','gameCount':2,'publicURL':'https://data.chessdb.aigclabs.cc/example.pgn'}],'events':[]}}})
    def write(self,name,value):
        p=self.docs/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(value,ensure_ascii=False))
    def build(self,sid=None,now='2026-09-18T00:00:00+00:00'):
        with contextlib.redirect_stdout(io.StringIO()):return builder.build(self.root,sid or self.sid,now)
    def test_registry_authority_missing_rating_and_scores_survive_projection(self):
        m=self.build();text=(self.docs/'data/seo/output/players/fide-8602980.html').read_text()
        self.assertIn('侯逸凡',text);self.assertNotIn('错误 API 姓名',text);self.assertIn('未提供',text);self.assertIn('2026-09',text)
        event=(self.docs/'data/seo/output/events/1234567.html').read_text();self.assertIn('src="/archive-entry.js?', event)
        self.assertIn('src="/archive-entry.js?', text)
        self.assertIn('7,5',event);self.assertIn('侯逸凡',event);self.assertNotIn('错误来源姓名',event)
        self.assertEqual(m['routes']['events']['1234567'],'/events/1234567')
    def test_sitemap_growth_dates_and_invalid_shards(self):
        pages=[{'route':f'/events/en/{i:05}', 'lastmod':'2026-01-01'} for i in range(50001)]
        maps, dates=builder.build_sitemaps(pages,{},'2026-01-01')
        self.assertEqual(len(dates),3)
        manifest={'files':[{'file':k,'sha256':builder.digest(v.encode())} for k,v in maps.items()],
                  'sitemapDates':dates,'pages':pages}
        gate.validate_maps(manifest,lambda k:maps[k].encode())
        pages[-1]['lastmod']='2026-01-02'
        _,next_dates=builder.build_sitemaps(pages,manifest,'2026-01-02')
        self.assertEqual(list(next_dates.values()),['2026-01-01','2026-01-01','2026-01-02'])
        key='sitemap-events-en-001.xml'
        maps[key]=maps[key].replace('/events/en/00000','/events/en/00001')
        with self.assertRaisesRegex(ValueError,'SITEMAP_MISMATCH'):
            gate.validate_maps(manifest,lambda k:maps[k].encode())
        with patch.object(builder,'SITEMAP_BYTES',250):
            small,dates=builder.build_sitemaps(pages[:1],{},'2026-01-02')
            self.assertEqual(len(dates),1)
        with patch.object(builder,'SITEMAP_BYTES',500):
            small,dates=builder.build_sitemaps(pages[:5],{},'2026-01-02')
            self.assertEqual(len(dates),2)
            self.assertTrue(all(len(v.encode())<=500 for v in small.values()))

    def test_english_profile_and_results_archive(self):
        self.player.update(title='GM',chineseName='侯逸凡')
        self.write('data/registry/players.json',[self.player])
        m=self.build()
        output=self.docs/'data/seo/output'
        route=m['routes']['english']['8602980']
        en=(output/builder.route_file(route)).read_text()
        zh=(output/'players/fide-8602980.html').read_text()
        self.assertIn('Hou Yifan',en)
        self.assertIn('Download PGN (2 games)',en)
        self.assertNotIn('错误 API 姓名',en)
        self.assertIn('Unrated / unavailable',en)
        self.assertIn(route,(output/'players/en.html').read_text())
        self.assertIn(route,(output/'sitemap-players-en-001.xml').read_text())
        for text in [zh,en]:
            self.assertIn('hreflang="en"',text)
            self.assertIn('hreflang="zh-CN"',text)
            self.assertIn('https://chessdiff.com/',text)
        event=(output/'events/1234567.html').read_text()
        self.assertNotIn('SportsEvent',event)
        self.assertIn('CollectionPage',event)
        self.player.pop('title')
        self.write('data/registry/players.json',[self.player])
        self.assertEqual(self.build()['routes']['english']['8602980'],route)

    def test_titled_player_without_games_has_no_download_or_false_event(self):
        player={**self.player,'fideID':'1234567','title':'IM','name':'Test, Player','displayName':'Test, Player'}
        self.write('data/registry/players.json',[self.player,player])
        m=self.build()
        self.assertIn('8602980',m['routes']['english'])
        route=m['routes']['english']['1234567']
        page=(self.docs/'data/seo/output'/builder.route_file(route)).read_text()
        self.assertIn('No playable games',page)
        self.assertNotIn('Download PGN',page)
        self.assertNotIn('SportsEvent',page)
        self.assertIn('/players/fide-1234567',page)

    def test_archive_rejects_event_claims_across_formats(self):
        for data in [
            {'@type':'Event', 'location':{'name':'unverified'}},
            [{'@graph':[{'mainEntity':{'@type':['Thing','https://schema.org/SportsEvent']}}]}],
            {'itemListElement':[{'item':{'@type':'schema:Event'}}]},
        ]:
            with self.subTest(data=data), self.assertRaisesRegex(ValueError,'SEO_UNSUPPORTED_EVENT'):
                gate.Document().feed(f'<script type="Application/LD+JSON; charset=utf-8">{json.dumps(data)}</script>')
        for attr in ['itemscope itemtype="https://schema.org/SportsEvent"', 'typeof="Thing schema:Event"']:
            with self.subTest(attr=attr), self.assertRaisesRegex(ValueError,'SEO_UNSUPPORTED_EVENT'):
                gate.Document().feed(f'<div {attr}></div>')
        gate.Document().feed('<script type="application/ld+json">{"@type":"CollectionPage","name":"SportsEvent"}</script>')

    def test_unsupported_event_and_broken_alternates_block_publication(self):
        self.player['title']='GM'
        self.write('data/registry/players.json',[self.player])
        original=builder.english_page
        def invalid_alternate(*args,**kwargs):
            return original(*args,**kwargs).replace('hreflang="zh-CN"', 'hreflang="fr"')
        with patch.object(builder,'english_page',invalid_alternate):
            with self.assertRaisesRegex(ValueError,'SEO_ALTERNATE_MISMATCH'):
                self.build()
        render=builder.render_page
        def invalid_event(*args,**kwargs):
            return render(*args,**kwargs).replace('"@type":"CollectionPage"','"@type":"SportsEvent"')
        with patch.object(builder,'render_page',invalid_event):
            with self.assertRaisesRegex(ValueError,'SEO_UNSUPPORTED_EVENT'):
                self.build()

    def test_complete_english_directory_and_bilingual_packed_html(self):
        from public_site_surface import pack_public_pages,validate_packed_pages,generated_html_paths
        players=[self.player]+[dict(self.player,fideID=str(100000+i)) for i in range(100)]
        self.write('data/registry/players.json',players)
        manifest=self.build()
        output=self.docs/'data/seo/output'
        self.assertEqual(len(manifest['routes']['english']),101)
        self.assertIn('/players/en/page/2',(output/'players/en.html').read_text())
        self.assertIn('/players/en/fide-8602980',(output/'players/en/page/2.html').read_text())
        site=self.root/'site'
        pack_public_pages(output,site,manifest['files'])
        generated=generated_html_paths(self.docs)
        self.assertEqual(len(validate_packed_pages(site,generated)),204)
        self.assertFalse((site/'players/en/fide-100000.html').exists())
        self.assertFalse((site/'players/fide-100000.html').exists())
        for path in ('players.html', 'players/page/2.html', 'players/en.html', 'events/en.html'):
            self.assertEqual((site/path).read_bytes(), (output/path).read_bytes())
        zh=site/f'data/seo-zh/{100000%256}.bin'
        original=zh.read_bytes()
        zh.write_bytes((site/f'data/seo-en/{100000%256}.bin').read_bytes())
        with self.assertRaisesRegex(ValueError,'SEO_BUCKET_INVALID'):
            validate_packed_pages(site,generated)
        zh.unlink()
        with self.assertRaisesRegex(ValueError,'SEO_BUCKET_INVENTORY'):
            validate_packed_pages(site,generated)
        zh.write_bytes(original)
        bucket=site/f'data/seo-en/{100000%256}.bin'
        bucket.write_text('{"100000":"changed"}')
        with self.assertRaisesRegex(ValueError,'SEO_BUCKET_INVALID'):
            validate_packed_pages(site,generated)
        bucket.write_bytes(gzip.compress(b'{}'))
        with self.assertRaisesRegex(ValueError,'SEO_BUCKET_MISSING'):
            validate_packed_pages(site,generated)
        bucket.unlink()
        with self.assertRaisesRegex(ValueError,'SEO_BUCKET_INVENTORY'):
            validate_packed_pages(site,generated)

    def test_mixed_snapshot_is_rejected_before_replacing_previous_output(self):
        self.build();p=self.docs/'data/seo/manifest.json';original=p.read_bytes()
        self.write('data/public-metrics.json',{'snapshotId':'wrong'})
        with self.assertRaisesRegex(ValueError,'INPUT_SNAPSHOT'):self.build()
        self.assertEqual(p.read_bytes(),original)
    def test_rebuild_preserves_semantic_lastmod_and_does_not_notify_unchanged(self):
        first=self.build()
        for name in ['data/public-metrics.json','data/index/public-events.json','data/master-series-summary.json','data/index/event-details/tnr1234567.json','api/v1/player-buckets/e4.json']:
            p=self.docs/name;d=json.loads(p.read_text());d['snapshotId']='fixture-two';p.write_text(json.dumps(d))
        second=self.build('fixture-two','2026-09-19T00:00:00+00:00')
        self.assertEqual(changed_urls(first,second),[])
        self.assertEqual([p['lastmod'] for p in first['pages']],[p['lastmod'] for p in second['pages']])
    def test_changed_rating_changes_player_page_and_notification(self):
        first=self.build();self.player['standard']=2600;self.write('data/registry/players.json',[self.player]);second=self.build(now='2026-09-19T00:00:00+00:00')
        self.assertIn(builder.ORIGIN+'/players/fide-8602980',changed_urls(first,second))
    def test_online_canary_parses_http_body_and_rejects_wrong_sitemap(self):
        manifest=self.build()
        output=self.docs/'data/seo/output'
        pgn=b'fixture PGN'
        sha=online.hashlib.sha256(pgn).hexdigest()
        def fetch(url,follow=True):
            u=urlparse(url);path=u.path;headers='';status=200;mime='text/html';body=b'home'
            destination='';hops=0;effective=url
            machine=path.startswith(('/api/','/data/'))
            if u.netloc!=urlparse(builder.ORIGIN).netloc and not machine:
                destination=builder.ORIGIN+path+('?' + u.query if u.query else '')
                status=302 if u.netloc==urlparse(online.LEGACY).netloc else 308
            if path=='/' and ('fideID=' in u.query or 'event=' in u.query) and 'view=interactive' not in u.query:
                key='players' if 'fideID=' in u.query else 'events'
                destination=builder.ORIGIN+next(iter(manifest['routes'][key].values()))
                if 'utm_source=' in u.query:destination+='?utm_source=canary'
                if status==200:status=308
            if destination and follow:
                status=200;effective=destination;destination='';hops=1
            if path=='/__seo_missing_page_probe__':status=404
            elif path=='/robots.txt':mime='text/plain';body=f'Sitemap: {builder.ORIGIN}/sitemap.xml'.encode()
            elif path=='/llms.txt':mime='text/plain'
            elif path.startswith('/sitemap'):mime='application/xml';body=(output/path[1:]).read_bytes()
            elif path=='/data/index/event-pgn-objects.json':mime='application/json';body=json.dumps({'events':{'1458883':{'sha256':sha}}}).encode()
            elif path=='/api/event-pgn':
                if u.query.endswith('0'*16):status=409;mime='text/plain';body=b'PGN snapshot changed'
                else:mime='application/x-chess-pgn';body=pgn
            elif machine:mime='application/json';body=b'{}'
            elif not u.query and not hops and not destination:body=(output/builder.route_file(path)).read_bytes()
            if u.query:headers='x-robots-tag: noindex, follow'
            return {'http_code':status,'content_type':mime,'redirect_url':destination,'num_redirects':hops,'url_effective':effective},body,headers
        with patch.object(online,'fetch',side_effect=fetch):
            self.assertEqual(online.verify(self.root)['pages'],len(manifest['pages']))
            (output/'sitemap.xml').write_text('<urlset/>')
            with self.assertRaisesRegex(ValueError,'SITEMAP_MISMATCH'):online.verify(self.root)
    def test_tampered_html_and_changed_templates_fail_deploy(self):
        self.build();p=self.docs/'data/seo/output/index.html';p.write_text(p.read_text()+'tampered')
        with self.assertRaisesRegex(ValueError,'HASH_MISMATCH'):gate.validate(self.root,expected_snapshot=self.sid,check_snapshot=False)
        self.build();(self.docs/'index.html').write_text('different template')
        with self.assertRaisesRegex(ValueError,'TEMPLATE_REBUILD_REQUIRED'):gate.validate(self.root,expected_snapshot=self.sid,check_snapshot=False)
    def test_unsafe_manifest_paths_are_rejected(self):
        for path in ['../index.html','/index.html','private.html','events/../../private.html']:
            with self.subTest(path=path),self.assertRaises(ValueError):gate.safe_file(path)
    def test_hostile_name_is_escaped_and_jsonld_remains_parseable(self):
        self.player['displayName']='合成</script><script>alert(1)</script>';self.write('data/registry/players.json',[self.player]);self.build()
        text=(self.docs/'data/seo/output/players/fide-8602980.html').read_text();self.assertNotIn('<script>alert(1)',text)
        d=gate.Document();d.feed(text);self.assertIn('合成',json.dumps(d.ld,ensure_ascii=False))
    def test_all_registry_players_have_pages_without_api_or_games(self):
        extra={'fideID':'999999','displayName':'合成棋手','name':'Fixture Player','federation':'CHN','standard':None}
        self.write('data/registry/players.json',[self.player,extra]);m=self.build()
        self.assertEqual(len(m['routes']['players']),2)
        text=(self.docs/'data/seo/output/players/fide-999999.html').read_text()
        self.assertIn('本站暂未收录可复盘棋谱',text);self.assertIn('未提供',text)
        directory=(self.docs/'data/seo/output/players.html').read_text();self.assertIn('/players/fide-999999',directory)
        self.write('data/registry/players.json',[self.player])
        with self.assertRaisesRegex(ValueError,'REGISTRY_COVERAGE'):gate.validate(self.root,expected_snapshot=self.sid,check_snapshot=False)
    def test_name_directory_keeps_roster_rows_separate_and_rejects_unpublished(self):
        self.write('data/registry/domestic/manifest.json',{'snapshotId':self.sid})
        sightings=[{'eventID':'chess-results-tnr1234567','playerNo':'1','rank':2,'score':'7'}, {'eventID':'chess-results-tnr1234567','playerNo':'2','rank':3,'score':'6'}, {'eventID':'chess-results-tnr9999','playerNo':'3'}]
        self.write('data/registry/domestic/shards/00.json',[{'displayName':'合成姓名','sightings':sightings},{'displayName':'合成姓名','sightings':sightings[:1]}])
        m=self.build();route=m['routes']['names']['合成姓名'];text=(self.docs/'data/seo/output'/builder.route_file(route)).read_text()
        self.assertIn('2 条同名参赛记录',text);self.assertIn('不合并为个人履历',text);self.assertNotIn('9999',text)
        doc=gate.Document();doc.feed(text);self.assertNotIn('"Person"',json.dumps(doc.ld))
        self.write('data/registry/domestic/manifest.json',{'snapshotId':'wrong'})
        with self.assertRaisesRegex(ValueError,'DOMESTIC_SNAPSHOT'):self.build()
    def test_large_indexnow_submission_batches_and_retries_failed_urls_only(self):
        urls=[builder.ORIGIN+'/players/fide-'+str(i) for i in range(10001)];sizes=[]
        def send(args,**kwargs):
            payload=json.loads(Path(args[args.index('--data-binary')+1][1:]).read_text());sizes.append(len(payload['urlList']))
            return subprocess.CompletedProcess(args,0,stdout='202' if len(sizes)==1 else '500')
        with patch('notify_search_engines.subprocess.run',side_effect=send):result=submit_urls(urls,'fixturekey')
        self.assertEqual(sizes,[10000,1]);self.assertEqual(result['pendingURLs'],urls[-1:]);self.assertEqual(result['status'],'retry-needed')
    def test_full_event_catalog_and_pagination(self):
        original=json.loads((self.docs/'data/index/public-events.json').read_text())['events'][0]
        archive=[{'id':f'ev-{i}', 'name':f'Archive {i}', 'gameCount':0} for i in range(1151)]
        self.write('data/index/public-events.json',{'snapshotId':self.sid,'events':archive+[original]})
        m=self.build()
        self.assertEqual(len(m['routes']['eventsEnglish']),1152)
        self.assertEqual(m['routes']['events']['1234567'],'/events/1234567')
        output=self.docs/'data/seo/output'
        self.assertTrue((output/'events/en/page/47.html').exists())
        raw=(output/'events/en/ev-0.html').read_text()
        self.assertIn('Standings are unavailable',raw)
        self.assertNotIn('Download event PGN',raw)
        self.assertIn('href="/events/ev-0"',raw)
        self.assertIn('/players/en/fide-8602980',(output/'events/en/1234567.html').read_text())
        self.write('data/index/public-events.json',{'snapshotId':self.sid,'events':[original,original]})
        with self.assertRaisesRegex(ValueError,'SEO_EVENT_ID_COLLISION'):
            self.build()
    def test_notifications_include_removals(self):
        self.assertEqual(changed_urls({'pages':[{'route':'/gone','contentSha256':'x'}]},{'pages':[]}),[builder.ORIGIN+'/gone'])
if __name__=='__main__':unittest.main()
