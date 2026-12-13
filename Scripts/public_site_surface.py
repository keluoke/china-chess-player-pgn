"""One allowlist for deployed HTML, validation and public-copy tests."""
import argparse
import gzip
import zlib
import json
import pathlib
import shutil
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def generated_html_paths(docs_root: pathlib.Path) -> dict[str, pathlib.Path]:
    """Only exact manifest entries may augment/replace the public templates."""
    manifest = docs_root / "data/seo/manifest.json"
    if not manifest.is_file():
        return {}
    from validate_seo_pages import safe_file
    payload = json.loads(manifest.read_text())
    return {str(safe_file(row["file"])): docs_root / "data/seo/output" / row["file"]
            for row in payload["pages"]}


def public_html_paths(docs_root: pathlib.Path = ROOT / "docs") -> list[pathlib.Path]:
    entries = (ROOT / "Scripts/public_html_allowlist.txt").read_text().splitlines()
    paths = []
    for entry in entries:
        relative = pathlib.PurePosixPath(entry)
        if not entry or relative.is_absolute() or ".." in relative.parts or relative.suffix != ".html":
            raise ValueError(f"INVALID_PUBLIC_HTML_PATH: {entry}")
        path = docs_root / entry
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"MISSING_PUBLIC_HTML: {entry}")
        paths.append(path)
    return paths


PROFILE_FILE = re.compile(r"players/(en/)?fide-([0-9]{1,12})\.html")
PROFILE_PREFIXES = {"zh": "players/fide-", "en": "players/en/fide-"}
EVENT_FILE = re.compile(r"events/(en/)?(?!en\.|page\.)([A-Za-z0-9_-]+)\.html")
PREFIXES = {**PROFILE_PREFIXES, "events-zh":"events/", "events-en":"events/en/"}
BUCKETS = 256


def packed_location(relative):
    match = PROFILE_FILE.fullmatch(relative)
    if match:
        return ("en" if match[1] else "zh", int(match[2]) % BUCKETS, match[2])
    match = EVENT_FILE.fullmatch(relative)
    if match:
        # ASCII event slugs include archive IDs. Keep in sync with _middleware.js.
        number = 0
        for char in match[2]:
            number = (31 * number + ord(char)) % BUCKETS
        return ("events-en" if match[1] else "events-zh", number, match[2])



def pack_public_pages(source, destination, files):
    """Use separate language buckets so each request reads only its own language."""
    buckets = {lang: [{} for _ in range(BUCKETS)] for lang in PREFIXES}
    for row in files:
        relative = row["file"]
        location = packed_location(relative)
        if location:
            lang, number, fid = location
            buckets[lang][number][fid] = (source / relative).read_text(encoding="utf-8")
        else:
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / relative, target)
    for lang, groups in buckets.items():
        folder = destination / f"data/seo-{lang}"
        folder.mkdir(parents=True, exist_ok=True)
        for number, pages in enumerate(groups):
            data = json.dumps(pages, ensure_ascii=False, separators=(",", ":")).encode()
            # Opaque files prevent HTTP content encoding from consuming our gzip layer.
            (folder / f"{number}.bin").write_bytes(gzip.compress(data, compresslevel=6, mtime=0))


def validate_packed_pages(site, generated):
    """Check both language inventories and each document against the certified HTML."""
    found = set()
    for lang, prefix in PREFIXES.items():
        folder = site / f"data/seo-{lang}"
        if (not folder.is_dir() or folder.is_symlink() or
                set(folder.iterdir()) != {folder / f"{n}.bin" for n in range(BUCKETS)}):
            raise ValueError("SEO_BUCKET_INVENTORY: "+lang)
        for n in range(BUCKETS):
            path = folder / f"{n}.bin"
            if path.is_symlink():
                raise ValueError("SEO_BUCKET_SYMLINK")
            try:
                pages = json.loads(gzip.decompress(path.read_bytes()))
            except (OSError, EOFError, zlib.error, ValueError) as exc:
                raise ValueError("SEO_BUCKET_INVALID: "+str(path)) from exc
            if not isinstance(pages, dict):
                raise ValueError("SEO_BUCKET_INVALID: "+str(path))
            for fid, html in pages.items():
                key = f"{prefix}{fid}.html"
                if (packed_location(key) != (lang,n,fid) or key not in generated
                        or (site / key).exists() or not isinstance(html, str)
                        or html.encode("utf-8") != generated[key].read_bytes()):
                    raise ValueError("SEO_BUCKET_INVALID: "+key)
                found.add(key)
    if found != {key for key in generated if packed_location(key)}:
        raise ValueError("SEO_BUCKET_MISSING")
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy-html", type=pathlib.Path, required=True)
    args = parser.parse_args()
    for path in public_html_paths():
        target = args.copy_html / path.relative_to(ROOT / "docs")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    from validate_seo_pages import validate
    manifest = validate(ROOT)
    pack_public_pages(ROOT / "docs/data/seo/output", args.copy_html, manifest["files"])
    route_map = args.copy_html / "data/seo-routes.json"
    route_map.parent.mkdir(parents=True, exist_ok=True)
    route_map.write_text(json.dumps(manifest["routes"], ensure_ascii=False))
    (args.copy_html / "data/seo-public.json").write_text(json.dumps({
        "snapshotId": manifest["snapshotId"],
        "origin": manifest["origin"],
        "pages": [{key: row[key] for key in ("route", "contentSha256", "lastmod")}
                  for row in manifest["pages"]],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
