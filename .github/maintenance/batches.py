"""Only coalesce derived builds. Never skip validation or modify a release."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import argparse
import json
import os
import re
import subprocess

CST = timezone(timedelta(hours=8))
PREFIX = "Ingest validated local release "
MANIFEST = "data/generated/local-release-manifest.json"


def classify(paths, today, root=Path(".")):
    changed = set(paths) - {MANIFEST}
    if not changed:
        return "noop"
    details = {}
    for path in changed:
        if path == "data/generated/r2-object-receipts/events--chess-results.json":
            continue
        match = re.fullmatch(r"data/generated/(chess-results-event-details|chess-results-event-pgn|pgn-source-attempts)/tnr(\d+)\.(?:json|pgn)",path)
        if match:
            if match[1] == "chess-results-event-details":
                details[match[2]] = root/path
        elif not re.fullmatch(r"docs/data/pgn/chess-results/tnr\d+/[^/]+\.pgn",path):
            return "immediate"
    # Never delay a deletion, an unclassified source, or a mixed release.
    ids = {m[1] for p in changed if (m:=re.search(r"/tnr(\d+)[./]",p))}
    if not details or set(details) != ids:
        return "immediate"
    recent = False
    for path in details.values():
        if not path.is_file():
            return "immediate"
        event = json.loads(path.read_bytes())
        try:
            end = date.fromisoformat(event.get("dateEnd") or "")
        except (ValueError,TypeError):
            return "immediate"
        if end >= today or (event.get("captureStatus")!="complete" and (today-end).days<=7):
            return "immediate"
        recent |= (today-end).days<=7
    return "recent" if recent else "history"


def due(kind, when):
    local = when.astimezone(CST)
    if kind=="recent":
        return local + timedelta(minutes=30)
    if kind=="history":
        window = local.replace(minute=0,second=0,microsecond=0)
        return next(window.replace(hour=h)+timedelta(days=d)
                    for d,h in ((0,2),(0,14),(1,2))
                    if window.replace(hour=h)+timedelta(days=d)>=local)
    return local


def plan(commits, now):
    pending=[]
    for item in commits:
        commit=item["commit"]
        msg=commit["message"]
        if msg.splitlines()[0]=="Rebuild derived indexes":
            break
        if not msg.startswith(PREFIX):
            continue
        marker=re.search(r"^Archive-Batch: (history|recent|immediate|noop)$",msg,re.M)
        kind=marker[1] if marker else "immediate"
        if kind!="noop":
            pending.append((due(kind,datetime.fromisoformat(commit["committer"]["date"].replace("Z","+00:00"))),kind))
    else:
        raise RuntimeError("No certified rebuild boundary in available history")
    if not pending:
        return {"action":"empty","count":0}
    deadline,kind=min(pending)
    return {"action":"dispatch" if now>=deadline else "wait","count":len(pending),
            "deadline":deadline.isoformat(),"kind":kind}


def api(endpoint):
    return json.loads(subprocess.check_output(["gh","api","repos/"+os.environ["GITHUB_REPOSITORY"]+"/"+endpoint],timeout=45))


def check(now):
    commits=api("commits?sha=main&per_page=100")
    result=plan(commits,now)
    target=commits[0]["sha"]
    if not re.fullmatch("[0-9a-f]{40}",target):
        raise ValueError("Invalid main SHA")
    if result["action"]=="dispatch":
        runs=api("actions/workflows/rebuild-indexes.yml/runs?branch=main&per_page=20")["workflow_runs"]
        if any(r["status"]!="completed" for r in runs):
            result["action"]="busy"
        elif sum(r["head_sha"]==target and r["conclusion"]=="failure" for r in runs)>=2:
            raise RuntimeError("Repeated rebuild failure for pending batch")
    return {**result,"target":target}


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=["classify","check"])
    args=parser.parse_args()
    now=datetime.now(CST)
    if args.mode=="classify":
        paths=subprocess.check_output(["git","diff","--cached","--name-only","-z","HEAD"]).decode().split(chr(0))
        print(classify(filter(None,paths),now.date()))
    else:
        result=check(now)
        print(json.dumps(result))
        with open(os.environ["GITHUB_OUTPUT"],"a") as out:
            for k,v in result.items():
                print(f"{k}={v}",file=out)
