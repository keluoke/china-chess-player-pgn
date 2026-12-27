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
RENDERED_PREFIX = "data/site/rendered/v1/sha256"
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


# Preserve the exact JSON layout (including nested player records) and raw digest.
# Old release maps without tokens remain readable.
def template(data, sid):
    fields = {}
    for name in ("snapshotId","generatedAt"):
        pattern = rb'"'+name.encode()+rb'"\s*:\s*"([0-9a-zA-Z:+.\-]+)"'
        values = set(re.findall(pattern,data))
        if len(values)!=1:
            continue
        value = values.pop()
        if name=="snapshotId" and value.decode()!=sid:
            raise ValueError("Unexpected snapshot")
        token = "__CHESSDB_"+name+"__"
        if token.encode() in data:
            raise ValueError("Reserved template token")
        fields[token] = value.decode()
        data = re.sub(pattern,lambda m:m[0].replace(b'"'+value+b'"',b'"'+token.encode()+b'"'),data)
    return data,fields


def restore(data,fields):
    for token,value in fields.items():
        data = data.replace(token.encode(),value.encode())
    return data


def pack(site, staging):
    if site.resolve() == Path("docs").resolve() or staging.resolve().is_relative_to(site.resolve()):
        raise ValueError("Use a separate deployment and staging directory")
    sid = json.loads((site/"data/snapshot.json").read_bytes())["snapshotId"]
    files = inventory(site)
    tokens = {}
    maps = [{} for _ in range(SHARDS)]
    staging.mkdir(parents=True, exist_ok=False)
    (staging/"rendered").mkdir()
    for path, expected in sorted(files.items()):
        data = (site/path).read_bytes()
        raw = sha(data)
        if not data or len(data)>16*1024**2 or (expected and raw != expected):
            raise ValueError("Invalid public file: "+path)
        if path.startswith("data/index/") and json.loads(data)["snapshotId"] != sid:
            raise ValueError("Mixed snapshots: "+path)
        payload = data
        if path.startswith("data/index/"):
            payload, tokens[path] = template(data,sid)
            if restore(payload,tokens[path]) != data:
                raise ValueError("Template roundtrip failed")
        obj = gzip.compress(payload, compresslevel=6, mtime=0)
        digest = sha(obj)
        (staging/digest).write_bytes(obj)
        maps[shard(path)][path] = [digest,raw,len(data)]
        if path.startswith("data/index/") and not path.endswith("/manifest.json"):
            (staging/"rendered"/raw).write_bytes(gzip.compress(data, compresslevel=6, mtime=0))
    (site/MAPS).mkdir()
    for n, records in enumerate(maps):
        (site/MAPS/f"{n}.json").write_text(json.dumps(
            {"snapshotId":sid,"assets":records,"tokens":{k:tokens[k] for k in records if k in tokens}}, separators=(",",":")))
    for folder in site.glob("data/seo-*"):
        if folder.is_dir():
            hashes = {f.stem:sha(f.read_bytes()) for f in folder.glob("*.bin")}
            (site/"data"/(folder.name+"-digests.json")).write_text(json.dumps(hashes,separators=(",",":")))
    # Only remove files in the disposable Pages artifact, never the certified source tree.
    for path in files:
        (site/path).unlink()
    print(f"Staged {len(files)} files, {sum(f.stat().st_size for f in staging.rglob("*") if f.is_file())} gzip bytes")


def certify(client, http, staging, digest, rendered=False):
    from botocore.exceptions import ClientError
    key = (f"{RENDERED_PREFIX}/{digest[:2]}/{digest}.json" if rendered
           else f"{PREFIX}/{digest[:2]}/{digest}.bin")
    source = staging/"rendered"/digest if rendered else staging/digest
    metadata = (dict(ContentType="application/json", ContentEncoding="gzip") if rendered
                else dict(ContentType="application/octet-stream"))
    args = dict(Bucket=BUCKET,Key=key)
    uploaded = False
    try:
        client.head_object(**args)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        try:
            client.put_object(**args, Body=source.read_bytes(), IfNoneMatch="*",
                              CacheControl=("public, max-age=86400, immutable" if rendered else
                                            "public, max-age=31536000, immutable"), **metadata)
            uploaded = True
        except ClientError as conflict:
            if conflict.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
    stored = client.get_object(**args)["Body"].read()
    if sha(gzip.decompress(stored) if rendered else stored) != digest:
        raise ValueError("R2 readback failed: "+digest)
    for attempt in range(4):
        response = http.request("GET", f"{ORIGIN}/{key}", redirect=False, timeout=30)
        if response.status == 200 and sha(response.data) == digest:
            if rendered and response.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("Rendered media type mismatch")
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
    tokens = {}
    records = {}
    for n in range(SHARDS):
        part = json.loads((site/MAPS/f"{n}.json").read_bytes())
        if part["snapshotId"] != sid or any(shard(p)!=n for p in part["assets"]):
            raise ValueError("Invalid release lookup table")
        tokens.update(part.get("tokens",{}))
        records.update(part["assets"])
    if set(records) != set(inventory(Path("docs"))):
        raise ValueError("Incomplete release lookup")
    objects = set()
    for path,(digest,raw,length) in records.items():
        if not re.fullmatch("[a-f0-9]{64}",digest) or (site/path).exists():
            raise ValueError("Invalid staged object")
        body = (staging/digest).read_bytes()
        data = restore(gzip.decompress(body),tokens.get(path,{}))
        if (sha(body)!=digest or sha(data)!=raw or len(data)!=length
                or data!=(Path("docs")/path).read_bytes()):
            raise ValueError("Object changed: "+path)
        objects.add(digest)
    client = boto3.client("s3",endpoint_url=os.environ["R2_ENDPOINT"],region_name="auto",
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                          config=Config(retries={"max_attempts":4},request_checksum_calculation="when_required"))
    http = urllib3.PoolManager(maxsize=8,retries=3)
    rendered = {raw for path, (_, raw, _) in records.items()
                if path.startswith("data/index/") and not path.endswith("/manifest.json")}
    if {p.name for p in (staging/"rendered").iterdir()} != rendered:
        raise ValueError("Rendered inventory mismatch")
    rendered_uploads = 0
    rendered_ready = False
    rendered_size = sum((staging/"rendered"/digest).stat().st_size for digest in rendered)
    if rendered_size <= 120 * 1024**2:
        try:
            known = {item["Key"]: item["Size"]
                     for page in client.get_paginator("list_objects_v2").paginate(
                         Bucket=BUCKET, Prefix=RENDERED_PREFIX + "/")
                     for item in page.get("Contents", [])}
            added = sum((staging/"rendered"/digest).stat().st_size for digest in rendered
                        if f"{RENDERED_PREFIX}/{digest[:2]}/{digest}.json" not in known)
            if sum(known.values()) + added > 2 * 1024**3:
                raise ValueError("Rendered history exceeds its storage budget")
            with ThreadPoolExecutor(8) as pool:
                rendered_uploads = sum(pool.map(lambda digest: certify(client,http,staging,digest,rendered=True),
                                                sorted(rendered)))
            rendered_ready = bool(rendered)
        except Exception as error:
            print(f"::warning::Rendered CDN unavailable ({type(error).__name__}); retaining verified Pages routes")
    if rendered_ready:
        for n in range(SHARDS):
            path = site/MAPS/f"{n}.json"
            part = json.loads(path.read_bytes())
            part["renderedVersion"] = 1
            path.write_text(json.dumps(part, separators=(",",":")))
    with ThreadPoolExecutor(8) as pool:
        uploaded = sum(pool.map(lambda digest: certify(client,http,staging,digest),sorted(objects)))
    receipt = dict(snapshotId=sid, paths=len(records), verifiedObjects=len(objects), uploaded=uploaded,
                   renderedObjects=len(rendered) if rendered_ready else 0, renderedUploads=rendered_uploads,
                   originalBytes=sum(row[2] for row in records.values()),
                   compressedBytes=sum((staging/d).stat().st_size for d in objects),
                   verification="R2 and public GET SHA-256")
    print(json.dumps(receipt))
    report.write_text(json.dumps(dict(receipt,assets=records)))


def verify_preview(site,origin,http):
    # Newly staged Pages routes can propagate at different times. Require
    # every sitemap and bilingual page to pass in the same attempt.
    for delay in (0, 10, 30, 60):
        if delay:
            time.sleep(delay)
        try:
            return verify_preview_once(site, origin, http)
        except ValueError as error:
            if delay == 60:
                raise
            print("Rechecking staged Pages routes:", error, flush=True)


def verify_preview_once(site,origin,http):
    import xml.etree.ElementTree as ET
    from urllib.parse import urlsplit
    probes = set()
    def xml(name):
        response = http.request("GET", origin+"/"+name, redirect=False,timeout=30)
        if (response.status!=200 or "application/xml" not in response.headers.get("Content-Type","")
                or "max-age=300" not in response.headers.get("Cache-Control","")
                or response.data!=(site/name).read_bytes()):
            raise ValueError("Sitemap preview mismatch: "+name)
        return ET.fromstring(response.data).findall(".//{*}loc")
    for loc in xml("sitemap.xml"):
        name = urlsplit(loc.text).path.lstrip("/")
        rows = xml(name)
        for row in rows:
            path = urlsplit(row.text).path
            if re.fullmatch(r"/(?:players/(?:en/)?fide-\d+|events/(?:en/)?(?:ev-[a-f0-9]+|\d+))",path):
                probes.add(path)
                break
    for family in ("players","events"):
        for lang in ("zh","en"):
            path = next(p for p in sorted(probes) if p.startswith("/"+family+"/") and ("/en/" in p)==(lang=="en"))
            response = http.request("GET", origin+path, redirect=False,timeout=30)
            if (response.status!=200 or ('rel="canonical" href="https://db.chessdiff.com'+path+'"').encode() not in response.data
                    or b'hreflang="en"' not in response.data or b'hreflang="zh' not in response.data
                    or b'<h1' not in response.data or "noindex" not in response.headers.get("X-Robots-Tag","")):
                raise ValueError("HTML preview mismatch: "+path)
            fallback = http.request("GET", origin+"/_seo-active"+path, redirect=False,timeout=30)
            if (fallback.status != 200 or fallback.data != response.data
                    or "noindex" not in fallback.headers.get("X-Robots-Tag", "")):
                raise ValueError("SEO routing fallback mismatch: "+path)
    print("Verified preview sitemaps and bilingual HTML")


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
    if origin != "https://db.chessdiff.com":
        verify_preview(site,origin,http)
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
