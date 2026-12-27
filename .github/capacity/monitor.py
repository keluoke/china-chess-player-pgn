"""Read-only ChessDB capacity checks. Public logs carry alert codes, never raw traffic or keys."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import statistics
import sys
import time
from urllib.request import Request, urlopen

ACCOUNT = os.environ.get("CLOUDFLARE_ACCOUNT_ID","")
API = "https://api.cloudflare.com/client/v4"
PROJECT = "china-chess-player-pgn"
SITE = "https://db.chessdiff.com/data/"
PREFIXES = {"site":"data/site/v1/sha256/", "player":"data/pgn/objects/sha256/",
            "event":"events/chess-results/objects/sha256/"}
MIB = 1024**2
UTC = timezone.utc


def read(url, token=None, query=None):
    headers = {"User-Agent":"ChessDB-capacity/1"}
    if token:
        headers["Authorization"] = "Bearer "+token
    if query:
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        try:
            request = Request(url, data=json.dumps({"query":query}).encode() if query else None,
                              headers=headers)
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except (OSError,ValueError):
            if attempt==2:
                raise
            time.sleep(2**attempt)


def stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def pages(now, token):
    project = read(f"{API}/accounts/{ACCOUNT}/pages/projects/{PROJECT}",token)["result"]
    script = project["production_script_name"]
    if not project["uses_functions"] or not re.fullmatch(r"pages-worker--[0-9]+-production",script):
        raise ValueError("No production script")
    end = (now-timedelta(minutes=5)).replace(second=0,microsecond=0)
    midnight = end.replace(hour=0,minute=0)
    def group(alias,start,stop,dimensions=""):
        return (alias+':pagesFunctionsInvocationsAdaptiveGroups(limit:8,filter:{scriptName:"'+script+
                '",datetime_geq:"'+stamp(start)+'",datetime_lt:"'+stamp(stop)+'"}){'+dimensions+
                ' sum{requests errors}}')
    groups = [group("hour",end-timedelta(hours=1),end),
              group("rolling",end-timedelta(days=1),end),
              group("week",midnight-timedelta(days=7),midnight,"dimensions{date}")]
    if midnight < end:
        groups.append(group("today",midnight,end))
    query = '{viewer{accounts(filter:{accountTag:"'+ACCOUNT+'"}){'+' '.join(groups)+'}}}'
    result = read(API+"/graphql",token,query)
    if result.get("errors"):
        raise RuntimeError("Analytics unavailable")
    account, = result["data"]["viewer"]["accounts"]
    if not account["week"] and not account["rolling"]:
        raise ValueError("Empty analytics")
    def count(key,metric="requests"):
        return sum(row["sum"][metric] for row in account[key])
    return {"through":stamp(end),"hour":count("hour"),"errors":count("hour","errors"),
            "today":count("today") if midnight<end else 0,"rolling":count("rolling"),
            "median":statistics.median([r["sum"]["requests"] for r in account["week"]]) if account["week"] else 0}


def read_text(url):
    request = Request(url, headers={"User-Agent": "ChessDB-capacity/1"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                return response.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def account_usage(now, token):
    end = now - timedelta(minutes=5)
    end = end.replace(minute=end.minute // 5 * 5, second=0, microsecond=0)
    midnight = end.replace(hour=0, minute=0)
    start = end - timedelta(hours=4)
    queries = []
    for alias, dataset in (("pages", "pagesFunctionsInvocationsAdaptiveGroups"),
                           ("workers", "workersInvocationsAdaptive")):
        for suffix, lower, dimensions in (("Bins", start, "dimensions{datetimeFiveMinutes}"),
                                          ("Day", midnight, "")):
            if lower == end:
                continue
            limit = 100
            if alias == "workers":
                if suffix == "Bins":
                    dimensions = "dimensions{datetimeFiveMinutes scriptName}"
                    limit = 1000
                else:
                    dimensions = "dimensions{scriptName}"
            queries.append(
                f'{alias}{suffix}:{dataset}(limit:{limit},filter:{{datetime_geq:"{stamp(lower)}",'
                f'datetime_lt:"{stamp(end)}"}}){{{dimensions} sum{{requests}}}}')
    query = '{viewer{accounts(filter:{accountTag:"' + ACCOUNT + '"}){' + ' '.join(queries) + '}}}'
    response = read(API + "/graphql", token, query)
    if response.get("errors"):
        raise RuntimeError("Account analytics unavailable")
    account, = response["data"]["viewer"]["accounts"]
    bins = {}
    pages_overlap = False
    for row in account["pagesBins"]:
        key = row["dimensions"]["datetimeFiveMinutes"]
        bins[key] = bins.get(key, 0) + row["sum"]["requests"]
    for row in account["workersBins"]:
        dims = row.get("dimensions") or {}
        if dims.get("scriptName", "").startswith("pages-worker--"):
            pages_overlap = True
            continue
        key = dims["datetimeFiveMinutes"]
        bins[key] = bins.get(key, 0) + row["sum"]["requests"]
    windows = [bins.get(stamp(start + timedelta(minutes=5 * n)), 0) for n in range(48)]
    today = sum(row["sum"]["requests"] for row in account.get("pagesDay", []))
    for row in account.get("workersDay", []):
        dims = row.get("dimensions") or {}
        if dims.get("scriptName", "").startswith("pages-worker--"):
            pages_overlap = True
            continue
        today += row["sum"]["requests"]
    rate = sum(windows[-24:]) / 120
    minutes_left = max(0, (100000 - today) / rate) if rate else None
    reset = midnight + timedelta(days=1)
    eta = end + timedelta(minutes=minutes_left) if minutes_left is not None else None
    return {"through": stamp(end), "today": today, "latestHour": sum(windows[-12:]),
            "limitWithinTwoHours": bool(eta and eta < reset and minutes_left <= 120),
            "peakHour": max(sum(windows[n:n+12]) for n in range(37)),
            "projectedLimitAt": stamp(eta) if eta and eta < reset else None,
            "pagesOverlapExcluded": pages_overlap}


SEO_SHARD_PATTERNS = {
    "zh": re.compile(r"^https://db\.chessdiff\.com/players/fide-[0-9]+$"),
    "en": re.compile(r"^https://db\.chessdiff\.com/players/en/fide-[0-9]+$"),
    "events-zh": re.compile(r"^https://db\.chessdiff\.com/events/(?:(?:archive-|ev-)[A-Za-z0-9_-]+|[0-9]+)$"),
    "events-en": re.compile(r"^https://db\.chessdiff\.com/events/en/(?:(?:archive-|ev-)[A-Za-z0-9_-]+|[0-9]+)$"),
}
SEO_SHARD_WARN = 16000
SEO_SHARD_CRITICAL = 19000


def seo_shards():
    index_xml = read_text("https://db.chessdiff.com/sitemap.xml")
    locs = re.findall(r"<loc>(https://db\.chessdiff\.com/sitemap-(?:players|events)-(?:zh|en)-\d+\.xml)</loc>", index_xml)
    seen = {key: set() for key in SEO_SHARD_PATTERNS}
    for loc in locs:
        body = read_text(loc)
        for url in re.findall(r"<loc>([^<]+)</loc>", body):
            for shard, pattern in SEO_SHARD_PATTERNS.items():
                if pattern.fullmatch(url):
                    seen[shard].add(url)
                    break
    counts = {key: len(urls) for key, urls in seen.items()}
    if not all(count > 0 for count in counts.values()):
        raise ValueError("Incomplete SEO shard sitemaps")
    return counts


def evaluate_seo_shards(shards):
    alerts = []
    for shard, count in shards.items():
        if count >= SEO_SHARD_CRITICAL:
            alerts.append(f"critical-seo-shard-{shard}")
        elif count >= SEO_SHARD_WARN:
            alerts.append(f"warning-seo-shard-{shard}")
    return alerts


def service_health():
    # Both paths require dynamic execution. A static fallback must fail the probe.
    channel = read("https://chessdiff.com/api/live/channel")
    if not isinstance(channel.get("events"), list) or "current" not in channel:
        raise ValueError("Invalid live channel")
    detail = Request("https://db.chessdiff.com/data/index/event-details/tnr1458883.json",
                      headers={"User-Agent": "ChessDB-capacity/1", "Cache-Control": "no-cache"})
    with urlopen(detail, timeout=15) as response:
        if response.status != 200 or not response.headers.get("X-ChessDB-Snapshot"):
            raise ValueError("Invalid dynamic event detail")


def live_keys(sid):
    def get(name):
        obj=read(SITE+name)
        if obj["snapshotId"] != sid:
            raise ValueError("Mixed snapshot")
        return obj
    expected = {key:set() for key in PREFIXES}
    with ThreadPoolExecutor(5) as pool:
        for part in pool.map(get,[f"site-objects/{n}.json" for n in range(32)]):
            for digest,_,_ in part["assets"].values():
                if not re.fullmatch(r"[0-9a-f]{64}",digest):
                    raise ValueError("Invalid site object")
                expected["site"].add(PREFIXES["site"]+digest[:2]+"/"+digest+".bin")
        for kind in ("player","event"):
            receipt=get(f"index/{kind}-pgn-r2-receipt.json")
            expected[kind]={row["key"] for row in receipt[kind+"Objects"]}
    if not all(expected.values()):
        raise ValueError("Empty manifest")
    return expected


def inventory(client, prefix, active, now):
    sizes={"bytes":0,"objects":0,"history":0,"historyObjects":0,"added24h":0,"added7d":0}
    missing=set(active)
    for part in client.get_paginator("list_objects_v2").paginate(Bucket="chess-data",Prefix=prefix):
        for row in part.get("Contents",[]):
            size=row["Size"]
            sizes["bytes"]+=size
            sizes["objects"]+=1
            if row["Key"] not in active:
                sizes["history"]+=size
                sizes["historyObjects"]+=1
            missing.discard(row["Key"])
            age=now-row["LastModified"]
            if age<timedelta(days=1): sizes["added24h"]+=size
            if age<timedelta(days=7): sizes["added7d"]+=size
    sizes["missing"]=len(missing)
    return sizes


def storage(now):
    import boto3
    if os.environ["R2_BUCKET"]!="chess-data":
        raise ValueError("Wrong bucket")
    client=boto3.client("s3",endpoint_url=os.environ["R2_ENDPOINT"],region_name="auto",
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
    sid=read(SITE+"snapshot.json")["snapshotId"]
    active=live_keys(sid)
    result={k:inventory(client,prefix,active[k],now) for k,prefix in PREFIXES.items()}
    if read(SITE+"snapshot.json")["snapshotId"]!=sid:
        raise ValueError("Snapshot switched")
    return result


def evaluate(traffic, usage, previous=None):
    alerts=[]
    def threshold(name,value,warn,critical):
        if value>=critical: alerts.append("critical-"+name)
        elif value>=warn: alerts.append("warning-"+name)
    if traffic is not None:
        threshold("functions-day",traffic["today"],70000,90000)
        threshold("functions-24h",traffic["rolling"],70000,90000)
        threshold("functions-hour",traffic["hour"],10000,25000)
        if traffic["median"]>0 and traffic["rolling"]>=20000:
            threshold("functions-surge",traffic["rolling"]/traffic["median"],3,6)
        if traffic["errors"]>=10:
            threshold("functions-errors",traffic["errors"]/max(traffic["hour"],1),0.01,0.05)
    if usage is not None:
        for name,values in usage.items():
            if values["missing"]: alerts.append("critical-missing-"+name)
        def total(rows,key):
            return sum(row[key] for row in rows.values())
        threshold("r2-history",total(usage,"history"),1024*MIB,2048*MIB)
        threshold("r2-new-24h",total(usage,"added24h"),256*MIB,512*MIB)
        threshold("r2-new-7d",total(usage,"added7d"),1024*MIB,2048*MIB)
        if previous:
            threshold("r2-history-growth",total(usage,"history")-total(previous,"history"),128*MIB,256*MIB)
    return alerts


def transitions(current, prior):
    # Don't report a recovery for metrics that could not be read.
    still_unknown = set()
    for code in prior:
        group = ("account-quota" if "-account-quota-" in code else
                 "seo-shards" if "-seo-shard-" in code else
                 "functions" if "-functions-" in code else "r2")
        if not code.startswith("unknown-") and "unknown-"+group in current:
            still_unknown.add(code)
    active = set(current) | still_unknown
    old = set(prior)
    def changed(level,previous):
        return sorted(c for c in active-old if c.startswith(level+"-")
                      and previous+c[len(level):] in old)
    up = changed("critical","warning")
    down = changed("warning","critical")
    replaced = {c.split("-",1)[1] for c in up+down}
    return {"active":sorted(active), "new":sorted(active-old-set(up+down)),
            "upgraded":up,"downgraded":down,
            "cleared":sorted(c for c in old-active if c.split("-",1)[1] not in replaced)}


def last_inventory(baseline):
    if baseline.get("groups"):
        return {k:baseline[k] for k in ("at","groups")}
    return baseline.get("lastInventory") or {}


def main():
    now=datetime.now(UTC)
    failures=[]
    def measure(name,call):
        try:
            return call()
        except Exception as exc:
            # Cloud provider exceptions can include URLs and resource identifiers.
            print(f"::error::{name} collection failed ({type(exc).__name__})")
            failures.append("unknown-"+name)
    traffic=measure("functions",lambda:pages(now,os.environ["CLOUDFLARE_API_TOKEN"]))
    quota=measure("account-quota",lambda:account_usage(now,os.environ["CLOUDFLARE_API_TOKEN"]))
    shards=measure("seo-shards",seo_shards)
    try:
        service_health()
    except (OSError, ValueError, AttributeError):
        failures.append("critical-dynamic-service")
    usage=measure("r2",lambda:storage(now))
    baseline={}
    old=Path("baseline/r2-totals.json")
    if old.exists():
        baseline=json.loads(old.read_text())
    prior=baseline.get("active",[])
    inventory_base=last_inventory(baseline)
    previous=None
    if inventory_base and timedelta(0)<now-datetime.fromisoformat(inventory_base["at"])<timedelta(hours=3):
        previous=inventory_base["groups"]
        if "active" not in baseline:
            prior=evaluate(None,previous)
    if usage:
        print("R2 inventory read; comparison baseline:",bool(previous))
    if traffic:
        print("Production Pages analytics available through",traffic["through"])
    if quota:
        print("Account quota analytics available through", quota["through"], "pagesOverlapExcluded:", quota["pagesOverlapExcluded"])
    if shards:
        print("SEO shard counts checked (4 shards)")
    shard_alerts = evaluate_seo_shards(shards) if shards else []
    quota_alerts = []
    if quota:
        for name, value, warning, critical in (
            ("account-quota-day", quota["today"], 70000, 90000),
            ("account-quota-peak", quota["peakHour"], 10000, 25000),
        ):
            if value >= critical:
                quota_alerts.append("critical-" + name)
            elif value >= warning:
                quota_alerts.append("warning-" + name)
        if quota["limitWithinTwoHours"] and quota["today"] < 90000:
            quota_alerts.append("warning-account-quota-forecast")
    state=transitions(failures+quota_alerts+shard_alerts+evaluate(traffic,usage,previous),prior)
    report={"at":stamp(now),"groups":usage,**state}
    if not usage and inventory_base:
        report["lastInventory"]=inventory_base
    if previous and usage:
        report["changeBytes"]={key:sum(usage[k][key]-previous[k][key] for k in PREFIXES)
                               for key in ("history","bytes")}
        report["since"]=inventory_base["at"]
    Path("r2-totals.json").write_text(json.dumps(report))
    # Fail on new alerts for Actions notifications. Preserve active warnings on later runs.
    for code in state["active"]:
        level="error" if code in state["new"]+state["upgraded"] or code in failures else "warning"
        print(f"::{level}::{code}")
    print("CAPACITY_STATE",json.dumps(state))
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as output:
        print("ChessDB capacity — "+stamp(now),file=output)
        if usage:
            for group,values in usage.items():
                live=values["bytes"]-values["history"]
                print(f"- {group}: live {live}, historical {values['history']}, added 24h {values['added24h']}, 7d {values['added7d']} bytes",file=output)
            print("Historical bytes include protected versions. See the weekly R2 retention audit for recoverable bytes.",file=output)
        for kind,codes in state.items():
            print(f"- {kind} — {', '.join(codes) or 'none'}",file=output)
    return int(bool(failures or state["new"] or state["upgraded"]))


if __name__=="__main__":
    sys.exit(main())
