"""Read-only R2 retention audit. No writes to the bucket or source repository."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import httpx

REPO = "keluoke/china-chess-player-pgn"
PROJECT = "china-chess-player-pgn"
ACCOUNT = "80b22ae648eae984f0c2678f0812cf7d"
API = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
PAGES = f"/pages/projects/{PROJECT}"
BUCKET = "chess-data"
OBJECTS = f"/r2/buckets/{BUCKET}/objects"
PREFIXES = {"player":"data/pgn/objects/sha256/", "event":"events/chess-results/objects/sha256/",
            "site":"data/site/v1/sha256/"}
LIVE = "https://db.chessdiff.com"
MANIFESTS = ["docs/data/index/player-pgn-r2-receipt.json", "docs/data/index/event-pgn-r2-receipt.json",
             "docs/data/index/event-pgn-objects.json", "docs/data/index/catalog-pgn-packages.json",
             "data/generated/r2-object-receipts/events--chess-results.json"]
HASH = re.compile(r"[0-9a-f]{64}")
GRACE = timedelta(days=30)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return sha(json.dumps(value,sort_keys=True,separators=(",",":")).encode())


def key_for(group, digest):
    require(HASH.fullmatch(digest), "Invalid digest")
    return PREFIXES[group]+digest[:2]+"/"+digest+(".bin" if group=="site" else ".pgn")


class Cloud:
    def __init__(self):
        self.client = httpx.Client(timeout=45)
        self.headers = {"Authorization":"Bearer "+os.environ["CLOUDFLARE_API_TOKEN"]}

    def read(self, path, **params):
        internal = path.startswith("/")
        for n in range(4):
            try:
                r=self.client.get(API+path if internal else path,params=params,
                                  headers=self.headers if internal else {})
                r.raise_for_status()
                data=r.json()
                if internal:
                    require(data["success"],"Cloud API response unsuccessful")
                return data
            except (httpx.HTTPError,ValueError):
                if n==3:
                    raise
                time.sleep(2**n)

    def deployments(self):
        def page(num):
            return self.read(PAGES+"/deployments",page=num,per_page=25)
        first=page(1)
        info=first["result_info"]
        rows=list(first["result"])
        with ThreadPoolExecutor(4) as pool:
            for other in pool.map(page,range(2,info["total_pages"]+1)):
                rows.extend(other["result"])
        require(len({r["id"] for r in rows})==len(rows)==info["total_count"]>0,"Incomplete Pages listing")
        require(all(d["latest_stage"]["status"] in ("success","failure","canceled") for d in rows),
                "Deployment in progress")
        live=self.read(PAGES)["result"]["canonical_deployment"]["id"]
        result={r["id"]:[r["created_on"],r["deployment_trigger"]["metadata"]["commit_hash"]]
                for r in rows if r["latest_stage"]["status"]=="success"}
        require(live in result,"Unrecognized canonical deployment")
        return {"live":live,"deployments":result}

    def inventory(self, prefix):
        rows={}
        params={"prefix":prefix,"per_page":1000}
        while True:
            response=self.read(OBJECTS,**params)
            for item in response["result"]:
                k=item["key"]
                require(k.startswith(prefix) and k not in rows,"Unexpected R2 key")
                rows[k]=[item["size"],item["etag"],item["last_modified"][:19]+"Z"]
            info=response.get("result_info",{})
            if not info.get("is_truncated"):
                break
            params["cursor"]=info["cursor"]
        return rows


def s3_inventory():
    # The scheduled workflow uses S3 list only. It never runs the cleanup command.
    import boto3
    require(os.environ["R2_BUCKET"]==BUCKET,"Unexpected bucket")
    client=boto3.client("s3",endpoint_url=os.environ["R2_ENDPOINT"],region_name="auto",
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
    result={}
    for prefix in PREFIXES.values():
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET,Prefix=prefix):
            for item in page.get("Contents",[]):
                result[item["Key"]]=[item["Size"],item["ETag"].strip('"'),
                                     item["LastModified"].strftime("%Y-%m-%dT%H:%M:%SZ")]
    return result


def git(repo,*args,stdin=None):
    return subprocess.check_output(["git","-C",str(repo),*args],input=stdin)


def history(repo, deployments):
    require(git(repo,"rev-parse","--is-shallow-repository").strip()==b"false","Full history required")
    commits=set(git(repo,"rev-list","HEAD").decode().splitlines())
    # Earlier deployments predate the very first content-addressed PGN release.
    relevant={d:s for d,(date,s) in deployments.items() if date[:10]>="2026-08-24"}
    require(set(relevant.values())<=commits,"Deployment outside audited history")
    log=git(repo,"log","--full-history","-m","--format=","--raw","--no-abbrev","HEAD","--",*MANIFESTS)
    blobs={r.split()[3] for r in log.splitlines() if r.startswith(b":") and r.split()[3]!=b"0"*40}
    require(blobs,"No R2 history")
    # Batch fetch only public manifests from the blobless clone.
    have=git(repo,"--no-lazy-fetch","cat-file","--batch-check",stdin=b"\n".join(sorted(blobs))+b"\n")
    missing=[line.split()[0] for line in have.splitlines() if line.endswith(b" missing")]
    if missing:
        git(repo,"fetch","--quiet","--no-tags","--no-write-fetch-head","--filter=blob:none",
            "origin","--stdin",stdin=b"\n".join(missing)+b"\n")
    pins=set()
    published=set()
    for blob in sorted(blobs):
        data=git(repo,"cat-file","blob",blob.decode())
        for key in re.findall(rb"(?:events/chess-results|data/pgn)/objects/sha256/[a-f0-9]{2}/[a-f0-9]{64}\.pgn",data):
            published.add(key.decode())
        # Protect bare digests as well as object keys and absolute legacy URLs.
        pins.update(h.decode() for h in re.findall(rb"[0-9a-f]{64}",data))
    # A deployment may carry a manifest from a side branch or unchanged merge.
    maps=[]
    for d,s in relevant.items():
        tree=git(repo,"ls-tree",s,"--",*MANIFESTS,".github/actions/prepare-static-site/r2_assets.py")
        for row in tree.splitlines():
            meta,path=row.split(b"\t",1)
            if path.endswith(b"/r2_assets.py"):
                maps.append(d)
            else:
                require(meta.split()[2] in blobs,"Missing rollback receipt")
    return pins,published,sorted(maps),len(blobs)


def site_keys(cloud, origin):
    def read_part(n):
        return cloud.read(f"{origin}/data/site-objects/{n}.json")
    keys=set()
    sid=cloud.read(origin+"/data/snapshot.json")["snapshotId"]
    with ThreadPoolExecutor(6) as pool:
        for part in pool.map(read_part,range(32)):
            require(part["snapshotId"]==sid,"Mixed version in lookup table")
            for digest,_,_ in part["assets"].values():
                keys.add(key_for("site",digest))
    require(keys,"Missing site objects")
    return sid,keys


def classify(objects,live,pins,now):
    require(live<=pins and pins<=objects.keys(),"Referenced objects missing from inventory")
    candidates={}
    summary={}
    for name,prefix in PREFIXES.items():
        counts={category:[0,0] for category in ("live","protected","grace","eligible")}
        for k,(size,etag,created) in objects.items():
            if not k.startswith(prefix):
                continue
            require(k==key_for(name,Path(k).stem) and size>0 and etag,"Invalid object metadata")
            if k in live:
                status="live"
            elif k in pins:
                status="protected"
            elif now-datetime.fromisoformat(created.replace("Z","+00:00"))<GRACE:
                status="grace"
            else:
                status="eligible"
                candidates[k]=objects[k]
            counts[status][0]+=1
            counts[status][1]+=size
        require(counts["live"][0]>0,"Missing live family")
        summary[name]=counts
    return summary,candidates


def plan(repo,cloud,workflow=False):
    now=datetime.now(timezone.utc)
    pages=cloud.deployments()
    tip=git(repo,"rev-parse","HEAD").decode().strip()
    digests,published,maps,n=history(repo,pages["deployments"])
    require(pages["live"] in maps,"R2 map expected for production")
    sid,live=site_keys(cloud,LIVE)
    for kind in ("player","event"):
        receipt=cloud.read(f"{LIVE}/data/index/{kind}-pgn-r2-receipt.json")
        require(receipt["snapshotId"]==sid and receipt["bucket"]==BUCKET,"Mismatched live receipt")
        for r in receipt[kind+"Objects"]:
            require(r["key"]==key_for(kind,r["sha256"]),"Invalid live key")
            live.add(r["key"])
    pins=live | published
    for deployment in maps:
        short=deployment.split("-")[0]
        require(re.fullmatch("[0-9a-f]{8}",short),"Invalid deployment ID")
        _,keys=site_keys(cloud,f"https://{short}.{PROJECT}.pages.dev")
        pins.update(keys)
    if workflow:
        objects=s3_inventory()
    else:
        objects={}
        for prefix in PREFIXES.values():
            objects.update(cloud.inventory(prefix))
    pins.update(k for k in objects if Path(k).stem in digests)
    require(cloud.deployments()==pages and cloud.read(LIVE+"/data/snapshot.json")["snapshotId"]==sid,
            "Release changed during scan")
    summary,candidates=classify(objects,live,pins,now)
    result=dict(commit=tip,snapshot=sid,production=pages["live"],deployments=len(pages["deployments"]),
                deploymentHash=fingerprint(pages),inventoryHash=fingerprint(objects),pinsHash=fingerprint(sorted(pins)),
                manifests=n,mapReleases=len(maps),graceDays=GRACE.days,summary=summary,candidates=candidates)
    print(json.dumps({k:v for k,v in result.items() if k!="candidates"}),flush=True)
    print("Plan SHA-256",fingerprint(result),flush=True)
    if candidates:
        print(f"::warning::{len(candidates)} unreferenced objects beyond grace. Review manually.")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("repo",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--workflow",action="store_true")
    args=parser.parse_args()
    result=plan(args.repo,Cloud(),args.workflow)
    if args.output:
        with args.output.open("x") as out:
            json.dump(result,out,indent=2)
