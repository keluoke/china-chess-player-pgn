"""Store validated local release upserts in small, immutable R2 objects.

Only the existing release manifest crosses GitHub's Git Database API. Ingest
reconstructs a synthetic candidate in a private Git index and then applies the
standard local-release validator; it never fetches a source website.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tempfile

import run_manager

FIELD = "r2Transport"
PREFIX = "local-release-delivery/v1/sha256/"
CHUNK_SIZE = 256 * 1024
MAX_BYTES = 512 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def connect():
    import boto3
    from botocore.config import Config
    from upload_bulk_to_r2 import load_secrets

    config = load_secrets()
    keys = ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    for key in keys:
        if not config.get(key):
            raise ValueError(f"R2_CONFIG_MISSING: {key}")
    if config["R2_BUCKET"] != "chess-data" or not re.fullmatch(
        r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com/?", config["R2_ENDPOINT"]
    ):
        raise ValueError("R2_CONFIG_INVALID: expected the production S3 endpoint and bucket")
    return boto3.client(
        "s3", endpoint_url=config["R2_ENDPOINT"],
        aws_access_key_id=config["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=config["R2_SECRET_ACCESS_KEY"],
        region_name="auto", config=Config(
            connect_timeout=8, read_timeout=20, retries={"mode": "standard", "total_max_attempts": 3},
            proxies={},
        ),
    ), config["R2_BUCKET"]


def read_chunk(client, bucket: str, sha: str, size: int, *, allow_missing: bool = False) -> bytes | None:
    try:
        response = client.get_object(Bucket=bucket, Key=PREFIX + sha)
    except Exception as err:
        status = getattr(err, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
        if allow_missing and status == 404:
            return None
        raise
    body = response["Body"]
    try:
        if response.get("ContentLength") != size:
            raise ValueError("R2_RELEASE_HASH_MISMATCH: chunk length")
        data = body.read(size + 1)
        if len(data) != size or digest(data) != sha:
            raise ValueError("R2_RELEASE_HASH_MISMATCH: chunk digest")
        return data
    finally:
        body.close()


def upload(prepared, client, bucket: str) -> dict:
    if sum(item.get("bytes", 0) for item, data, _ in prepared if data is not None) > MAX_BYTES:
        raise ValueError("R2_RELEASE_TOO_LARGE")
    entries = {}
    verified: set[str] = set()
    for item, data, _ in prepared:
        if data is None:
            continue
        if len(data) != item["bytes"] or digest(data) != item["sha256"]:
            raise ValueError("R2_RELEASE_HASH_MISMATCH: candidate")
        chunks = []
        for offset in range(0, len(data), CHUNK_SIZE):
            chunk = data[offset:offset + CHUNK_SIZE]
            sha = digest(chunk)
            chunks.append(sha)
            if sha in verified:
                continue
            if read_chunk(client, bucket, sha, len(chunk), allow_missing=True) is None:
                client.put_object(Bucket=bucket, Key=PREFIX + sha, Body=chunk)
                read_chunk(client, bucket, sha, len(chunk))
            verified.add(sha)
        entries[item["path"]] = chunks
    return {"version": 1, "chunkSize": CHUNK_SIZE, "files": entries}


def validate_pointer(payload: dict, files: list[dict]) -> dict:
    pointer = payload.get(FIELD)
    if not isinstance(pointer, dict) or set(pointer) != {"version", "chunkSize", "files"} or (
        pointer["version"] != 1 or pointer["chunkSize"] != CHUNK_SIZE
    ):
        raise ValueError("R2_RELEASE_POINTER_INVALID")
    wanted = {item["path"]: item["bytes"] for item in files if item["operation"] == "upsert"}
    refs = pointer["files"]
    if not isinstance(refs, dict) or set(refs) != set(wanted) or sum(wanted.values()) > MAX_BYTES:
        raise ValueError("R2_RELEASE_POINTER_INVALID: paths or byte budget")
    for path, size in wanted.items():
        chunks = refs[path]
        if not isinstance(chunks, list) or len(chunks) != (size + CHUNK_SIZE - 1) // CHUNK_SIZE or any(
            not isinstance(sha, str) or not SHA256.fullmatch(sha) for sha in chunks
        ):
            raise ValueError("R2_RELEASE_POINTER_INVALID: invalid chunk list")
    return refs


def materialize(repo: pathlib.Path, source: str, client=None, bucket: str | None = None) -> str:
    show = run_manager.git(repo, "show", f"{source}:{run_manager.MANIFEST_PATH}").stdout
    payload = json.loads(show)
    if FIELD not in payload:
        return source
    files = run_manager.validate_manifest(payload)
    refs = validate_pointer(payload, files)
    ancestry = run_manager.git(repo, "rev-list", "--parents", "-n", "1", source).stdout.decode().split()
    if len(ancestry) != 2 or payload.get("deliveryBaseCommit") != ancestry[1]:
        raise ValueError("R2_RELEASE_POINTER_INVALID: wrong parent")
    parent = ancestry[1]
    changed = run_manager.git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", parent, source).stdout
    if changed != run_manager.MANIFEST_PATH.encode() + b"\0":
        raise ValueError("R2_RELEASE_POINTER_INVALID: transport commit may only change the manifest")
    if client is None:
        client, bucket = connect()

    # The Git object store and private index are the only writes before the
    # original manifest/three-way checks. The published manifest stays intact.
    with tempfile.TemporaryDirectory(prefix="release-candidate-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(pathlib.Path(tmp) / "index"),
               "GIT_AUTHOR_NAME": "release transport", "GIT_AUTHOR_EMAIL": "release@localhost",
               "GIT_COMMITTER_NAME": "release transport", "GIT_COMMITTER_EMAIL": "release@localhost"}

        def git(*args, data=None):
            return subprocess.run(["git", *args], cwd=repo, input=data, capture_output=True,
                                  check=True, env=env).stdout.strip()

        git("read-tree", parent)
        updates = bytearray()
        for item in files:
            path = item["path"]
            path_bytes = path.encode("utf-8")
            if item["operation"] == "delete":
                updates.extend(b"0 " + b"0" * len(parent) + b"\t" + path_bytes + b"\0")
                continue
            with tempfile.TemporaryFile() as candidate:
                whole = hashlib.sha256()
                size = item["bytes"]
                for i, sha in enumerate(refs[path]):
                    chunk = read_chunk(client, bucket, sha, min(CHUNK_SIZE, size - CHUNK_SIZE * i))
                    candidate.write(chunk)
                    whole.update(chunk)
                if candidate.tell() != size or whole.hexdigest() != item["sha256"]:
                    raise ValueError("R2_RELEASE_HASH_MISMATCH: reconstructed candidate")
                candidate.seek(0)
                oid = subprocess.run(
                    ["git", "hash-object", "-w", "--stdin"], cwd=repo, stdin=candidate,
                    capture_output=True, env=env, check=True,
                ).stdout.strip()
            updates.extend(b"100644 " + oid + b"\t" + path_bytes + b"\0")
        oid = git("hash-object", "-w", "--stdin", data=show)
        updates.extend(b"100644 " + oid + b"\t" + run_manager.MANIFEST_PATH.encode() + b"\0")
        git("update-index", "-z", "--index-info", data=updates)
        tree = git("write-tree").decode()
        return git("commit-tree", tree, "-p", parent, data=b"Validated R2 transport candidate\n").decode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=pathlib.Path, required=True)
    parser.add_argument("--source-ref", required=True)
    args = parser.parse_args()
    print(materialize(args.repo, args.source_ref))


if __name__ == "__main__":
    main()
