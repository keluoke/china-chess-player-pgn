"""Offline snapshot checks plus public deployment and collector freshness."""
import csv
import datetime as dt
import json
import os
from pathlib import Path
import urllib.request
import urllib.error


def audit(now, heartbeat, live):
    def read(path):
        return json.loads((Path("docs/data") / (path + ".json")).read_bytes())

    issues = []
    registry = read("registry/manifest")
    people = read("registry/players")
    names = {p["fideID"]: p.get("chineseName") for p in people}
    with open("data/community/name-corrections.csv", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            if names.get(row["fide_id"]) != row["correct_chinese_name"]:
                issues.append("name correction " + row["fide_id"])
    month = now.date().replace(day=1)
    previous = (month - dt.timedelta(days=1)).replace(day=1)
    if registry["listDate"] < str(month if now.day >= 5 else previous):
        issues.append("FIDE stale")
    shards = {s["month"] for s in read("bulk/lichess-broadcast/manifest")["shards"]}
    end = previous if now.day >= 7 else (previous - dt.timedelta(days=1)).replace(day=1)
    while str(end)[:7] >= "2020-01":
        if str(end)[:7] not in shards:
            issues.append("broadcast missing " + str(end)[:7])
        end = (end - dt.timedelta(days=1)).replace(day=1)
    totals = read("master-series-summary")["totals"]
    events = read("index/public-events")
    master = [e for e in events["events"] if e["series"] == "chess-association-master"]
    missing = [e for e in master if e["detailStatus"] != "published"]
    metrics = read("public-metrics")
    if len(names) != len(people) or len(names) < 12297 or len(names) != metrics["totals"]["players"]:
        issues.append("registry regression")
    # Count the Nanning aliases once and retain one PGN-bearing Shaoxing edition.
    published = [e for e in master if e["detailStatus"] == "published"]
    tids = {e.get("tournamentID") for e in published}
    if (totals["stations"] < 69 or totals["groups"] < 348 or
            len(published) != totals["groups"] or len(tids) != len(published) or
            tids & {"1213358", "1084865", "1002737", "1214030"} or
            not {"1084860", "1084864", "1213319", "1213354", "1214031"} <= tids or
            any(not e.get("groupLabel") for e in published)):
        issues.append("master regression")
    snapshot = read("snapshot")["snapshotId"]
    if {events["snapshotId"], metrics["snapshotId"], live} != {snapshot}:
        issues.append("snapshot mismatch")
    if not heartbeat or not 0 <= now.timestamp()-int(heartbeat) <= 86400:
        issues.append("collector heartbeat missing or stale")
    return dict(snapshot=snapshot, players=len(names), listDate=registry["listDate"],
                groups=totals["groups"], missing=len(missing), needsSource=sum(not e.get("tournamentID") for e in missing),
                issues=issues)


if __name__ == "__main__":
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    request = urllib.request.Request("https://db.chessdiff.com/data/snapshot.json",
                                     headers={"User-Agent": "ChessDB/MaintenanceAudit"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            live = json.load(response)["snapshotId"]
    except urllib.error.HTTPError as error:
        if error.code != 403:
            raise
        observed, _, live = os.getenv("VERIFIED_SNAPSHOT", "").partition("/")
        if not observed or not 0 <= now.timestamp() - int(observed) < 25200:
            raise
        print("::warning::HTTP 403 from runner. Comparing independent Mac production observation", observed)
    result = audit(now, os.getenv("HEARTBEAT"), live)
    print(json.dumps(result))
    raise SystemExit(bool(result["issues"]))
