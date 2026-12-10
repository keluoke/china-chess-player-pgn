"""Report-only archive preflight; a rebuild must confirm the reference inputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = Path("docs/data/pgn/by-player")
REGISTRY = Path("docs/data/registry/players.json")
MANUAL = Path("data/manual/brilliancies")
APPROVED = Path("data/generated/brilliancies-approved")


def identity(root: Path, package: Path | None = None) -> str:
    """Bind the files the official builders actually read, not counts or mtimes."""
    archive = sorted((root / ARCHIVE).glob("fide-*/all.pgn"))
    items = sorted((package or root / APPROVED).glob("*.json"))
    if not archive or not (package or root / APPROVED).joinpath("manifest.json").is_file():
        raise ValueError("SHADOW_REFERENCE_INCOMPLETE")
    files = [(p.relative_to(root), p) for p in [root / REGISTRY, *archive]]
    files += [(MANUAL / p.name, p) for p in sorted((root / MANUAL).glob("*.json"))]
    files += [(APPROVED / p.name, p) for p in items]
    result = hashlib.sha256(b"chessdb-brilliancy-shadow-v1\0")
    for name, file in sorted(files):
        if file.is_symlink() or not file.is_file():
            raise ValueError("SHADOW_REFERENCE_INCOMPLETE")
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result.update(name.as_posix().encode() + b"\0" + digest.encode() + b"\n")
    return result.hexdigest()


def report(**fields) -> None:
    line = json.dumps(fields, sort_keys=True)
    print(line, flush=True)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"\nArchive shadow: `{line}`\n")


def checkout(root: Path) -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def preflight(root: Path, release: Path) -> int:
    sys.path.insert(0, str(root / "Scripts"))
    import brilliancy_auto_publication as auto
    import build_brilliancies
    import validate_brilliancies

    base = checkout(root)
    manifest_digest = auto.digest(release / "release.json")
    rows = auto.validate_release(release, base, root=root, allowed=auto.allowed, receipt=auto.RECEIPT)
    if not any(x.get("sha256") != x["baseSha256"] for x in rows):
        report(status="unchanged", base=base)
        return 0
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", str(ARCHIVE),
         str(REGISTRY), str(MANUAL), str(APPROVED)], cwd=root, text=True
    ).strip():
        raise ValueError("SHADOW_REFERENCE_DIRTY")

    with tempfile.TemporaryDirectory(prefix="brilliancy-archive-shadow-") as folder:
        scratch = Path(folder)
        archives = scratch / ARCHIVE
        archives.parent.mkdir(parents=True)
        archives.symlink_to(root / ARCHIVE, target_is_directory=True)
        registry = scratch / REGISTRY
        registry.parent.mkdir(parents=True)
        registry.symlink_to(root / REGISTRY)
        shutil.copytree(root / MANUAL, scratch / MANUAL)
        if (root / APPROVED).is_dir():
            shutil.copytree(root / APPROVED, scratch / APPROVED)
        else:
            (scratch / APPROVED).mkdir(parents=True)
        for row in rows:
            target = scratch / row["path"]
            if row["operation"] == "delete":
                target.unlink(missing_ok=True)
            else:
                shutil.copyfile(release / row["path"], target)
        token = identity(root, scratch / APPROVED)
        # This is a reference only until the downstream rebuild verifies it.
        if output := os.getenv("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as stream:
                stream.write(f"reference={token}\n")
        report(status="reference_unconfirmed", base=base, artifact=manifest_digest, reference=token)
        try:
            built = build_brilliancies.build(scratch)
            valid = validate_brilliancies.validate_brilliancies(
                scratch, expected_snapshot=built["snapshotId"])
        except (ValueError, RuntimeError) as error:
            # Do not print raw archives, names, paths or unexpected exception payloads.
            code = re.match(r"[A-Z][A-Z_0-9]+", str(error))
            report(status="candidate_rejected", code=code[0] if code else type(error).__name__)
            return 1
        if identity(root, scratch / APPROVED) != token:
            raise ValueError("SHADOW_REFERENCE_CHANGED")
        report(status="candidate_pass", valid=valid["validItems"])
    return 0


def compare(root: Path, reference: str, requested: str) -> None:
    actual = checkout(root)
    snapshot = json.loads((root / "docs/data/snapshot.json").read_bytes())
    if (not re.fullmatch(r"[0-9a-f]{64}", reference) or requested != actual
            or snapshot.get("inputCommit") != actual):
        report(status="not_comparable", requested=requested, actual=actual)
        return
    digest = identity(root)
    report(status="reference_matches_rebuild" if digest == reference else "reference_differs",
           actual=actual, snapshot=snapshot["snapshotId"], reference=reference, rebuilt=digest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("preflight").add_argument("release", type=Path)
    verify = cmd.add_parser("compare")
    verify.add_argument("--reference", required=True)
    verify.add_argument("--requested", required=True)
    args = parser.parse_args()
    try:
        if args.command == "preflight":
            return preflight(args.root.resolve(), args.release.resolve())
        compare(args.root.resolve(), args.reference, args.requested)
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report(status="shadow_unavailable", error=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
