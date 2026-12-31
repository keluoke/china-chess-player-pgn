"""Offline regressions for ChessDB v0.3 P0 fixes (H09, H11, H12, telemetry)."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Scripts"))
sys.path.insert(0, str(ROOT / "Scripts/local"))

import evidence_store  # noqa: E402
import fetch_event_pgn as fep  # noqa: E402
import request_telemetry as rt  # noqa: E402
import run_manager  # noqa: E402
import sync_chess_results_event as sce  # noqa: E402


class H09FinalizationEncodingTests(unittest.TestCase):
    def test_bash32_braced_changed_has_no_surrogates_in_utf8_locale(self):
        # Reproduce the exact macOS /bin/bash UTF-8 variable-expansion bug.
        cmd_fixed = (
            'changed=" 2 files changed"; '
            'PUSH_SUMMARY="已投递 GitHub；待云端校验与上线确认（${changed}）"; '
            'printf "%s" "$PUSH_SUMMARY"'
        )
        out = subprocess.check_output(
            ["/bin/bash", "-c", cmd_fixed],
            env={"PATH": "/bin:/usr/bin", "LC_ALL": "en_US.UTF-8"},
        )
        decoded = out.decode("utf-8", errors="strict")
        self.assertIn("2 files changed）", decoded)

    def test_refresh_sh_has_no_unbraced_var_before_non_ascii(self):
        import re
        for path in (ROOT / "Scripts/local").glob("*.sh"):
            text = path.read_text(encoding="utf-8")
            matches = [
                f"{path.name}:{idx}:{m.group(0)}"
                for idx, line in enumerate(text.splitlines(), 1)
                for m in re.finditer(r"\$([A-Za-z_][A-Za-z0-9_]*)([^\x00-\x7f])", line)
            ]
            self.assertEqual(matches, [])

    def test_run_manager_sanitizes_diagnostic_surrogates_only(self):
        bad = "已投递 GitHub（\udcbc\udc89"
        self.assertEqual(run_manager.sanitize_diagnostic_text(bad), r"已投递 GitHub（\xbc\x89")
        self.assertEqual(run_manager.sanitize_diagnostic_text("正常中文"), "正常中文")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            with mock.patch.object(run_manager, "local_state_root", return_value=root):
                run_dir = run_manager.acquire("event-queue", os.getpid(), ["1478137"])
                finished = run_manager.finish(run_dir, 0, "ok", "", bad)
                self.assertEqual(finished["finalizationStatus"], "ok")
                self.assertEqual(finished["status"], "finished")
                self.assertNotIn("\udcbc", finished["message"])
                saved = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["finalizationStatus"], "ok")
                err = run_manager.record_error(run_dir, "deliver", "TEST", bad, hint=bad)
                self.assertNotIn("\udc89", err["message"])
                self.assertNotIn("\udc89", err["hint"])


class H11FideSupplementEligibilityTests(unittest.TestCase):
    def _write_detail(self, root: pathlib.Path, tid: str, fide_id: str | None, *, has_pgn: bool = False):
        payload = {
            "tournamentID": tid,
            "fideEventID": fide_id,
            "rounds": [{
                "round": 1,
                "pairings": [{
                    "board": "1",
                    "white": {"playerNo": "1", "name": "A, One", "fideID": "8600001"},
                    "black": {"playerNo": "2", "name": "B, Two", "fideID": "8600002"},
                    "result": "1-0",
                    "hasPGN": has_pgn,
                }],
            }],
        }
        p = root / f"tnr{tid}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")

    def test_eligibility_all_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            details = root / "details"
            archives = root / "archives"
            attempts = root / "attempts"
            details.mkdir()
            archives.mkdir()
            attempts.mkdir()
            self._write_detail(details, "1554627", "499622", has_pgn=False)
            self._write_detail(details, "1573407", "517573", has_pgn=False)
            self._write_detail(details, "1000001", None, has_pgn=False)
            self._write_detail(details, "1000002", "12345", has_pgn=True)
            self._write_detail(details, "1000003", "99999", has_pgn=False)
            (archives / "tnr1000002.pgn").write_text('[Event "x"]\n\n1. e4 e5 1-0\n', encoding="utf-8")
            (attempts / "tnr1000003.json").write_text(json.dumps({
                "status": "not-published",
                "errorCode": "FIDE_EVENT_PGN_NOT_PUBLISHED",
                "fideEventID": "99999",
            }), encoding="utf-8")
            with (
                mock.patch.object(fep, "EVENT_DETAILS", details),
                mock.patch.object(fep, "EVENT_PGN_ARCHIVE", archives),
                mock.patch.object(fep, "EVENT_ATTEMPT_ROOT", attempts),
            ):
                r1 = fep.pgn_source_eligibility("1554627")
                self.assertTrue(r1["eligible"])
                self.assertEqual(r1["reason"], "fide-supplement-eligible")
                self.assertEqual(r1["via"], "fide-event-id")

                r2 = fep.pgn_source_eligibility("1000001")
                self.assertFalse(r2["eligible"])
                self.assertEqual(r2["reason"], "source-omits-no-fide-id")

                r3 = fep.pgn_source_eligibility("1000002")
                self.assertFalse(r3["eligible"])
                self.assertEqual(r3["reason"], "archive-present")

                r4 = fep.pgn_source_eligibility("1000003")
                self.assertFalse(r4["eligible"])
                self.assertEqual(r4["reason"], "fide-not-published-cached")

                r5 = fep.pgn_source_eligibility("1000003", pgn_only=True)
                self.assertTrue(r5["eligible"])

    def test_process_event_fide_branches(self):
        sample_pgn = (
            '[Event "Test"]\n[Round "1"]\n[White "A, One"]\n[Black "B, Two"]\n'
            '[WhiteFideId "8600001"]\n[BlackFideId "8600002"]\n[Result "1-0"]\n\n1. e4 e5 1-0\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            details = root / "details"
            archives = root / "archives"
            out_root = root / "out"
            details.mkdir()
            archives.mkdir()
            self._write_detail(details, "1554627", "499622", has_pgn=False)
            with (
                mock.patch.object(fep, "EVENT_DETAILS", details),
                mock.patch.object(fep, "EVENT_PGN_ARCHIVE", archives),
                mock.patch.object(fep, "require_chess_results_publication"),
            ):
                # 1. FIDE publishes valid PGN
                with mock.patch.object(fep, "download_fide_event_pgn", return_value=sample_pgn):
                    res = fep.process_event("1554627", {"8600001"}, {}, out_root, False, False, full_archive=True)
                    self.assertEqual(res["status"], "ok")
                    self.assertEqual(res["archiveSource"], "fide-event-id")
                    self.assertEqual(res["fideEventID"], "499622")
                    self.assertTrue((archives / "tnr1554627.pgn").is_file())
                # 2. Existing archive reused without calling FIDE again
                with mock.patch.object(fep, "download_fide_event_pgn", side_effect=AssertionError("network")):
                    res = fep.process_event("1554627", {"8600001"}, {}, out_root, False, False, full_archive=True)
                    self.assertEqual(res["status"], "ok")
                # 3. FIDE explicitly has no PGN
                with mock.patch.object(fep, "download_fide_event_pgn", side_effect=fep.FidePGNNotPublished("none")):
                    res = fep.process_event("1554627", {"8600001"}, {}, out_root, True, False, full_archive=True)
                    self.assertEqual(res["status"], "source_unavailable")
                    self.assertEqual(res["error"], "FIDE_EVENT_PGN_NOT_PUBLISHED")
                # 4. FIDE network failure stays error
                with mock.patch.object(fep, "download_fide_event_pgn", side_effect=RuntimeError("SOURCE_NETWORK_FAILURE: timeout")):
                    res = fep.process_event("1554627", {"8600001"}, {}, out_root, True, False, full_archive=True)
                    self.assertEqual(res["status"], "error")
                    self.assertIn("SOURCE_NETWORK_FAILURE", res["error"])
                # 5. Strict validation mismatch rejected
                with (
                    mock.patch.object(fep, "download_fide_event_pgn", return_value=sample_pgn),
                    mock.patch.object(fep, "validate_fide_supplement", side_effect=ValueError("FIDE_PGN_RESULT_CONFLICT")),
                ):
                    res = fep.process_event("1554627", {"8600001"}, {}, out_root, True, False, full_archive=True)
                    self.assertEqual(res["status"], "error")
                    self.assertIn("FIDE_PGN_RESULT_CONFLICT", res["error"])


class H12EvidenceStoreTests(unittest.TestCase):
    def test_dedup_timestamp_preservation_integrity_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = evidence_store.EvidenceStore(pathlib.Path(tmp) / "ev")
            t1 = "2026-01-01T00:00:00+00:00"
            t2 = "2026-06-01T00:00:00+00:00"
            r1 = store.put(
                source_type="chess-results-event",
                target_id="123456",
                page_kind="starting-rank",
                body="<html>same</html>",
                request_url="https://s3.chess-results.com/tnr123456.aspx?art=0",
                fetched_at=t1,
                retention_class="final-event",
            )
            r2 = store.put(
                source_type="chess-results-event",
                target_id="123456",
                page_kind="starting-rank",
                body="<html>same</html>",
                request_url="https://s3.chess-results.com/tnr123456.aspx?art=0",
                fetched_at=t2,
                retention_class="final-event",
            )
            self.assertFalse(r1["deduplicated"])
            self.assertTrue(r2["deduplicated"])
            self.assertEqual(r2["fetchedAt"], t1)

            # Expirable player search vs pinned conflict sharing the same blob
            old = "2026-01-01T00:00:00+00:00"
            store.put(
                source_type="chess-results-player-search",
                target_id="8600001",
                page_kind="search-result",
                body="<html>temp</html>",
                fetched_at=old,
                retention_class="player-search",
            )
            store.put(
                source_type="chess-results-event",
                target_id="999",
                page_kind="round-1",
                body="<html>temp</html>",
                fetched_at=old,
                retention_class="conflict",
                pinned_conflict=True,
            )
            now = dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc)
            cleaned = store.cleanup_expired(now=now, dry_run=False)
            self.assertEqual(cleaned["recordsDeleted"], 1)
            self.assertEqual(cleaned["blobsDeleted"], 0)  # still referenced by pinned conflict!
            self.assertTrue(store.verify_integrity()["ok"])

            # Corrupt blob on disk must fail integrity and readback
            blob = store.blob_path(r1["sha256"])
            blob.write_bytes(b"corrupted-gzip")
            self.assertFalse(store.verify_integrity()["ok"])
            with self.assertRaises(evidence_store.EvidenceCorruptError):
                store.get_latest("chess-results-event", "123456", "starting-rank")

    def test_pagestore_offline_replay_after_run_dir_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ev = evidence_store.EvidenceStore(root / "ev")
            run1 = root / "run1"
            ps1 = sce.PageStore(run1, [], evidence_store=ev)
            ps1.save("1478137", "starting-rank", "https://s3.chess-results.com/tnr1478137.aspx", "<html>ok</html>")
            # Delete run1 completely; replay must succeed from evidence store alone!
            import shutil
            shutil.rmtree(run1)
            ps2 = sce.PageStore(None, [], offline=True, evidence_store=ev)
            loaded = ps2.load("1478137", "starting-rank")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded[0], "<html>ok</html>")


class TelemetryTests(unittest.TestCase):
    def test_http_and_stage_telemetry_and_url_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "telemetry.sqlite"
            self.assertEqual(rt.classify_url_kind("https://s3.chess-results.com/tnr1478137.aspx?lan=1&art=0&turdet=YES"), "tnr:turdet:art0")
            self.assertEqual(rt.classify_url_kind("https://s3.chess-results.com/SpielerSuche.aspx?lan=1&fide=8600001"), "player-search")
            rt.record_http_request(
                provider="chess-results",
                url="https://s3.chess-results.com/tnr1478137.aspx?lan=1&art=0&turdet=YES",
                purpose="event-detail:tournament-details",
                status_code=200,
                redirect_hops=1,
                byte_count=4096,
                elapsed_ms=120,
                outcome="ok",
                db_path=db,
            )
            rt.record_http_request(
                provider="chess-results",
                url="https://s3.chess-results.com/tnr1478137.aspx?lan=1&art=0",
                purpose="event-detail-cache",
                cache_hit=True,
                byte_count=4096,
                outcome="cache-hit",
                db_path=db,
            )
            rt.record_stage_event(
                stage="capture",
                status="complete",
                run_id="r1",
                target_id="1478137",
                db_path=db,
            )
            summary = rt.summarize(db)
            self.assertEqual(summary["totals"]["wireAttempts"], 1)
            self.assertEqual(summary["totals"]["redirectHops"], 1)
            self.assertEqual(summary["totals"]["cacheHits"], 1)
            self.assertEqual(summary["stageEvents"][0]["stage"], "capture")

    def test_r05_per_hop_wire_accounting_no_double_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "telemetry.sqlite"
            rt.record_http_request(
                provider="chess-results",
                url="https://chess-results.com/tnr1.aspx?art=0",
                status_code=302,
                redirect_hops=0,
                outcome="redirect",
                run_id="run-r05",
                logical_id="log-1",
                hop_index=0,
                db_path=db,
            )
            rt.record_http_request(
                provider="chess-results",
                url="https://s3.chess-results.com/tnr1.aspx?art=0",
                status_code=200,
                redirect_hops=0,
                byte_count=2048,
                outcome="ok",
                run_id="run-r05",
                logical_id="log-1",
                hop_index=1,
                db_path=db,
            )
            summary = rt.summarize(db)
            self.assertEqual(summary["totals"]["wireRequests"], 2)
            self.assertEqual(summary["totals"]["wireAttempts"], 2)
            self.assertEqual(summary["totals"]["logicalRequests"], 1)
            self.assertEqual(summary["totals"]["redirectHopRows"], 1)
            self.assertEqual(summary["totals"]["legacyUnexpandedRedirectHops"], 0)

    def test_r07_fide_not_published_ttl_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            details = root / "details"
            archives = root / "archives"
            attempts = root / "attempts"
            details.mkdir()
            archives.mkdir()
            attempts.mkdir()
            for tid, end_date, fide_id in [
                ("3001", "2026-12-28", "499001"),  # recent (<=14d) -> 48h TTL
                ("3002", "2026-11-01", "499002"),  # historical (>14d) -> 90d TTL
                ("3003", "2026-11-01", "499003"),  # failed -> always retryable
            ]:
                (details / f"tnr{tid}.json").write_text(json.dumps({
                    "tournamentID": tid,
                    "dateEnd": end_date,
                    "fideEventID": fide_id,
                    "rounds": [{"round": 1, "pairings": [{"white": {"playerNo": "1"}, "black": {"playerNo": "2"}, "hasPGN": False}]}],
                }), encoding="utf-8")
            (attempts / "tnr3001.json").write_text(json.dumps({
                "status": "not-published",
                "errorCode": "FIDE_EVENT_PGN_NOT_PUBLISHED",
                "fideEventID": "499001",
                "attemptedAt": "2026-12-27T00:00:00+00:00",
            }), encoding="utf-8")
            (attempts / "tnr3002.json").write_text(json.dumps({
                "status": "not-published",
                "errorCode": "FIDE_EVENT_PGN_NOT_PUBLISHED",
                "fideEventID": "499002",
                "attemptedAt": "2026-12-01T00:00:00+00:00",
            }), encoding="utf-8")
            (attempts / "tnr3003.json").write_text(json.dumps({
                "status": "fetch-failed",
                "errorCode": "SOURCE_NETWORK_FAILURE",
                "fideEventID": "499003",
                "attemptedAt": "2026-12-30T00:00:00+00:00",
            }), encoding="utf-8")
            now = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.timezone.utc)
            with (
                mock.patch.object(fep, "EVENT_DETAILS", details),
                mock.patch.object(fep, "EVENT_PGN_ARCHIVE", archives),
                mock.patch.object(fep, "EVENT_ATTEMPT_ROOT", attempts),
            ):
                r1 = fep.pgn_source_eligibility("3001", now=now)
                self.assertTrue(r1["eligible"])
                self.assertEqual(r1["reason"], "fide-not-published-recheck-due")
                r2 = fep.pgn_source_eligibility("3002", now=now)
                self.assertFalse(r2["eligible"])
                self.assertEqual(r2["reason"], "fide-not-published-cached")
                r3 = fep.pgn_source_eligibility("3003", now=now)
                self.assertTrue(r3["eligible"])
                self.assertEqual(r3["reason"], "fide-retry-eligible")

    def test_r08_evidence_promote_and_write_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ev = evidence_store.EvidenceStore(root / "ev")
            ev.put(
                source_type="chess-results-event",
                target_id="4001",
                page_kind="art1",
                body="<html>live</html>",
                retention_class="live-intermediate",
            )
            promoted = ev.promote_retention("chess-results-event", "4001", "final-event")
            self.assertEqual(promoted, 1)
            rec = ev.get_latest("chess-results-event", "4001", "art1")
            self.assertEqual(rec["retentionClass"], "final-event")
            ps = sce.PageStore(None, [], evidence_store=ev, retention_class="live-intermediate")
            with mock.patch.object(ev, "put", side_effect=OSError("disk full")):
                ps.save("4002", "art1", "https://s3.chess-results.com/tnr4002.aspx", "<html>x</html>")
            summary = rt.summarize(root / "telemetry" / "telemetry.sqlite")
            self.assertTrue(any(s["stage"] == "capture" and s["status"] == "evidence-warning" for s in summary["stageEvents"]))

    def test_r15_merge_event_payload_guards_shrinkage_and_downgrades(self):
        base_event = {
            "tournamentID": "1571719",
            "captureStatus": "complete",
            "fideEventID": "473232",
            "players": [
                {"playerNo": "1", "name": "A", "fideID": "8600001"},
                {"playerNo": "2", "name": "B", "fideID": "8600002"},
            ],
            "standings": [
                {"playerNo": "1", "rank": "1", "score": "1"},
                {"playerNo": "2", "rank": "2", "score": "0"},
            ],
            "rounds": [
                {
                    "round": 1,
                    "pairings": [{
                        "board": "1",
                        "white": {"playerNo": "1", "name": "A"},
                        "black": {"playerNo": "2", "name": "B"},
                        "result": "1-0",
                        "hasPGN": True,
                        "pgnURL": "https://s3.chess-results.com/p.pgn",
                    }],
                },
                {
                    "round": 2,
                    "pairings": [{
                        "board": "1",
                        "white": {"playerNo": "2", "name": "B"},
                        "black": {"playerNo": "1", "name": "A"},
                        "result": "0-1",
                        "hasPGN": False,
                    }],
                },
            ],
        }
        import copy
        # 1. Missing round (2 -> 1)
        f_round = copy.deepcopy(base_event)
        f_round["rounds"] = f_round["rounds"][:1]
        with self.assertRaises(sce.EventCaptureError) as ctx:
            sce.merge_event_payload(base_event, f_round)
        self.assertEqual(ctx.exception.code, "EVENT_DATA_REGRESSION")

        # 2. Same-count replaced pairing
        f_rep = copy.deepcopy(base_event)
        f_rep["rounds"][1]["pairings"][0]["white"]["playerNo"] = "1"
        f_rep["rounds"][1]["pairings"][0]["black"]["playerNo"] = "2"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base_event, f_rep)

        # 3. Result downgrade (1-0 -> *)
        f_res = copy.deepcopy(base_event)
        f_res["rounds"][0]["pairings"][0]["result"] = "*"
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base_event, f_res)

        # 4. Valid FIDE ID lost
        f_fid = copy.deepcopy(base_event)
        f_fid["players"][0]["fideID"] = ""
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base_event, f_fid)

        # 5. PGN link lost
        f_pgn = copy.deepcopy(base_event)
        f_pgn["rounds"][0]["pairings"][0]["hasPGN"] = False
        f_pgn["rounds"][0]["pairings"][0]["pgnURL"] = ""
        with self.assertRaises(sce.EventCaptureError):
            sce.merge_event_payload(base_event, f_pgn)

        # 6. Normal growth (2 -> 3) passes with changed=True
        f_grow = copy.deepcopy(base_event)
        f_grow["rounds"].append({"round": 3, "pairings": []})
        _, changed = sce.merge_event_payload(base_event, f_grow)
        self.assertTrue(changed)

        # 7. Unchanged re-run returns changed=False
        _, changed_same = sce.merge_event_payload(base_event, copy.deepcopy(base_event))
        self.assertFalse(changed_same)

        # 8. R28: bare allow_reviewed_revision=True is rejected; exact proof passes
        with self.assertRaises(sce.EventCaptureError) as ctx_bare:
            sce.merge_event_payload(base_event, f_round, allow_reviewed_revision=True)
        self.assertEqual(ctx_bare.exception.code, "REVIEWED_REVISION_PROOF_REQUIRED")
        regs_round = sce.check_event_regression(base_event, f_round)
        proof = {
            "tournamentID": base_event["tournamentID"],
            "baselineSha256": sce._canonical_event_sha256(base_event),
            "targetSha256": sce._canonical_event_sha256(f_round),
            "approvedDiffs": [
                {"kind": sce._diff_identity_key(d)[0], "key": sce._diff_identity_key(d)[1], "existing": d.get("existing"), "fresh": d.get("fresh")}
                for d in regs_round
            ],
            "reason": "verified correction",
            "reviewedBy": "maintainer",
            "sourceEvidence": "sha256:test",
        }
        _, changed_rev = sce.merge_event_payload(base_event, f_round, reviewed_revision=proof)
        self.assertTrue(changed_rev)

    def test_r17_stage_event_dedup_preserves_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = pathlib.Path(tmp) / "telemetry.sqlite"
            rt.record_stage_event(stage="capture", status="failed", run_id="r1", target_id="1571719", error_code="HTTP_404", db_path=db)
            rt.record_stage_event(stage="capture", status="failed", run_id="r1", target_id="1571719", error_code="HTTP_404", db_path=db)
            rt.record_stage_event(stage="capture", status="complete", run_id="r1", target_id="1571719", db_path=db)
            rt.record_stage_event(stage="capture", status="complete", run_id="r1", target_id="1571719", db_path=db)
            summary = rt.summarize(db)
            cap_total = sum(s["count"] for s in summary["stageEvents"] if s["stage"] == "capture")
            self.assertEqual(cap_total, 2)
            self.assertTrue(rt.has_stage_event(run_id="r1", stage="capture", target_id="1571719", db_path=db))


if __name__ == "__main__":
    unittest.main()
