"""Offline tests for P2A-1 shadow discovery (zero network, deterministic, zero prod writes)."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Scripts"))
sys.path.insert(0, str(ROOT / "Scripts/local"))

import evidence_store  # noqa: E402
import p2a_shadow_discovery as shadow  # noqa: E402


class P2A1ShadowDiscoveryTests(unittest.TestCase):
    def test_deterministic_aggregate_detection_and_zero_network_zero_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ev = evidence_store.EvidenceStore(root / "ev")
            # Insert a synthetic keyword HTML with Daqing 1517116 aggregate roster
            html_kw = """
            <html><body><table>
              <tr><td><a href="tnr1517116.aspx?lan=1">2026年全国国际象棋棋协大师赛（大庆站）男子一级棋士组全部名单</a></td><td>CHN</td></tr>
              <tr><td><a href="tnr1503822.aspx?lan=1">2026年全国国际象棋棋协大师赛（吉安站）男子一级棋士组全部名单</a></td><td>CHN</td></tr>
              <tr><td><a href="tnr900001.aspx?lan=1">2026 Test Open Championship</a></td><td>CHN</td></tr>
            </table></body></html>
            """
            # Temporarily point FROZEN_SOURCES at our synthetic blob hash
            sha_kw = hashlib.sha256(html_kw.encode("utf-8")).hexdigest()
            ev.put(
                source_type="chess-results-directory",
                target_id="TurnierSuche",
                page_kind="r2-keyword",
                body=html_kw,
                retention_class="player-search",
            )
            pub_path = root / "public-events.json"
            pub_path.write_text(json.dumps({
                "snapshotId": "snap-test",
                "events": [
                    {"tournamentID": "1517114", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（大庆站）男子一级棋士A组"},
                    {"tournamentID": "1504140", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（吉安站）男子一级棋士A组"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            pool_path = root / "pool.json"
            pool_path.write_text(json.dumps({"candidates": {}}), encoding="utf-8")
            cap_path = root / "cap.json"
            cap_path.write_text(json.dumps({"events": {}}), encoding="utf-8")
            ov_path = root / "overrides.csv"
            ov_path.write_text("tournament_id,action\n", encoding="utf-8")

            before_hashes = {p.name: shadow.file_sha256(p) for p in (pub_path, pool_path, cap_path, ov_path)}

            orig_sources = shadow.FROZEN_SOURCES
            orig_urlopen = urllib.request.urlopen

            def _forbid(*a, **kw):
                raise AssertionError("NETWORK_FORBIDDEN")

            shadow.FROZEN_SOURCES = [("r2-keyword", "r2-keyword", sha_kw, "synth")]
            urllib.request.urlopen = _forbid
            try:
                r1 = shadow.run_shadow(
                    ev_store=ev, public_events_path=pub_path, pool_path=pool_path,
                    capture_state_path=cap_path, overrides_path=ov_path, existing_due=100,
                )
                r2 = shadow.run_shadow(
                    ev_store=ev, public_events_path=pub_path, pool_path=pool_path,
                    capture_state_path=cap_path, overrides_path=ov_path, existing_due=100,
                )
            finally:
                shadow.FROZEN_SOURCES = orig_sources
                urllib.request.urlopen = orig_urlopen

            self.assertEqual(r1, r2)
            self.assertEqual(r1["networkRequests"], 0)
            self.assertEqual(r1["productionWrites"], 0)
            agg_ids = {c["tnr"] for c in r1["aggregateSamples"]}
            self.assertEqual(agg_ids, {"1517116", "1503822"})
            daqing = next(c for c in r1["aggregateSamples"] if c["tnr"] == "1517116")
            self.assertEqual(daqing["excludedReason"], "aggregate-roster-duplicate")
            self.assertIn("1517114", daqing["relatedGroups"])

            after_hashes = {p.name: shadow.file_sha256(p) for p in (pub_path, pool_path, cap_path, ov_path)}
            self.assertEqual(before_hashes, after_hashes)


if __name__ == "__main__":
    unittest.main()
