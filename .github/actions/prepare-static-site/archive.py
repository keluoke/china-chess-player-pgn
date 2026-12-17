"""Package a snapshot-pinned search directory from public rows. No network."""
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".github/maintenance"))
import quality
from pypinyin import lazy_pinyin

D = ROOT / "docs/data"


def read(path):
    return json.loads((D / path).read_bytes())


def integer(value):
    return int(value) if str(value).isdigit() else 0


def build(out):
    snapshot = read("snapshot.json")["snapshotId"]
    catalog = read("index/public-events.json")
    summary = read("master-series-summary.json")
    if {snapshot, summary["snapshotId"], catalog["snapshotId"]} != {snapshot}:
        raise ValueError("Mixed archive snapshots")
    report, evidence = quality.run()
    owners = {(r["tnr"], r["number"]): fid
              for fid, rows in evidence["sourceCrossEventEvidence"].items() for r in rows}
    registry = read("registry/players.json")
    ratings = {}
    for file in sorted((ROOT / "data/generated/rating-observations").glob("????-??.csv")):
        with file.open(encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                ratings.setdefault(row["fide_id"], []).append(
                    [file.stem, *[integer(row.get(k)) for k in ("standard","rapid","blitz")]])
    month = read("registry/manifest.json")["listDate"][:7]
    players = {}
    for person in registry:
        fid = person["fideID"]
        if not re.fullmatch(r"\d+",fid):
            raise ValueError("Invalid FIDE ID")
        current = [integer(person.get(k)) for k in ("standard","rapid","blitz")]
        history = [r for r in ratings.get(fid,[]) if r[0] < month] + [[month,*current]]
        players[fid] = [person["displayName"], " ".join(person.get("aliases") or []),
                        history, person.get("federation"), person.get("title")]

    domestic = {}
    for file in sorted((D / "registry/domestic/shards").glob("*.json")):
        for row in read(file):
            for item in row["sightings"]:
                tid = item["eventID"].split("tnr")[-1]
                domestic.setdefault((tid,str(item["playerNo"])), []).append(row)
    groups = []
    seen = set()
    for g in report["groups"]:
        tid = g["tournamentID"]
        detail = read(f"index/event-details/tnr{tid}.json")
        if detail["snapshotId"] != snapshot or str(detail["tournamentID"]) != tid:
            raise ValueError("Event belongs to another release")
        rows = []
        for p in detail["standings"]:
            number = str(p["playerNo"])
            key = (tid,number)
            fid = owners.get(key)
            if fid and str(p.get("fideID")) == fid and fid in players:
                ident = fid
            else:
                ident = f"r{tid}-{number}"
                matches = domestic.get(key, [])
                person = matches[0] if len(matches)==1 else {}
                if person:
                    seen.add(person["domesticID"])
                name = p.get("chineseName") or p.get("name") or "未列姓名"
                players[ident] = [name, person.get("pinyin") or p.get("name") or ""]
            rows.append([integer(number),integer(p.get("rank")),float(str(p["score"]).replace(",",".")),ident])
        if len(rows)!=len(set(p[0] for p in rows)) or not rows:
            raise ValueError("Duplicate or missing roster slots")
        groups.append(dict(t=tid,y=int(g["year"]),s=g["station"],g=g["groupLabel"],
                           d=g["date"] or str(g["year"]),p=rows,rounds=g["rounds"],
                           games=g["playedGames"],replay=g["playableMatchedPairings"]))
    for p in read("registry/domestic/players.json"):
        if p["domesticID"] not in seen and not p.get("fideID"):
            players[p["domesticID"]] = [p["displayName"],p.get("pinyin","")]

    for key, fields in players.items():
        if not re.fullmatch(r"(?:[0-9]+|r[0-9]+-[0-9]+|domestic-[0-9a-f]+)",key):
            raise ValueError("Unexpected identity key")
        fields[1] = (fields[1] or "") + " " + "".join(lazy_pinyin(fields[0]))
    events = [[e.get("tournamentID") or e["id"],e["displayName"],e.get("date") or e.get("year"),e.get("groupLabel")]
              for e in catalog["events"] if e["series"] != quality.SERIES and e.get("tournamentID") != "1214030"]
    other = {str(row[0]) for row in events}
    history = {}
    for path in sorted((D / "index/player-participation/buckets").glob("*.json")):
        bucket = read(path)
        if bucket["snapshotId"] != snapshot:
            raise ValueError("Participation snapshot mismatch")
        for fid, records in bucket["players"].items():
            if fid in players:
                history[fid] = [[r["tournamentID"],r["date"],r["rank"]] for r in records
                                if str(r.get("tournamentID")) in other]
    featured = sorted((p for p in registry if integer(p.get("standard")) and not p.get("inactive")
                       and p.get("federation")=="CHN"), key=lambda p:-integer(p["standard"]))[:5]
    featured = {p["fideID"]:players[p["fideID"]] for p in featured}
    home = dict(snapshot=snapshot, month=month, featured=featured,
                groups=[dict(g,p=len(g["p"])) for g in groups])
    folder = out / "archive-data"
    folder.mkdir(exist_ok=True)
    def save(name,payload):
        path = folder / name
        path.write_text(json.dumps(payload,ensure_ascii=False,separators=(",",":")))
        print(name,path.stat().st_size)
    save("home.json", home)
    save("directory.json", dict(snapshot=snapshot,players=players,groups=groups,events=events,history=history))
    for page, module in (("index","app"), ("master-series","master-series")):
        path = out / (page+".html")
        html = path.read_text()
        # Keep existing detail, PGN, search and report URLs intact.
        tag = re.search(r'<script type="module" src="((?:\./)?'+module+r'\.js[^"]*)"></script>',html)
        if not tag:
            raise ValueError("Missing legacy entrypoint")
        guard = """<style>.archive-loading body{visibility:hidden}</style><script>
        if ([...new URLSearchParams(location.search).keys()].some(k=>!/^utm_|^(gclid|fbclid)$/.test(k)) || (location.hash && !/^#(?:home|master|find|station|group|player)(?:[/]|$)/.test(location.hash))) {

        } else {
          document.documentElement.classList.add('archive-loading');
        }</script>"""
        loader = """<script>
        const entry=document.createElement('script');
        if(document.documentElement.classList.contains('archive-loading')){
          entry.src='./archive.js?v=3a1';
          entry.onerror=()=>location.replace('?classic=1');
        }else{entry.type='module';entry.src='%s'}
        document.body.append(entry);</script>""" % tag.group(1)
        path.write_text(html.replace("</head>",guard+"</head>").replace(tag.group(0),loader))

if __name__ == "__main__":
    build(Path(sys.argv[1]))
