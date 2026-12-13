"""Maintainer-only, reviewed plan execution. Never invoked by scheduled jobs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from datetime import datetime, timezone
from audit import (API, BUCKET, OBJECTS, PAGES, PREFIXES, REPO, Cloud, fingerprint,
                   key_for, plan, require, sha)


def verify_body(k, data, row):
    group=next((name for name,prefix in PREFIXES.items() if k.startswith(prefix)),None)
    require(group and k==key_for(group,sha(data)) and len(data)==row[0],"Content mismatch")


def fresh(cloud,k,row):
    result=cloud.read(OBJECTS,prefix=k)["result"]
    require(len(result)==1 and result[0]["key"]==k,"Object missing or ambiguous")
    obj=result[0]
    require([obj["size"],obj["etag"],obj["last_modified"][:19]+"Z"]==row,"Object changed")
    return obj


def snapshot_guard(cloud,review):
    head=subprocess.check_output(["git","ls-remote",f"https://github.com/{REPO}.git",
                                  "refs/heads/main"],text=True).split()[0]
    require(head==review["commit"],"Upstream changed")
    for workflow in ("deploy.yml","rebuild-indexes.yml","ingest-local-data.yml"):
        result=json.loads(subprocess.check_output(["gh","run","list","-R",REPO,"--workflow",
            workflow,"-L","20","--json","status"]))
        require(result and all(r["status"]=="completed" for r in result),"Publication in progress")
    require(fingerprint(cloud.deployments())==review["deploymentHash"],"Rollback set changed")


def backup(cloud,review,folder):
    folder.mkdir(mode=0o700,parents=True,exist_ok=False)
    records={}
    for key,row in sorted(review["candidates"].items()):
        metadata=fresh(cloud,key,row)
        r=cloud.client.get(API+OBJECTS+"/"+key,headers=cloud.headers)
        r.raise_for_status()
        require(r.headers["etag"].strip('"')==row[1],"ETag changed")
        verify_body(key,r.content,row)
        path=folder/key
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("xb") as f:
            f.write(r.content)
            f.flush()
            os.fsync(f.fileno())
        records[key]=metadata
    for filename,value in [("plan.json",review),("metadata.json",records)]:
        with (folder/filename).open("x") as f:
            json.dump(value,f,indent=2)
            f.flush()
            os.fsync(f.fileno())
    check_backup(folder,fingerprint(review))


def check_backup(folder,digest):
    review=json.loads((folder/"plan.json").read_bytes())
    require(fingerprint(review)==digest,"Backup plan mismatch")
    records=json.loads((folder/"metadata.json").read_bytes())
    require(records.keys()==review["candidates"].keys(),"Missing metadata")
    for k,row in review["candidates"].items():
        require(records[k]["key"]==k and records[k]["etag"]==row[1],"Backup metadata mismatch")
        verify_body(k,(folder/k).read_bytes(),row)
    return records


def remove(cloud,review,folder):
    snapshot_guard(cloud,review)
    check_backup(folder,fingerprint(review))
    with (folder/"results.jsonl").open("x") as log:
        for i,(key,row) in enumerate(sorted(review["candidates"].items())):
            if i and i%25==0:
                snapshot_guard(cloud,review)
            verify_body(key,(folder/key).read_bytes(),row)
            require(cloud.read(PAGES)["result"]["canonical_deployment"]["id"]==review["production"],
                    "Production changed")
            fresh(cloud,key,row)
            # One exact immutable key at a time. Never retry a write after an ambiguous response.
            r=cloud.client.delete(API+OBJECTS+"/"+key,headers={**cloud.headers,"If-Match":'"'+row[1]+'"'})
            r.raise_for_status()
            require(not r.content or r.json().get("success"),"Delete not confirmed")
            require(not cloud.read(OBJECTS,prefix=key)["result"],"Key still present")
            print(json.dumps({"key":key,"bytes":row[0],"at":datetime.now(timezone.utc).isoformat()}),file=log)
            log.flush()
            os.fsync(log.fileno())
            print("Confirmed removal",row[0],"bytes",flush=True)


def restore(folder,digest):
    import boto3
    from botocore.exceptions import ClientError
    records=check_backup(folder,digest)
    require(os.environ["R2_BUCKET"]==BUCKET,"Bucket mismatch")
    client=boto3.client("s3",endpoint_url=os.environ["R2_ENDPOINT"],region_name="auto",
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
    for k,meta in records.items():
        body=(folder/k).read_bytes()
        info=meta["http_metadata"]
        try:
            client.put_object(Bucket=BUCKET,Key=k,Body=body,IfNoneMatch="*",
                              Metadata=meta.get("custom_metadata",{}),
                              ContentType=info["contentType"],CacheControl=info["cacheControl"])
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"]!=412:
                raise
        require(client.get_object(Bucket=BUCKET,Key=k)["Body"].read()==body,"Restore verification failed")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("repo",type=Path)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--digest",required=True)
    parser.add_argument("--mode",choices=["backup","apply","verify","restore"],default="backup")
    args=parser.parse_args()
    os.umask(0o077)
    require(not os.environ.get("GITHUB_ACTIONS"),"Use a maintainer workstation")
    if args.mode=="verify":
        check_backup(args.folder,args.digest)
    elif args.mode=="restore":
        restore(args.folder,args.digest)
    else:
        cloud=Cloud()
        review=plan(args.repo,cloud)
        require(fingerprint(review)==args.digest,"Inventory or eligible set changed, review a new plan")
        require(review["candidates"],"No eligible objects")
        if args.mode=="backup":
            backup(cloud,review,args.folder)
        else:
            check_backup(args.folder,args.digest)
            remove(cloud,review,args.folder)
