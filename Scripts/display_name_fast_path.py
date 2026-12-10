"""Opt-in local reuse for one display-only correction in a verified release."""
from __future__ import annotations

import copy
import csv
import hashlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

import brilliancy_archive as archive
import build_player_facts as facts
import build_static_player_pgn as pgn
from canonical_player_facts import load_fact_dataset, manifest_reference, sha256_file
from stable_json import write_json

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path("docs/data/snapshot.json")
REGISTRY = Path("docs/data/registry/players.json")
CORRECTIONS = Path("data/community/name-corrections.csv")
DETAILS = Path("docs/data/index/by-player")
PGNS = Path("docs/data/pgn/by-player")
REVIEW = Path("data/generated/game-result-review.json")
DATASETS = tuple((Path(f"data/generated/player-{kind}-facts/manifest.json"), f"player-{kind}-facts")
                 for kind in ("event", "game"))
PRESENTATION = {"displayName", "chineseName", "aliases"}
NAME_FIELDS = ("displayName", "chineseName", "name", "pinyin")


class NotEligible(ValueError):
    """Unproven reuse. Safe to fall back before any outputs have changed."""


def require(condition, reason):
    if not condition:
        raise NotEligible(reason)


def read(path):
    return json.loads(path.read_bytes())


def registry_map(rows):
    require(isinstance(rows, list), "registry schema changed")
    indexed = {}
    for row in rows:
        require(isinstance(row, dict), "invalid registry row")
        fid = str(row.get("fideID", ""))
        require(re.fullmatch(r"[0-9]+", fid) is not None and fid not in indexed,
                "missing or duplicate FIDE ID")
        indexed[fid] = row
    return indexed


def identity_keys(row):
    aliases = row.get("aliases") or []
    require(isinstance(aliases, list) and all(isinstance(x, str) for x in aliases), "invalid aliases")
    fields = [row.get(k) for k in NAME_FIELDS] + aliases
    require(all(v is None or isinstance(v, str) for v in fields), "invalid identity fields")
    return {key for value in fields if (key := pgn.normalize_key(value))}


def display_edit(before, after):
    a, b = registry_map(before), registry_map(after)
    require(a.keys() == b.keys(), "FIDE IDs changed")
    dirty = [fid for fid in a if a[fid] != b[fid]]
    require(len(dirty) == 1, "expected exactly one changed registry row")
    fid = dirty[0]
    old, new = a[fid], b[fid]
    require(old.get("displayName") != new.get("displayName"), "display name did not change")
    require({k: v for k, v in old.items() if k not in PRESENTATION} ==
            {k: v for k, v in new.items() if k not in PRESENTATION}, "non-display registry fields changed")
    require(identity_keys(old) == identity_keys(new), "normalized identity keys changed")
    return fid


def changed_correction(before, after, fid):
    def rows(path):
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            require("fide_id" in (reader.fieldnames or []), "invalid correction CSV")
            result = {}
            for row in reader:
                key = row.get("fide_id")
                require(re.fullmatch(r"[0-9]+", key or "") is not None and key not in result
                        and None not in row and all(v is not None for v in row.values()),
                        "invalid or duplicate correction row")
                result[key] = row
            return reader.fieldnames, result
    a_fields, a = rows(before)
    b_fields, b = rows(after)
    require(a_fields == b_fields and fid in b and
            {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)} == {fid},
            "expected exactly one reviewed correction for the same FIDE ID")


def tree(root, directory, pattern="**/*", *, excluded=()):
    """Exact relative paths, sizes, and bodies; never follow links as proof."""
    entries = {}
    for path in sorted((root / directory).glob(pattern)):
        rel = path.relative_to(root)
        if rel in excluded:
            continue
        require(not path.is_symlink(), "input or retained output contains a symbolic link")
        if path.is_file():
            entries[rel] = (path.stat().st_size, sha256_file(path))
    return entries


def strict_receipt_row(receipt, baseline, relative):
    matched = [row for row in receipt.get("outputs", ()) if row.get("path") == relative.as_posix()]
    require(len(matched) == 1, "prior snapshot output receipt missing or ambiguous")
    path = baseline / relative
    require(path.is_file() and not path.is_symlink() and
            matched[0].get("bytes") == path.stat().st_size and
            matched[0].get("sha256") == sha256_file(path), "prior snapshot output checksum mismatch")


def archive_rows(root, fingerprints, games):
    # matching_games' effective search scope is the fingerprint set and optional
    # set of move signatures. Identical scopes and archive bodies may be reused.
    signatures = (frozenset(archive.move_signature(" ".join(g["movesSan"])) for g in games)
                  if games and all(g.get("movesSan") for g in games) else None)
    return (root.resolve(), frozenset(fingerprints), signatures)


class ArchiveMemo:
    def __init__(self, match=archive.matching_games):
        self.match = match
        self.entry = None
        self.hits = 0

    def __call__(self, root, fingerprints, games=None):
        if not fingerprints:
            return self.match(root, fingerprints, games)
        key = archive_rows(root, fingerprints, games)
        inputs = tree(root, PGNS, "fide-*/all.pgn")
        if self.entry and self.entry[:2] == (key, inputs):
            self.hits += 1
            return copy.deepcopy(self.entry[2])
        value = self.match(root, fingerprints, games)
        if inputs != tree(root, PGNS, "fide-*/all.pgn"):
            raise RuntimeError("brilliancy archive changed while being read")
        self.entry = key, inputs, copy.deepcopy(value)
        return value


@dataclass
class ReusePlan:
    fid: str
    baseline_sid: str
    inputs: list
    datasets: list
    review: dict
    detail_paths: list[Path]
    memo: ArchiveMemo | None = None

    @classmethod
    def prepare(cls, baseline: Path, expected_hash: str, sid: str):
        require(baseline.is_dir() and baseline.resolve() != ROOT, "baseline must be a separate release checkout")
        require(re.fullmatch(r"[0-9a-f]{64}", expected_hash) is not None, "baseline SHA-256 required")
        for root in (ROOT, baseline):
            require(not (root / SNAPSHOT).is_symlink() and sha256_file(root / SNAPSHOT) == expected_hash,
                    "baseline snapshot receipt changed")
        receipt = read(baseline / SNAPSHOT)
        old = receipt["snapshotId"]
        require(isinstance(old, str) and old and old != sid, "a fresh snapshot ID is required")
        strict_receipt_row(receipt, baseline, REGISTRY)
        fid = display_edit(read(baseline / REGISTRY), read(ROOT / REGISTRY))
        changed_correction(baseline / CORRECTIONS, ROOT / CORRECTIONS, fid)

        for directory in ("data/community", "data/manual", "data/generated/brilliancies-approved"):
            require(tree(ROOT, directory, excluded={CORRECTIONS}) ==
                    tree(baseline, directory, excluded={CORRECTIONS}), f"{directory} inputs changed")
        # Changes to a fact or projection algorithm invalidate reuse of an old
        # release. Ignore only this opt-in adapter and its orchestration entry.
        excluded = {Path("Scripts") / x for x in ("display_name_fast_path.py", "build_release_snapshot.py")}
        require(tree(ROOT, "Scripts", "*.py", excluded=excluded) ==
                tree(baseline, "Scripts", "*.py", excluded=excluded), "builder code changed")

        current = facts.input_contract()
        current_nonregistry = [x for x in current if x["label"] != "registry"]
        size = (baseline / REGISTRY).stat().st_size
        row = f"{REGISTRY.as_posix()}\0{sha256_file(baseline / REGISTRY)}\0{size}"
        prior_registry = {"label": "registry", "files": 1, "bytes": size,
                          "treeSha256": hashlib.sha256(row.encode("utf-8")).hexdigest()}
        datasets = []
        old_env = os.environ.pop("SNAPSHOT_ID", None)
        try:
            for relative, kind in DATASETS:
                strict_receipt_row(receipt, baseline, relative)
                strict_receipt_row(receipt, ROOT, relative)
                rows, manifest = load_fact_dataset(ROOT / relative, kind)
                require(manifest["snapshotId"] == old, "fact snapshot changed")
                require([x for x in manifest["inputs"] if x["label"] == "registry"] == [prior_registry],
                        "facts did not use the prior registry")
                require([x for x in manifest["inputs"] if x["label"] != "registry"] == current_nonregistry,
                        "canonical fact sources changed")
                datasets.append((relative, kind, rows, manifest["totals"]))
        finally:
            if old_env is not None:
                os.environ["SNAPSHOT_ID"] = old_env
        strict_receipt_row(receipt, baseline, REVIEW)
        strict_receipt_row(receipt, ROOT, REVIEW)
        review = read(ROOT / REVIEW)
        require(review["snapshotId"] == old, "result review snapshot changed")

        retained = tree(ROOT, DETAILS)
        pgn_files = tree(ROOT, PGNS)
        require(retained == tree(baseline, DETAILS) and pgn_files == tree(baseline, PGNS),
                "retained player detail or PGN bodies changed")
        profiles = pgn.load_profiles()
        links = {str(v) for game in datasets[1][2] for v in (game.get("playerFideIDs") or [])}
        require(fid in links and not (links - profiles.keys()), "invalid player links in the prior facts")
        detail_paths = sorted((ROOT / DETAILS).glob("fide-*.json"))
        require(links == {path.stem.removeprefix("fide-") for path in detail_paths}, "prior player coverage changed")
        packages = set()
        for path in detail_paths:
            obj = read(path)
            player = path.stem.removeprefix("fide-")
            require(obj["snapshotId"] == old and str(obj["player"]["fideID"]) == player,
                    "prior player detail has wrong snapshot or identity")
            for package in obj["packages"]:
                rel = Path("docs") / package["pgnPath"]
                require(rel.parent == PGNS / path.stem and
                        pgn_files.get(rel) == (package["pgnBytes"], package["sha256"]),
                        "retained PGN checksum disagrees with player detail")
                packages.add(rel)
        require(packages == pgn_files.keys(), "unexpected retained PGN files")
        return cls(fid, old, current, datasets, review, detail_paths)

    def write_facts(self, sid):
        for relative, kind, rows, totals in self.datasets:
            manifest = ROOT / relative
            facts.write_dataset(manifest.parent, kind, rows, self.inputs, totals)
            if load_fact_dataset(manifest, kind)[0] != rows:
                raise RuntimeError("restamped facts do not round-trip")
        write_json(ROOT / REVIEW, {**self.review, "snapshotId": sid}, indent=2)

    def project_player(self, sid):
        (event_path, event_kind, events, _), (game_path, game_kind, games, _) = self.datasets
        fact_contract = {
            label: manifest_reference(ROOT / path, manifest)
            for label, path, kind in (("playerEvents", event_path, event_kind), ("playerGames", game_path, game_kind))
            for _, manifest in [load_fact_dataset(ROOT / path, kind)]
        }
        for path in self.detail_paths:
            if path.stem != f"fide-{self.fid}":
                obj = read(path)
                obj.update(snapshotId=sid, generatedAt=pgn.now())
                pgn.write_json(path, obj)
        profiles = pgn.load_profiles()
        own = [{**game, "playerFideIDs": [self.fid]} for game in games if self.fid in (game.get("playerFideIDs") or ())]
        buckets = {}
        pgn.ingest_player_game_facts(buckets, {self.fid: profiles[self.fid]}, own, events)
        pgn.ensure_output_roots()
        pgn.write_outputs(buckets, dry_run=False, existing_packages={}, write_aggregates=False,
                          fact_contract=fact_contract)
        pgn.finalize_from_details(game_facts=games, fact_contract=fact_contract)

    def brilliancy_step(self, name, sid):
        from build_brilliancies import build
        from validate_brilliancies import validate_brilliancies
        if self.memo is None:
            self.memo = ArchiveMemo()
        original = archive.matching_games
        archive.matching_games = self.memo
        try:
            return (build if name == "build_brilliancies.py" else validate_brilliancies)(ROOT, sid)
        finally:
            archive.matching_games = original
