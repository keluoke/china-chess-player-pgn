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
    pairings = {}
    groups = []
    seen = set()
    for g in report["groups"]:
        tid = g["tournamentID"]
        detail = read(f"index/event-details/tnr{tid}.json")
        if detail["snapshotId"] != snapshot or str(detail["tournamentID"]) != tid:
            raise ValueError("Event belongs to another release")
        pairings[tid] = [[[integer((p.get("white") or {}).get("playerNo")),
                           integer((p.get("black") or {}).get("playerNo")),
                           p["result"],p.get("board") or "—"] for p in r["pairings"]]
                         for r in detail["rounds"]]
        if len(pairings[tid]) != g["rounds"]:
            raise ValueError("Invalid round count")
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
    publish(folder, home, groups, players, events, history, pairings)


def slot(text, size):
    value = 0
    for c in text:
        value = (value * 31 + ord(c)) % size
    return value


def publish(folder, home, groups, players, events, history, pairings):
    from collections import Counter, defaultdict
    import hashlib
    refs = {}
    def save(name, data):
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        digest = hashlib.sha256(raw).hexdigest()[:32]
        (folder / "v" / (digest + ".json")).write_bytes(raw)
        refs[name] = [digest,len(raw)]
    (folder / "v").mkdir(exist_ok=True)
    counts = Counter(v[0] for v in players.values())
    rows = defaultdict(list)
    for g, meta in zip(groups, home["groups"]):
        meta["top"] = [[players[p[3]][0],p[2]] for p in g["p"] if 0 < p[1] <= 3]
        for p in g["p"]:
            rows[p[3]].append([g["t"],p])
        save("g"+g["t"], [pairings[g["t"]], [[p, *players[p[3]][:2]] for p in g["p"]]])
    details = defaultdict(dict)
    records = []
    event_map = {str(e[0]):e for e in events}
    def order(key):
        p = players[key]
        return (len(p) <= 2, -len(rows[key]), -p[2][-1][1] if len(p)>2 else 0)
    # Object.values enumerates FIDE IDs numerically before non-index identities.
    ids = sorted(players, key=lambda k: int(k) if k.isdigit() else 10**14)
    for key in sorted(ids, key=order):
        fields = players[key]
        raw, alias = fields[:2]
        fide = len(fields)>2
        games = history.get(key, [])
        details[slot(key,128)][key] = [fields, counts[raw], rows[key], games,
                                      [event_map[str(r[0])] for r in games]]
        item = [key,raw,fields[2][-1][1] if fide else None,fields[3] if fide else "",
                counts[raw], [r[0] for r in rows[key]], sorted({str(r[1])[:4] for r in games})]
        records.append((item,alias))
    for n, data in details.items():
        save("p"+str(n),data)
    from search_index import publish_search
    publish_search(save, slot, records, events, groups)
    save("home",home)
    save("index",refs.copy())
    manifest = dict(snapshot=home["snapshot"],home=refs["home"],index=refs["index"])
    (folder/"manifest.json").write_text(json.dumps(manifest,separators=(",",":")))
    print("Archive files",len(refs),"players",len(players))


if __name__ == "__main__":
    build(Path(sys.argv[1]))
