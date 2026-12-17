"""Read-only ChessDB 2A/2B checks. Never write the collector or public data."""
import csv
import json
import re
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

DB = Path(__file__).resolve().parents[2]
DATA = DB / 'docs/data'
SERIES = 'chess-association-master'
PLAN26 = '珠海 深圳 青岛 安阳 嘉兴 盐城 绍兴 蚌埠 杭州 儋州 呼和浩特 聊城 上海 南京 吉安 吐鲁番 兴化 大庆 重庆 长沙'.split()


def read(path):
    return json.loads(path.read_bytes())


def counts(items):
    return dict(sorted(Counter(items).items()))


def label(year, station):
    if year == 2025 and station == '广西南宁站':
        return '南宁站'
    return station


def points(value):
    return {'1': 2, '0': 0, '½': 1, '+': 2, '-': 0}.get(value)


def score_audit(event):
    """Accumulate half points. A missing score or an unrecognised bye stays unknown."""
    roster = [str(p['playerNo']) for p in event['players']]
    table = [str(p['playerNo']) for p in event['standings']]
    issues = set()
    if not roster or set(roster) != set(table) or len(set(roster)) != len(roster) or len(set(table)) != len(table):
        issues.add('roster')
    total = Counter()
    ranks = []
    unranked = []
    unknown = set()
    if [int(r['round']) for r in event['rounds']] != list(range(1, int(event['roundCount'])+1)):
        issues.add('rounds')
    missing = Counter()
    roster_set = set(roster)
    for rnd in event['rounds']:
        used = set()
        for pair in rnd['pairings']:
            sides = [pair.get(color) or {} for color in ('white', 'black')]
            ids = [str(p['playerNo']) for p in sides if p.get('playerNo')]
            scores = [points(t) for t in str(pair.get('result')).split(' - ')]
            bye = any(str(p.get('name','')).strip().lower() in ('bye','not paired') for p in sides)
            if bye and len(scores)==2 and len(ids)==1 and None not in scores:
                scores = [scores[0 if sides[0].get("playerNo") else 1]]
            if len(ids) != (1 if bye else 2):
                issues.add('pairing')
                unknown.update(ids)
            if len(ids) != len(scores) or None in scores:
                issues.add('unverified')
                unknown.update(ids)
                continue
            for pid, score in zip(ids, scores):
                if pid in used or pid not in roster_set:
                    issues.add('pairing')
                    unknown.add(pid)
                used.add(pid)
                total[pid] += score
        missing.update(roster_set-used)
    residual = {}
    mismatches = []
    for p in event['standings']:
        pid = str(p['playerNo'])
        if p.get('score') in ('',None) or pid not in total:
            unknown.add(pid)
            continue
        score = Decimal(str(p['score']).replace(',', '.'))
        if p.get('rank'):
            ranks.append((int(p['rank']), score))
        else:
            unranked.append(pid)
        if pid not in unknown and score*2 != total[pid]:
            residual[pid] = str(score - Decimal(total[pid])/2)
            mismatches.append(pid)
    ranks.sort()
    if any(a < b and x < y for (a,x),(b,y) in zip(ranks,ranks[1:])):
        issues.add('rank-order')
    if mismatches:
        issues.add('score')
    if unknown:
        issues.add('unverified')
    return dict(flags=sorted(issues), unranked=unranked, absentRounds=dict(missing), residual=residual, mismatch=mismatches, unchecked=sorted(unknown), rows=len(table))


def series(catalog, summary, reports):
    events = [e for e in catalog if e.get('series') == SERIES]
    groups = [g for y in summary['years'] for s in y['stations'] for g in s['groups']]
    ids = {g['tournamentID'] for g in groups}
    if len(ids) != len(groups) or ids != {e['tournamentID'] for e in events if e['detailStatus']=='published'}:
        raise ValueError('Duplicate TNR or inconsistent master projections')
    known = defaultdict(list)
    for g in groups:
        year = int(g['year'])
        tid = g['tournamentID']
        e = read(DB / f'data/generated/chess-results-event-details/tnr{tid}.json')
        if str(e['tournamentID']) != tid:
            raise ValueError('Mismatched event key')
        station = label(year, g['station'])
        if '总决赛' in e['sourceName']:
            station = '儋州总决赛' if '儋州' in e['sourceName'] else '总决赛'
        elif '杭州赛区' in e['sourceName']:
            station = '杭州赛区'
        g['auditStation'] = station
        g['sourceTitle'] = e['sourceName']
        g['titleReview'] = not re.search(r'棋协大师|棋協大師|\bmaster\b',e['sourceName'],re.I)
        if g['titleReview']:
            g['hold'] = 'source-series-mismatch'
        if not g.get('groupLabelPending') and not g['titleReview']:
            known[year, station, g['groupLabel']].append(tid)
        g['checks'] = score_audit(e)
        g['gate'] = reports[tid]['resultsStatus']
        g['pgnCounts'] = reports[tid]['counts']
    missing = []
    for e in events:
        if e['detailStatus']=='published':
            continue
        year = int(e['year'])
        station = label(year, e.get('station'))
        same = known.get((year, station, e.get('groupLabel')), [])
        missing.append(dict(key=e['id'], year=year, station=station, group=e.get('groupLabel'),
                            tnr=e.get('tournamentID'), possibleMatches=same))
    with (DB/'data/community/master-tournament-groups.csv').open(encoding='utf-8-sig') as f:
        targets = {row['tournament_id'] for row in csv.DictReader(f) if row['tournament_id']}
    annual = {}
    for year in range(2022,2027):
        rows = [g for g in groups if int(g['year'])==year]
        published = len(rows)
        rows = [g for g in rows if not g['titleReview']]
        annual[year] = dict(sites=counts(g['auditStation'] for g in rows), published=published, groups=len(rows),
                            checked=sum(not g['checks']['flags'] and not g.get('groupLabelPending') and g['gate']=='results-complete' for g in rows),
                            played=sum(g['playedGames'] for g in rows), playable=sum(g['playableMatchedPairings'] for g in rows), pendingLabels=sum(bool(g.get('groupLabelPending')) for g in rows),
                            coverage=counts(g['pgnStatus'] for g in rows),
                            gaps=sum(m['year']==year for m in missing))
    return dict(annual=annual, plan26Missing=sorted({s+'站' for s in PLAN26}-set(annual[2026]['sites'])),
                duplicateLabels=[v for v in known.values() if len(v)>1], targets=len(targets),
                targetsWithoutResults=sorted(targets-ids-{'1214030'}), mirrors={'1214030':'1214031'}, missing=missing, groups=groups)


def normal(s):
    return re.sub(r'[\s,，.·-]', '', unicodedata.normalize('NFKC', s or '').casefold())


def identity_flags(records):
    issues = set()
    for key in ('sex','birthYear','fideID'):
        if len({r[key] for r in records if r.get(key)}) > 1:
            issues.add(key)
    events = defaultdict(set)
    dates = defaultdict(set)
    for r in records:
        events[r['tnr']].add(r['number'])
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', r.get('date') or '') and r.get('station'):
            dates[r['date']].add(r['station'])
    if any(len(v)>1 for v in events.values()):
        issues.add('distinct-roster-slots')
    if any(len(v)>1 for v in dates.values()):
        issues.add('same-date-different-stations')
    return sorted(issues)


def identities(groups, presentation):
    from_master = {g['tournamentID']:g for g in groups}
    registry = {p['fideID']:p for p in read(DATA/'registry/players.json')}
    people = [p for f in sorted((DATA/'registry/domestic/shards').glob('*.json')) for p in read(f)]
    if Counter(p['domesticID'] for p in people) != Counter(p['domesticID'] for p in read(DATA/'registry/domestic/players.json')):
        raise ValueError('Missing or inconsistent domestic shards')
    slots = defaultdict(list)
    derived = defaultdict(set)
    explicit = defaultdict(list)
    blocked = defaultdict(list)
    event_names = defaultdict(set)
    for file in sorted((DATA/'index/event-details').glob('tnr*.json')):
        e = read(file)
        for field in ('players','standings'):
            for row in e.get(field, []):
                if row.get('fideID') and row.get('playerNo'):
                    derived[file.stem[3:], str(row['playerNo'])].add(str(row['fideID']))
    seen = set()
    owners = defaultdict(set)
    names = defaultdict(set)
    for p in people:
        for s in p['sightings']:
            if not s['sightingID'] or s['sightingID'] in seen:
                raise ValueError('Duplicate or empty sighting ID')
            seen.add(s['sightingID'])
            key = (s['eventID'].split('tnr')[-1], str(s['playerNo']))
            owners[key].add(p['domesticID'])
            names[normal(s.get('chineseName') or s.get('playerName'))].add(p['domesticID'])
    for file in sorted((DB/'data/generated/chess-results-event-details').glob('tnr*.json')):
        e = read(file)
        tid = str(e['tournamentID'])
        local = defaultdict(list)
        for field in ('players','standings'):
            for row in e.get(field, []):
                key = (tid,str(row.get('playerNo')))
                if row.get('playerNo'):
                    local[key].append((field,row))
                if key in owners:
                    slots[key].append((field,row))
        if tid in {'1214030','1213358','1084865','1002737'} or from_master.get(tid,{}).get('titleReview'):
            continue
        for key, rows in local.items():
            ids = {str(r['fideID']) for _,r in rows if r.get('fideID')}
            if len(ids)>1 or len(owners.get(key,()))>1:
                for fid in ids:
                    blocked[fid].append(dict(tnr=tid,number=key[1],reason='ambiguous-slot'))
                continue
            fid = str(rows[0][1].get('fideID') or '')
            if fid not in registry or len(rows)!=2 or {x for x,_ in rows}!={'players','standings'}:
                continue
            reg = registry[fid]
            aliases = {normal(reg.get(k)) for k in ('name','chineseName','displayName')} - {''}
            if not all(str(r.get('fideID'))==fid and aliases.intersection({normal(r.get('name')),normal(r.get('chineseName'))}) for _,r in rows):
                blocked[fid].append(dict(tnr=tid,number=key[1],reason='name-review'))
                continue
            explicit[fid].append(dict(tnr=tid,number=key[1],station=from_master.get(tid,{}).get('auditStation'),date=e.get('dateBegin')))
            for alias in aliases:
                event_names[alias].add(fid)
    members = {}
    for group in presentation:
        for member in group['members']:
            if member in members:
                raise ValueError('Multiple presentation groups for one entity')
            members[member] = group['groupID']
    evidence = defaultdict(list)
    club_keys = defaultdict(list)
    reasons = Counter()
    for p in people:
        for s in p['sightings']:
            tid, num = s['eventID'].split('tnr')[-1], str(s['playerNo'])
            rows = slots.get((tid,num), [])
            fids = {str(r['fideID']) for _,r in rows if r.get('fideID')}
            fid = next(iter(fids)) if len(fids)==1 else None
            source = from_master.get(tid,{})
            entry = dict(id=p['domesticID'], sighting=s['sightingID'], tnr=tid, number=num,
                         station=source.get('auditStation'), date=s.get('eventDate'),
                         sex=s.get('sex') or p.get('sex'), birthYear=s.get('birthYear'), fideID=fid)
            evidence[members.get(p['domesticID'],p['domesticID'])].append(entry)
            projected = sorted(derived.get((tid,num),set()))
            entry['displayIDs'] = projected
            if source.get('titleReview'):
                reason = 'series-mismatch'
            elif len(fids)>1 or len(owners[tid,num])>1:
                reason = 'ambiguous-slot'
            elif not fid:
                reason = 'no-id' if rows else 'no-slot'
            elif fid not in registry:
                reason = 'outside-registry'
            else:
                reg = registry[fid]
                aliases = {normal(reg.get(k)) for k in ('name','chineseName','displayName')} - {''}
                observed = {normal(s.get(k)) for k in ('playerName','chineseName')} - {''}
                if any(not ({normal(r.get('name')),normal(r.get('chineseName'))} & observed) for _,r in rows):
                    reason = 'source-name-review'
                elif not observed & aliases:
                    reason = 'registry-name-review'
                elif entry['sex'] and reg.get('sex') and entry['sex'] != reg['sex']:
                    reason = 'sex-review'
                elif len(rows)!=2 or {k for k,_ in rows}!={'players','standings'} or any(str(r.get('fideID'))!=fid for _,r in rows):
                    reason = 'single-source'
                else:
                    reason = 'consistent'
            entry['basis'] = reason
            if reason == 'no-id' and source and len(rows)==2 and {k for k,_ in rows}=={'players','standings'}:
                name = normal(s.get('chineseName') or s.get('playerName'))
                club = normal(rows[0][1].get('club'))
                if (re.fullmatch(r'[一-鿿]{2,6}',name) and len(club)>=5 and entry['sex'] in ('M','F')
                    and all(normal(r.get('club'))==club and name in {normal(r.get('name')),normal(r.get('chineseName'))} for _,r in rows)):
                    club_keys[name,club,entry['sex']].append(entry)
            reasons[reason]+=1
    conflicts = {}
    for g in presentation:
        gid = g['groupID']
        rows = evidence[gid]
        if set(g['members']) != {r['id'] for r in rows}:
            raise ValueError('Unresolved presentation member')
        flags = identity_flags(rows + ([dict(tnr='registry', number='0', fideID=g['canonicalFideID'])] if g.get('canonicalFideID') else []))
        if flags or any(r['basis']=='ambiguous-slot' for r in rows):
            conflicts[gid] = flags or ['ambiguous-slot']
    links = {}
    for fid, rows in explicit.items():
        if len({r['tnr'] for r in rows})<2:
            continue
        flags = identity_flags(rows)
        if flags:
            blocked[fid].append(dict(flags=flags,rows=rows))
        if fid in blocked:
            continue
        links[fid] = rows
    display_only = sum(bool(r['displayIDs']) and not r['fideID'] for rows in evidence.values() for r in rows)
    group_evidence = {}
    for group in presentation:
        gid = group['groupID']
        member_rows = evidence[gid]
        fid = group.get('canonicalFideID')
        projected = {f for r in member_rows for f in r['displayIDs']}
        if len(projected | ({fid} if fid else set())) > 1:
            conflicts.setdefault(gid,[]).append('display-id-review')
        if any(r['basis']=='series-mismatch' for r in member_rows):
            conflicts.setdefault(gid,[]).append('series-mismatch')
        group_evidence[gid] = dict(target=fid, members=group['members'],
            status='hold' if gid in conflicts else 'display-only')

    review_only = []
    for (name,_,_), rows in club_keys.items():
        if len({r['tnr'] for r in rows}) < 2 or identity_flags(rows):
            continue
        if len(event_names[name])>1 or len({f for r in rows for f in r['displayIDs']})>1:
            continue
        if any(members.get(r['id']) in conflicts for r in rows):
            continue
        if len({members.get(r['id'],r['id']) for r in rows})>1:
            review_only.append(sorted(r['sighting'] for r in rows))
    return dict(entities=len(people), sightings=sum(reasons.values()), sharedNames=sum(len(v)>1 for k,v in names.items() if k),
                basis=dict(reasons), presentation=len(presentation), conflicts=conflicts,
                sourceCrossEventEvidence=links, sourceHolds=dict(blocked), displayOnlySightings=display_only,
                ambiguousSourceNames=sum(len(x)>1 for x in event_names.values()),
                reviewOnly=review_only, presentationEvidence=group_evidence, evidence=evidence)



# Historical exceptions are scoped to the exact player numbers and deltas.
# Standings stay authoritative. Never synthesize a pairing, bye or penalty.
EXCEPTIONS = {
    '1049971': ('17 3 16 14 13 5 15 12 10', 1),
    '1049967': ('41 6 37 33 32 10 29 31 21', 1),
    '759984': ('151 26 186', -1),
    '664058': ('77', -1),
}


def verify_scores(tid, checks):
    ids, delta = EXCEPTIONS.get(tid, ('', 0))
    if set(checks['flags']) - {'score', 'unverified'}:
        raise ValueError(f'Invalid pairing or ranking: {tid}')
    if set(checks['unchecked']) - ({'10'} if tid == '646711' else set()):
        raise ValueError(f'Unverified score: {tid}')
    for pid, value in checks['residual'].items():
        if pid not in ids.split() or Decimal(value) != delta:
            raise ValueError(f'New score discrepancy: {tid}')
        if delta == 1 and checks['absentRounds'].get(pid) != 1:
            raise ValueError(f'Unexpected missing round count: {tid}')


def signature(tid):
    event = read(DB / f'data/generated/chess-results-event-details/tnr{tid}.json')
    return ([(p['rank'],p['playerNo'],p['score']) for p in event['standings']],
            [(r['round'],p['board'],p['white'].get('playerNo'),p['black'].get('playerNo'),p['result'])
             for r in event['rounds'] for p in r['pairings']])


def validate(a):
    if signature('1214030') != signature('1214031'):
        raise ValueError('Shaoxing mirror diverged')
    ids = {g['tournamentID'] for g in a['groups']}
    if ids & {'1214030','1213358','1084865','1002737','1084857','1213323'}:
        raise ValueError('Incorrect master tournament restored')
    if not {'1214031','1213319','1084860','1084864','1213354'} <= ids:
        raise ValueError('Reviewed master group missing')
    if a['duplicateLabels'] or a['plan26Missing']:
        raise ValueError('Duplicate group or missing station')
    for year, minimum in zip(range(2022,2027), (5,54,64,107,118)):
        if a['annual'][year]['groups'] < minimum:
            raise ValueError(f'Master coverage fell in {year}')
    for g in a['groups']:
        tid = g['tournamentID']
        if g['titleReview'] or g.get('groupLabelPending') or g['gate']!='results-complete':
            raise ValueError(f'Unverified master group: {tid}')
        verify_scores(tid,g['checks'])


def run():
    catalog = read(DATA/'index/public-events.json')
    presentation = read(DATA/'registry/domestic/presentation-groups.json')
    report = read(DB/'data/generated/event-completeness-report.json')
    a = series(catalog['events'], read(DATA/'master-series-summary.json'),
               {x['tournamentID']:x for x in report['events']})
    validate(a)
    b = identities(a['groups'],presentation['groups'])
    if b['conflicts'] or not b['sourceCrossEventEvidence']:
        raise ValueError('Review identity conflicts or missing cross-event evidence')
    print('Master groups',len(a['groups']),'historical score reviews',
          sum(bool(g['checks']['flags']) for g in a['groups']),
          'cross-event FIDE IDs',len(b['sourceCrossEventEvidence']))
    return a,b


if __name__ == '__main__':
    run()
