"""Bind the online verifier to packaged HTML for the two archive entrypoints."""
import hashlib
import json
from pathlib import Path
import sys


def stage(site, target):
    relative = Path("docs/data/seo/manifest.json")
    manifest = json.loads(relative.read_bytes())
    entries = {"/": "index.html", "/master-series": "master-series.html"}
    for page in manifest["pages"]:
        name = entries.pop(page["route"], None)
        if not name:
            continue
        source = (relative.parent / "output" / name).read_bytes()
        if hashlib.sha256(source).hexdigest() != page["sha256"]:
            raise ValueError("Source manifest mismatch: " + name)
        html = (site / name).read_bytes()
        if b"./archive.js?" not in html:
            raise ValueError("Missing archive entrypoint: " + name)
        page["sha256"] = hashlib.sha256(html).hexdigest()
    if entries:
        raise ValueError("Incomplete archive manifest")
    output = target / relative
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
