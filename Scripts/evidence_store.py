#!/usr/bin/env python3
"""Independent content-addressed private evidence store for ChessDB.

Decouples high-value raw source evidence from ``runs/`` rotation. Blobs are
gzip-compressed, deduplicated by SHA-256 of the uncompressed body, and indexed
in a local SQLite database outside the repository. Cache reuse never refreshes
original acquisition timestamps.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import gzip
import hashlib
import json
import os
import pathlib
import sqlite3
from typing import Any

from source_policy import local_state_root


RETENTION_DAYS: dict[str, int | None] = {
    "final-event": None,       # Long-term private retention
    "conflict": None,          # Long-term pinned until dispute resolved
    "live-intermediate": 60,   # Within 30-90 days
    "player-search": 90,       # 90 days
    "low-value": 14,           # Within 7-30 days
    "diagnostic-log": 60,      # Within 30-90 days
}


class EvidenceCorruptError(RuntimeError):
    """Raised when a stored blob fails SHA-256 or byte-length verification."""


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        stamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp.astimezone(dt.timezone.utc)


def default_store_root() -> pathlib.Path:
    return local_state_root() / "evidence-store"


def compute_expiry(retention_class: str, fetched_at: str) -> str | None:
    days = RETENTION_DAYS.get(retention_class, RETENTION_DAYS["live-intermediate"])
    if days is None:
        return None
    base = parse_iso(fetched_at) or now_utc()
    return (base + dt.timedelta(days=days)).replace(microsecond=0).isoformat()


class EvidenceStore:
    """Content-addressed gzip blob store with SQLite metadata index."""

    def __init__(self, root: pathlib.Path | None = None):
        self.root = (root if root is not None else default_store_root()).resolve()
        self.blobs_dir = self.root / "blobs"
        self.index_path = self.root / "index.sqlite"

    def _ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
            os.chmod(self.blobs_dir, 0o700)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        self._ensure_dirs()
        conn = sqlite3.connect(str(self.index_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS blobs (
                sha256 TEXT PRIMARY KEY,
                raw_bytes INTEGER NOT NULL,
                gz_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                page_kind TEXT NOT NULL,
                request_url TEXT NOT NULL,
                final_url TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                raw_bytes INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,
                parser_version TEXT,
                run_id TEXT,
                retention_class TEXT NOT NULL,
                expires_at TEXT,
                pinned_conflict INTEGER NOT NULL DEFAULT 0,
                meta_json TEXT,
                FOREIGN KEY(sha256) REFERENCES blobs(sha256)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ev_lookup ON records(source_type, target_id, page_kind, fetched_at)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_sha ON records(sha256)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_exp ON records(expires_at, pinned_conflict)")
        conn.commit()
        if self.index_path.exists():
            try:
                os.chmod(self.index_path, 0o600)
            except OSError:
                pass
        return conn

    def blob_path(self, sha256: str) -> pathlib.Path:
        return self.blobs_dir / sha256[:2] / f"{sha256}.bin.gz"

    def _write_blob(self, raw: bytes, sha256: str) -> tuple[pathlib.Path, int]:
        path = self.blob_path(sha256)
        if path.is_file():
            return path, path.stat().st_size
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        tmp = path.with_name(f".{sha256}.{os.getpid()}.tmp")
        with tmp.open("wb") as handle:
            with gzip.GzipFile(fileobj=handle, mode="wb", compresslevel=9, mtime=0) as gz:
                gz.write(raw)
        gz_bytes = tmp.stat().st_size
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path, gz_bytes

    def put(
        self,
        *,
        source_type: str,
        target_id: str,
        page_kind: str,
        body: bytes | str,
        request_url: str = "",
        final_url: str = "",
        fetched_at: str | None = None,
        parser_version: str = "",
        run_id: str = "",
        retention_class: str = "final-event",
        pinned_conflict: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        sha256 = hashlib.sha256(raw).hexdigest()
        raw_bytes = len(raw)
        effective_retention = retention_class if retention_class in RETENTION_DAYS else "final-event"
        effective_fetched = fetched_at or now_utc().isoformat()
        effective_final = final_url or request_url
        effective_request = request_url or effective_final
        expires_at = None if pinned_conflict else compute_expiry(effective_retention, effective_fetched)
        meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True) if meta else None

        _, gz_bytes = self._write_blob(raw, sha256)
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO blobs(sha256, raw_bytes, gz_bytes, created_at) VALUES (?, ?, ?, ?)",
                (sha256, raw_bytes, gz_bytes, now_utc().isoformat()),
            )
            # Avoid duplicating identical record facts; never refresh fetched_at
            # when an identical observation is already stored.
            existing = conn.execute(
                """
                SELECT id, fetched_at, retention_class, pinned_conflict, expires_at
                FROM records
                WHERE source_type = ? AND target_id = ? AND page_kind = ?
                  AND sha256 = ? AND request_url = ?
                ORDER BY fetched_at ASC
                LIMIT 1
                """,
                (source_type, str(target_id), page_kind, sha256, effective_request),
            ).fetchone()
            if existing is not None:
                rec_id, orig_fetched, orig_ret, orig_pin, orig_exp = existing
                new_pin = 1 if (orig_pin or pinned_conflict) else 0
                new_ret = (
                    "conflict" if new_pin else
                    "final-event" if (orig_ret == "final-event" or effective_retention == "final-event") else
                    orig_ret
                )
                new_exp = None if (new_pin or new_ret == "final-event") else orig_exp
                if (new_pin, new_ret, new_exp) != (orig_pin, orig_ret, orig_exp):
                    conn.execute(
                        "UPDATE records SET retention_class = ?, pinned_conflict = ?, expires_at = ? WHERE id = ?",
                        (new_ret, new_pin, new_exp, rec_id),
                    )
                    conn.commit()
                return {
                    "recordId": rec_id,
                    "sha256": sha256,
                    "rawBytes": raw_bytes,
                    "gzBytes": gz_bytes,
                    "fetchedAt": orig_fetched,
                    "deduplicated": True,
                }
            cur = conn.execute(
                """
                INSERT INTO records (
                    source_type, target_id, page_kind, request_url, final_url,
                    sha256, raw_bytes, fetched_at, parser_version, run_id,
                    retention_class, expires_at, pinned_conflict, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_type,
                    str(target_id),
                    page_kind,
                    effective_request,
                    effective_final,
                    sha256,
                    raw_bytes,
                    effective_fetched,
                    parser_version or None,
                    run_id or None,
                    effective_retention,
                    expires_at,
                    1 if pinned_conflict else 0,
                    meta_json,
                ),
            )
            conn.commit()
            return {
                "recordId": cur.lastrowid,
                "sha256": sha256,
                "rawBytes": raw_bytes,
                "gzBytes": gz_bytes,
                "fetchedAt": effective_fetched,
                "deduplicated": False,
            }

    def read_blob(self, sha256: str, expected_raw_bytes: int | None = None) -> bytes:
        path = self.blob_path(sha256)
        if not path.is_file():
            raise EvidenceCorruptError(f"missing blob for {sha256}")
        try:
            raw = gzip.decompress(path.read_bytes())
        except (OSError, EOFError) as exc:
            raise EvidenceCorruptError(f"unreadable gzip blob for {sha256}: {exc}") from exc
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != sha256:
            raise EvidenceCorruptError(f"sha256 mismatch for {sha256}: got {actual_sha}")
        if expected_raw_bytes is not None and len(raw) != int(expected_raw_bytes):
            raise EvidenceCorruptError(f"size mismatch for {sha256}: got {len(raw)}, expected {expected_raw_bytes}")
        return raw

    def get_latest(
        self,
        source_type: str,
        target_id: str,
        page_kind: str,
        *,
        expected_request_url: str | None = None,
        max_age_seconds: int | None = None,
        now: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        if not self.index_path.exists():
            return None
        params: list[Any] = [source_type, str(target_id), page_kind]
        url_clause = ""
        if expected_request_url:
            url_clause = "AND request_url = ?"
            params.append(expected_request_url)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT sha256, raw_bytes, request_url, final_url, fetched_at,
                       parser_version, run_id, retention_class, pinned_conflict
                FROM records
                WHERE source_type = ? AND target_id = ? AND page_kind = ? {url_clause}
                ORDER BY fetched_at DESC, id DESC
                LIMIT 1
                """,
                tuple(params),
            ).fetchone()
        if row is None:
            return None
        sha256, raw_bytes, req_url, final_url, fetched_at, parser_ver, run_id, ret_cls, pinned = row
        if max_age_seconds is not None:
            stamp = parse_iso(fetched_at)
            ref = now or now_utc()
            if stamp is None or (ref - stamp).total_seconds() >= max_age_seconds:
                return None
        body = self.read_blob(sha256, raw_bytes)
        return {
            "body": body,
            "sha256": sha256,
            "bytes": raw_bytes,
            "requestURL": req_url,
            "url": final_url,
            "fetchedAt": fetched_at,
            "parserVersion": parser_ver,
            "runId": run_id,
            "retentionClass": ret_cls,
            "pinnedConflict": bool(pinned),
        }

    def pin_conflict(self, source_type: str, target_id: str, page_kind: str = "") -> int:
        if not self.index_path.exists():
            return 0
        with contextlib.closing(self._connect()) as conn:
            if page_kind:
                cur = conn.execute(
                    """
                    UPDATE records SET pinned_conflict = 1, retention_class = 'conflict', expires_at = NULL
                    WHERE source_type = ? AND target_id = ? AND page_kind = ?
                    """,
                    (source_type, str(target_id), page_kind),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE records SET pinned_conflict = 1, retention_class = 'conflict', expires_at = NULL
                    WHERE source_type = ? AND target_id = ?
                    """,
                    (source_type, str(target_id)),
                )
            conn.commit()
            return cur.rowcount

    def promote_retention(
        self,
        source_type: str,
        target_id: str,
        retention_class: str = "final-event",
    ) -> int:
        """Promote non-pinned records (e.g. live-intermediate -> final-event)."""
        if not self.index_path.exists():
            return 0
        effective = retention_class if retention_class in RETENTION_DAYS else "final-event"
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, fetched_at FROM records
                WHERE source_type = ? AND target_id = ? AND pinned_conflict = 0
                  AND retention_class != ?
                """,
                (source_type, str(target_id), effective),
            ).fetchall()
            if not rows:
                return 0
            for rec_id, fetched_at in rows:
                new_exp = compute_expiry(effective, fetched_at)
                conn.execute(
                    "UPDATE records SET retention_class = ?, expires_at = ? WHERE id = ?",
                    (effective, new_exp, rec_id),
                )
            conn.commit()
            return len(rows)

    def cleanup_expired(
        self,
        *,
        now: dt.datetime | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"recordsDeleted": 0, "blobsDeleted": 0, "bytesReclaimed": 0, "dryRun": dry_run}
        cutoff = (now or now_utc()).replace(microsecond=0).isoformat()
        with contextlib.closing(self._connect()) as conn:
            expired = conn.execute(
                """
                SELECT id, sha256 FROM records
                WHERE pinned_conflict = 0 AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (cutoff,),
            ).fetchall()
            expired_ids = [row[0] for row in expired]
            candidate_shas = sorted({row[1] for row in expired})
            blobs_deleted = 0
            bytes_reclaimed = 0
            if dry_run:
                expired_set = set(expired_ids)
                for sha in candidate_shas:
                    remaining = conn.execute(
                        "SELECT id FROM records WHERE sha256 = ?", (sha,)
                    ).fetchall()
                    if all(r[0] in expired_set for r in remaining):
                        p = self.blob_path(sha)
                        blobs_deleted += 1
                        bytes_reclaimed += p.stat().st_size if p.is_file() else 0
                return {
                    "recordsDeleted": len(expired_ids),
                    "blobsDeleted": blobs_deleted,
                    "bytesReclaimed": bytes_reclaimed,
                    "cutoff": cutoff,
                    "dryRun": True,
                }
            if expired_ids:
                conn.executemany("DELETE FROM records WHERE id = ?", [(rid,) for rid in expired_ids])
                for sha in candidate_shas:
                    refs = conn.execute("SELECT COUNT(*) FROM records WHERE sha256 = ?", (sha,)).fetchone()[0]
                    if refs == 0:
                        p = self.blob_path(sha)
                        if p.is_file():
                            bytes_reclaimed += p.stat().st_size
                            p.unlink()
                        conn.execute("DELETE FROM blobs WHERE sha256 = ?", (sha,))
                        blobs_deleted += 1
                conn.commit()
        return {
            "recordsDeleted": len(expired_ids),
            "blobsDeleted": blobs_deleted,
            "bytesReclaimed": bytes_reclaimed,
            "cutoff": cutoff,
            "dryRun": False,
        }

    def verify_integrity(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"ok": True, "blobsChecked": 0, "errors": []}
        errors: list[dict[str, str]] = []
        checked = 0
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute("SELECT sha256, raw_bytes, gz_bytes FROM blobs ORDER BY sha256").fetchall()
        for sha256, raw_bytes, gz_bytes in rows:
            checked += 1
            path = self.blob_path(sha256)
            try:
                self.read_blob(sha256, raw_bytes)
                if path.stat().st_size != int(gz_bytes):
                    raise EvidenceCorruptError(
                        f"gz_bytes mismatch for {sha256}: got {path.stat().st_size}, expected {gz_bytes}"
                    )
            except EvidenceCorruptError as exc:
                errors.append({"sha256": sha256, "error": str(exc)})
        return {"ok": not errors, "blobsChecked": checked, "errors": errors}

    def stats(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {
                "root": str(self.root),
                "exists": False,
                "uniqueBlobs": 0,
                "records": 0,
                "logicalRawBytes": 0,
                "storedRawBytes": 0,
                "storedGzBytes": 0,
                "compressionRatio": 0.0,
                "dedupRatio": 0.0,
                "bySourceType": [],
                "byRetention": [],
            }
        with contextlib.closing(self._connect()) as conn:
            blob_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(gz_bytes), 0) FROM blobs"
            ).fetchone()
            rec_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(raw_bytes), 0) FROM records"
            ).fetchone()
            by_source = conn.execute(
                "SELECT source_type, COUNT(*), COALESCE(SUM(raw_bytes), 0) FROM records GROUP BY source_type ORDER BY source_type"
            ).fetchall()
            by_ret = conn.execute(
                "SELECT retention_class, pinned_conflict, COUNT(*), COALESCE(SUM(raw_bytes), 0) FROM records GROUP BY retention_class, pinned_conflict ORDER BY retention_class"
            ).fetchall()
        unique_blobs, stored_raw, stored_gz = int(blob_row[0]), int(blob_row[1]), int(blob_row[2])
        rec_count, logical_raw = int(rec_row[0]), int(rec_row[1])
        index_bytes = self.index_path.stat().st_size if self.index_path.exists() else 0
        return {
            "root": str(self.root),
            "exists": True,
            "uniqueBlobs": unique_blobs,
            "records": rec_count,
            "logicalRawBytes": logical_raw,
            "storedRawBytes": stored_raw,
            "storedGzBytes": stored_gz,
            "indexBytes": index_bytes,
            "compressionRatio": round(stored_gz / stored_raw, 4) if stored_raw else 0.0,
            "dedupRatio": round(stored_raw / logical_raw, 4) if logical_raw else 0.0,
            "bySourceType": [
                {"sourceType": r[0], "records": int(r[1]), "rawBytes": int(r[2])}
                for r in by_source
            ],
            "byRetention": [
                {"retentionClass": r[0], "pinnedConflict": bool(r[1]), "records": int(r[2]), "rawBytes": int(r[3])}
                for r in by_ret
            ],
        }

    def backfill_from_runs(self, runs_root: pathlib.Path) -> dict[str, Any]:
        """Import existing raw .html.gz evidence from runs/ with zero network access."""
        imported = 0
        deduplicated = 0
        errors: list[str] = []
        if not runs_root.is_dir():
            return {"imported": 0, "deduplicated": 0, "errors": ["runs_root_missing"]}
        for run_dir in sorted(p for p in runs_root.iterdir() if p.is_dir()):
            run_id = run_dir.name
            cr_root = run_dir / "raw" / "chess-results"
            if cr_root.is_dir():
                for event_dir in sorted(p for p in cr_root.glob("tnr*") if p.is_dir()):
                    tid = event_dir.name[3:]
                    pages_meta: dict[str, Any] = {}
                    meta_file = event_dir / "pages.json"
                    if meta_file.is_file():
                        try:
                            pages_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            pages_meta = {}
                    for gz_file in sorted(event_dir.glob("*.html.gz")):
                        kind = gz_file.name[:-len(".html.gz")]
                        meta = pages_meta.get(kind) or {}
                        try:
                            raw = gzip.decompress(gz_file.read_bytes())
                        except (OSError, EOFError) as exc:
                            errors.append(f"{run_id}/tnr{tid}/{kind}: {exc}")
                            continue
                        fetched_at = meta.get("fetchedAt") or dt.datetime.fromtimestamp(
                            gz_file.stat().st_mtime, tz=dt.timezone.utc
                        ).replace(microsecond=0).isoformat()
                        res = self.put(
                            source_type="chess-results-event",
                            target_id=tid,
                            page_kind=kind,
                            body=raw,
                            request_url=str(meta.get("requestURL") or ""),
                            final_url=str(meta.get("url") or ""),
                            fetched_at=fetched_at,
                            run_id=run_id,
                            retention_class="final-event",
                        )
                        if res["deduplicated"]:
                            deduplicated += 1
                        else:
                            imported += 1
                ps_dir = cr_root / "player-search"
                if ps_dir.is_dir():
                    for gz_file in sorted(ps_dir.glob("*.html.gz")):
                        stem = gz_file.name[:-len(".html.gz")]
                        target = stem[4:] if stem.startswith("fide") else stem
                        try:
                            raw = gzip.decompress(gz_file.read_bytes())
                        except (OSError, EOFError) as exc:
                            errors.append(f"{run_id}/player-search/{stem}: {exc}")
                            continue
                        fetched_at = dt.datetime.fromtimestamp(
                            gz_file.stat().st_mtime, tz=dt.timezone.utc
                        ).replace(microsecond=0).isoformat()
                        res = self.put(
                            source_type="chess-results-player-search",
                            target_id=target,
                            page_kind="search-result",
                            body=raw,
                            fetched_at=fetched_at,
                            run_id=run_id,
                            retention_class="player-search",
                        )
                        if res["deduplicated"]:
                            deduplicated += 1
                        else:
                            imported += 1
                chn_file = cr_root / "chn.html.gz"
                if chn_file.is_file():
                    try:
                        raw = gzip.decompress(chn_file.read_bytes())
                        fetched_at = dt.datetime.fromtimestamp(
                            chn_file.stat().st_mtime, tz=dt.timezone.utc
                        ).replace(microsecond=0).isoformat()
                        res = self.put(
                            source_type="chess-results-directory",
                            target_id="CHN",
                            page_kind="fed-chn",
                            body=raw,
                            request_url="https://s3.chess-results.com/fed.aspx?lan=1&fed=CHN",
                            fetched_at=fetched_at,
                            run_id=run_id,
                            retention_class="live-intermediate",
                        )
                        if res["deduplicated"]:
                            deduplicated += 1
                        else:
                            imported += 1
                    except (OSError, EOFError) as exc:
                        errors.append(f"{run_id}/chn.html.gz: {exc}")
        return {"imported": imported, "deduplicated": deduplicated, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage the private ChessDB evidence store.")
    parser.add_argument("--root", type=pathlib.Path, default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    bf = sub.add_parser("backfill")
    bf.add_argument("--runs-root", type=pathlib.Path, default=None)
    sub.add_parser("verify")
    sub.add_parser("stats")
    cl = sub.add_parser("cleanup")
    cl.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    store = EvidenceStore(args.root)
    if args.cmd == "backfill":
        runs_root = args.runs_root or (local_state_root() / "runs")
        print(json.dumps(store.backfill_from_runs(runs_root), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "verify":
        res = store.verify_integrity()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if args.cmd == "stats":
        print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "cleanup":
        print(json.dumps(store.cleanup_expired(dry_run=not args.apply), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
