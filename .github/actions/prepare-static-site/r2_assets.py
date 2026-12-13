"""Publish only previously approved static assets. Each Pages release owns its lookup tables."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import time

ORIGIN = "https://data.chessdb.aigclabs.cc"
PREFIX = "data/site/v1/sha256"
BUCKET = "chess-data"
EVENTS = "data/index/event-details"
PLAYERS = "data/index/by-player-buckets"
BULK = "data/bulk/lichess-events"
MAPS = "data/site-objects"
SHARDS = 32
SAFE = re.compile(r"data/(?:index/(?:event-details/(?:tnr[0-9]+|manifest)|by-player-buckets/[a-f0-9]{2})\.json|bulk/lichess-events/(?:manifest\.json|pgn/tnr[0-9]+\.pgn))")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def shard(path):
    return sum(path.encode("ascii")) % SHARDS


def inventory(site):
    details = json.loads((site/EVENTS/"manifest.json").read_bytes())
    bulk = json.loads((site/BULK/"manifest.json").read_bytes())
    files = {f"{PLAYERS}/{n:02x}.json": None for n in range(256)}
    files.update({f"{EVENTS}/manifest.json": None, f"{BULK}/manifest.json": None})
    files.update({r["path"]: None for r in details["events"]})
    files.update({r["pgnPath"]: r["sha256"] for r in bulk["events"] if r.get("pgnPath")})
    found = set()
    for name in (EVENTS, PLAYERS, BULK):
        for f in (site/name).rglob("*"):
            if f.is_symlink():
                raise ValueError("Symlink in public data")
            if f.is_file():
                found.add(f.relative_to(site).as_posix())
    if set(files) != found or not all(SAFE.fullmatch(path) for path in found):
        raise ValueError("Public data inventory mismatch")
    return files


def pack(site, staging):
    if site.resolve() == Path("docs").resolve() or staging.resolve().is_relative_to(site.resolve()):
        raise ValueError("Use a separate deployment and staging directory")
    sid = json.loads((site/"data/snapshot.json").read_bytes())["snapshotId"]
    files = inventory(site)
    maps = [{} for _ in range(SHARDS)]
    staging.mkdir(parents=True, exist_ok=False)
    for path, expected in sorted(files.items()):
        data = (site/path).read_bytes()
        raw = sha(data)
        if not data or len(data)>16*1024**2 or (expected and raw != expected):
            raise ValueError("Invalid public file: "+path)
        if path.startswith("data/index/") and json.loads(data)["snapshotId"] != sid:
            raise ValueError("Mixed snapshots: "+path)
        obj = gzip.compress(data, compresslevel=6, mtime=0)
        digest = sha(obj)
        (staging/digest).write_bytes(obj)
        maps[shard(path)][path] = [digest,raw,len(data)]
    (site/MAPS).mkdir()
    for n, records in enumerate(maps):
        (site/MAPS/f"{n}.json").write_text(json.dumps(
            {"snapshotId":sid,"assets":records}, separators=(",",":")))
    # Only remove files in the disposable Pages artifact, never the certified source tree.
    for path in files:
        (site/path).unlink()
    print(f"Staged {len(files)} files, {sum(f.stat().st_size for f in staging.iterdir())} gzip bytes")


def certify(client, http, staging, digest):
    from botocore.exceptions import ClientError
    key = f"{PREFIX}/{digest[:2]}/{digest}.bin"
    args = dict(Bucket=BUCKET,Key=key)
    uploaded = False
    try:
        client.head_object(**args)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        try:
            client.put_object(**args,Body=(staging/digest).read_bytes(),IfNoneMatch="*",
                              ContentType="application/octet-stream",
                              CacheControl="public, max-age=31536000, immutable")
            uploaded = True
        except ClientError as conflict:
            if conflict.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
    if sha(client.get_object(**args)["Body"].read()) != digest:
        raise ValueError("R2 readback failed: "+digest)
    for attempt in range(4):
        response = http.request("GET", f"{ORIGIN}/{key}", redirect=False, timeout=30)
        if response.status == 200 and sha(response.data) == digest:
            return uploaded
        time.sleep(2**attempt)
    raise ValueError("Public object readback failed: "+digest)


def publish(site, staging, report):
    import boto3
    from botocore.config import Config
    import urllib3
    if os.environ["R2_BUCKET"] != BUCKET:
        raise ValueError("Wrong R2 bucket")
    sid = json.loads((site/"data/snapshot.json").read_bytes())["snapshotId"]
    records = {}
    for n in range(SHARDS):
        part = json.loads((site/MAPS/f"{n}.json").read_bytes())
        if part["snapshotId"] != sid or any(shard(p)!=n for p in part["assets"]):
            raise ValueError("Invalid release lookup table")
        records.update(part["assets"])
    if set(records) != set(inventory(Path("docs"))):
        raise ValueError("Incomplete release lookup")
    objects = set()
    for path,(digest,raw,length) in records.items():
        if not re.fullmatch("[a-f0-9]{64}",digest) or (site/path).exists():
            raise ValueError("Invalid staged object")
        body = (staging/digest).read_bytes()
        data = gzip.decompress(body)
        if (sha(body)!=digest or sha(data)!=raw or len(data)!=length
                or data!=(Path("docs")/path).read_bytes()):
            raise ValueError("Object changed: "+path)
        objects.add(digest)
    client = boto3.client("s3",endpoint_url=os.environ["R2_ENDPOINT"],region_name="auto",
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                          config=Config(retries={"max_attempts":4},request_checksum_calculation="when_required"))
    http = urllib3.PoolManager(maxsize=8,retries=3)
    with ThreadPoolExecutor(8) as pool:
        uploaded = sum(pool.map(lambda digest: certify(client,http,staging,digest),sorted(objects)))
    receipt = dict(snapshotId=sid, paths=len(records), verifiedObjects=len(objects), uploaded=uploaded,
                   originalBytes=sum(row[2] for row in records.values()),
                   compressedBytes=sum((staging/d).stat().st_size for d in objects),
                   verification="R2 and public GET SHA-256")
    print(json.dumps(receipt))
    report.write_text(json.dumps(dict(receipt,assets=records)))


def verify(site, report):
    import urllib3
    http = urllib3.PoolManager(maxsize=4, retries=3)
    receipt = json.loads(report.read_bytes())
    sid = json.loads((site/"data/snapshot.json").read_bytes())["snapshotId"]
    if receipt["snapshotId"] != sid:
        raise ValueError("R2 receipt mismatch")
    origin = os.environ.get("SITE_PROBE_ORIGIN","https://db.chessdiff.com").rstrip("/")
    if origin != "https://db.chessdiff.com" and not re.fullmatch(
            r"https://[a-z0-9-]+\.china-chess-player-pgn\.pages\.dev",origin):
        raise ValueError("Invalid preview origin")
    print("Checking R2 on "+origin)
    def check(path):
        _, raw, length = receipt["assets"][path]
        for delay in (1,3,10,20):
            response = http.request("GET", origin+"/"+path, redirect=False, timeout=40)
            if (response.status == 200 and response.headers.get("X-ChessDB-Snapshot") == sid
                    and len(response.data) == length and sha(response.data) == raw):
                return
            time.sleep(delay)
        raise ValueError(f"R2 canary failed: {path} HTTP {response.status} {response.headers.get('X-Data-Stage','body')}")
    # Both manifests plus the smallest and largest payloads in each family.
    paths = {f"{EVENTS}/manifest.json", f"{BULK}/manifest.json"}
    for root in (EVENTS,PLAYERS,BULK):
        family = sorted((p for p in receipt["assets"] if p.startswith(root+"/") and p not in paths),
                        key=lambda p:receipt["assets"][p][2])
        if family:
            paths.update([family[0],family[-1]])
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(check,sorted(paths)))
    print(f"Verified {len(paths)} release-bound R2 routes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode",choices=["pack","publish","verify"])
    parser.add_argument("site",type=Path)
    parser.add_argument("staging",type=Path)
    args = parser.parse_args()
    if args.mode == "pack":
        pack(args.site,args.staging)
    elif args.mode == "verify":
        verify(args.site,Path("/tmp/r2-site-receipt.json"))
    else:
        publish(args.site,args.staging,Path("/tmp/r2-site-receipt.json"))
