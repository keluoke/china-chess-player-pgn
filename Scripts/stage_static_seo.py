#!/usr/bin/env python3
"""Build assets-only preview bundles from one verified ChessDB snapshot."""
import argparse
import hashlib
import json
from pathlib import Path

from public_site_surface import ROOT, packed_location
from validate_seo_pages import validate

MAX_FILES = 20_000
WARN_FILES = 16_000


def stage(root, destination, production=False):
    manifest = validate(root)
    source = root / "docs/data/seo/output"
    namespace = "_seo-active" if production else "_seo-static-pilot"
    inventory = {key: [] for key in ("zh", "en", "events-zh", "events-en")}
    destination.mkdir(exist_ok=False, parents=True)
    for page in manifest["pages"]:
        item = packed_location(page["file"])
        if not item:
            continue
        shard = item[0]
        route = page["route"]
        if route != "/" + page["file"].removesuffix(".html"):
            raise ValueError(f"Unexpected canonical path {route}")
        payload = (source / page["file"]).read_bytes()
        if hashlib.sha256(payload).hexdigest() != page["sha256"]:
            raise ValueError(f"Incorrect body for {route}")
        target = destination / shard / "assets" / namespace / page["file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        inventory[shard].append(route)
    for shard, routes in inventory.items():
        if not routes or len(routes) + 2 > MAX_FILES or len(routes) != len(set(routes)):
            raise ValueError(f"Invalid inventory size for {shard}")
        if len(routes) >= WARN_FILES:
            print(f"::warning::SEO shard {shard} reached {len(routes)}/{MAX_FILES}")
        assets = destination / shard / "assets"
        # Preview paths remain outside the canonical site namespace.
        (assets / "_headers").write_text(
            "/*\n" + ("" if production else "  X-Robots-Tag: noindex, follow\n") +
            f"  X-ChessDB-Static-Snapshot: {manifest['snapshotId']}\n  X-Content-Type-Options: nosniff\n"
        )
        base = {"zh": "players", "en": "players/en", "events-zh": "events", "events-en": "events/en"}[shard]
        prefix = f"/{namespace}/{base}"
        (assets / "_redirects").write_text(
            f"{prefix}/:slug.html {prefix}/:slug 308\n{prefix}/:slug/ {prefix}/:slug 308\n"
        )
    receipt = {"snapshotId": manifest["snapshotId"], "maxFiles": MAX_FILES, "counts": {shard: len(routes) for shard, routes in inventory.items()}}
    (destination / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--production", action="store_true")
    args = parser.parse_args()
    stage(args.root, args.destination, args.production)
