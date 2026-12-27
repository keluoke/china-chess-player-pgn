#!/usr/bin/env python3
"""Switch only managed SEO routes. A failed release leaves the certified Pages fallback."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.request import Request, urlopen

ZONE = "2cb435e74199c92088a82561ce29d149"
ORIGIN = "https://db.chessdiff.com"
ENDPOINT = f"https://api.cloudflare.com/client/v4/zones/{ZONE}/workers/routes"
ROUTES = {
    "zh": "players/fide-*",
    "en": "players/en/fide-*",
    "events-zh": "events/*",
    "events-en": "events/en/*",
}
MANAGED = {f"db.chessdiff.com/_seo-active/{suffix}": f"chessdb-seo-public-{part}"
           for part, suffix in ROUTES.items()}


def api(method, suffix="", payload=None):
    request = Request(ENDPOINT + suffix, method=method, data=json.dumps(payload).encode() if payload else None,
                      headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"],
                               "Content-Type": "application/json"})
    with urlopen(request, timeout=25) as response:
        data = json.load(response)
    if not data["success"]:
        raise RuntimeError("Cloudflare route operation failed")
    return data["result"]


def suspend():
    routes = [row for row in api("GET") if row["pattern"] in MANAGED]
    for row in routes:
        if row.get("script") != MANAGED[row["pattern"]]:
            raise RuntimeError("Unexpected Worker owns an SEO route")
    for row in routes:
        api("DELETE", "/" + row["id"])
    if not routes:
        return
    from verify_seo_online import fetch
    from public_site_surface import packed_location
    manifest = json.loads(Path("docs/data/seo/manifest.json").read_bytes())
    probes = []
    for part in ROUTES:
        page = next(p["route"] for p in manifest["pages"]
                    if (packed_location(p["file"]) or (None,))[0] == part)
        probes.append(page)
    for delay in (5, 10, 20):
        time.sleep(delay)
        if all(fallback_active(fetch(ORIGIN + path, False)) for path in probes):
            return
    raise RuntimeError("Pages fallback is not yet visible; refusing to replace Worker assets")


def fallback_active(probe):
    meta, _, headers = probe
    return (meta["http_code"] == 200 and "x-seo-cache:" in headers.lower()
            and "x-chessdb-static-snapshot:" not in headers.lower())


def deploy(bundle):
    for part in ROUTES:
        directory = (bundle / part).resolve()
        config = directory / "wrangler.toml"
        config.write_text(f'name = "chessdb-seo-public-{part}"\ncompatibility_date = "2026-12-27"\n'
                          'workers_dev = false\npreview_urls = false\n'
                          '[assets]\ndirectory = "./assets"\nhtml_handling = "drop-trailing-slash"\n')
        subprocess.run(["npm", "exec", "--yes", "--package=wrangler@4.177.0", "--", "wrangler",
                        "deploy", "--config", str(config)], check=True)


def promote(bundle):
    from verify_seo_online import fetch
    from hashlib import sha256
    snapshot = json.loads((bundle / "receipt.json").read_bytes())["snapshotId"]
    probe = "/players/en/fide-8603677"
    raw, _, _ = fetch(ORIGIN + "/_seo-active" + probe, False)
    if raw["http_code"] != 308 or raw["redirect_url"] != ORIGIN + probe:
        raise ValueError("SEO routing prefix lacks the permanent canonical redirect")
    try:
        for pattern, name in MANAGED.items():
            api("POST", payload={"pattern": pattern, "script": name})
        samples = []
        for part in ROUTES:
            root = bundle / part / "assets" / "_seo-active"
            files = sorted(root.rglob("*.html"))
            for file in files[::max(1, len(files) // 3)][:3]:
                route = "/" + file.relative_to(root).as_posix().removesuffix(".html")
                samples.append((route, sha256(file.read_bytes()).digest()))
        for delay in (0, 5, 15, 30):
            if delay:
                time.sleep(delay)
            try:
                for route, expected in samples:
                    result, body, headers = fetch(ORIGIN + route, False)
                    if (result["http_code"] != 200 or sha256(body).digest() != expected
                            or f"x-chessdb-static-snapshot: {snapshot}".lower() not in headers.lower()
                            or "x-robots-tag: noindex" in headers.lower()):
                        raise ValueError(f"Static promotion check failed for {route}")
                break
            except (ValueError, subprocess.SubprocessError):
                if delay == 30:
                    raise
        print(f"Verified {len(samples)} canonical static pages from snapshot {snapshot}")
    except Exception:
        suspend()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("suspend", "deploy", "promote"))
    parser.add_argument("bundle", type=Path, nargs="?")
    args = parser.parse_args()
    if args.operation == "suspend":
        suspend()
    elif args.operation == "deploy":
        deploy(args.bundle)
    else:
        promote(args.bundle)
