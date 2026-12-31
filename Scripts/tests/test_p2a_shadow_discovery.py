"""Offline tests for P2A-1 shadow discovery (R25 + R26 hardened, zero network)."""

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
    def test_r25_school_regex_does_not_match_international(self) -> None:
        cat, _, _, _ = shadow.classify_candidate(
            '2nd "the Belt and Road" China International Chess Open',
            "domestic-tournament-search",
            "CHN",
            ["r2-chn-pgn-filter"],
            [],
        )
        self.assertNotEqual(cat, "school/class")
        cat_school, _, _, _ = shadow.classify_candidate(
            "2026 Beijing Primary School Chess Championship",
            "domestic-tournament-search",
            "CHN",
            ["chn-30d-fixed"],
            [],
        )
        self.assertEqual(cat_school, "school/class")

    def test_r25_aggregate_excludes_wrong_year_and_gender(self) -> None:
        public_events = [
            {"tournamentID": "1002736", "detailStatus": "published", "displayName": "2024年全国国际象棋棋协大师赛（大庆站）男子一级棋士A组"},
            {"tournamentID": "1517112", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（大庆站）男子一级棋士B组"},
            {"tournamentID": "1517114", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（大庆站）男子一级棋士A组"},
            {"tournamentID": "1517115", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（大庆站）女子一级棋士组"},
            {"tournamentID": "1233137", "detailStatus": "published", "displayName": "2025年全国国际象棋棋协大师赛（吉安站）男子一级棋士A组"},
            {"tournamentID": "1503823", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（吉安站）男子一级棋士B组"},
            {"tournamentID": "1503824", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（吉安站）男子一级棋士A组"},
            {"tournamentID": "1503825", "detailStatus": "published", "displayName": "2026年全国国际象棋棋协大师赛（吉安站）女子一级棋士组"},
        ]
        dq_hits, dq_excl = shadow.match_aggregate_related_groups(
            "2026年全国国际象棋棋协大师赛（大庆站）男子一级棋士组全部名单", "2026-10-23", public_events
        )
        self.assertEqual(dq_hits, ["1517112", "1517114"])
        self.assertTrue(any(x.startswith("1002736(") for x in dq_excl))
        self.assertTrue(any(x.startswith("1517115(") for x in dq_excl))

        ja_hits, ja_excl = shadow.match_aggregate_related_groups(
            "2026年全国国际象棋棋协大师赛（吉安站）男子一级棋士组全部名单", "2026-09-28", public_events
        )
        self.assertEqual(ja_hits, ["1503823", "1503824"])
        self.assertTrue(any(x.startswith("1233137(") for x in ja_excl))
        self.assertTrue(any(x.startswith("1503825(") for x in ja_excl))

    def test_r26_cannot_drain_flagged_when_inflow_ge_cap(self) -> None:
        sim = shadow.simulate_capacity(existing_due=100, new_eligible=50, daily_ordinary_cap=12, daily_new_inflow=12)
        self.assertFalse(sim["canDrain"])
        self.assertEqual(sim["estimatedDaysToDrainBaseline"], "cannot-drain")
        self.assertEqual(sim["estimatedDaysToDrainIfAllInjected"], "cannot-drain")

    def test_deterministic_shadow_federation_split_and_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ev = evidence_store.EvidenceStore(root / "ev")
            html_ov = """
            <html><body><table>
              <tr><th>Name</th><th>ID</th><th>FideID</th><th>Club</th><th>FED</th><th>Tournament</th><th>End-Date</th><th>Rk.</th><th>Rd.</th><th>n</th></tr>
              <tr><td>P1</td><td>12345</td><td>8600001</td><td>C</td><td>CHN</td><td><a href="tnr900010.aspx?lan=1">Overseas Open 2026</a></td><td>2026-12-20</td><td>1</td><td>7</td><td>20</td></tr>
              <tr><td>P2</td><td>54321</td><td>0</td><td>C</td><td>CHN</td><td><a href="tnr900011.aspx?lan=1">Local Rapid 2026</a></td><td>2026-12-21</td><td>2</td><td>7</td><td>20</td></tr>
            </table></body></html>
            """
            sha_ov = hashlib.sha256(html_ov.encode("utf-8")).hexdigest()
            ev.put(
                source_type="chess-results-player-search",
                target_id="SpielerSuche",
                page_kind="chn-overseas-30d",
                body=html_ov,
                retention_class="player-search",
            )
            pub_path = root / "public-events.json"
            pub_path.write_text(json.dumps({"snapshotId": "snap-test", "events": []}), encoding="utf-8")
            pool_path = root / "pool.json"
            pool_path.write_text(json.dumps({"candidates": {
                "900010": {"status": "pending", "date": "2026-12-20", "eventName": "Overseas Open"},
                "800001": {"status": "pending", "date": "2025-03-01", "eventName": "Old 2025 Event"},
            }}), encoding="utf-8")
            cap_path = root / "cap.json"
            cap_path.write_text(json.dumps({"events": {}}), encoding="utf-8")
            ov_path = root / "overrides.csv"
            ov_path.write_text("tournament_id,action\n", encoding="utf-8")

            before_hashes = {p.name: shadow.file_sha256(p) for p in (pub_path, pool_path, cap_path, ov_path)}
            orig_sources = shadow.FROZEN_SOURCES
            orig_urlopen = urllib.request.urlopen

            def _forbid(*a, **kw):
                raise AssertionError("NETWORK_FORBIDDEN")

            shadow.FROZEN_SOURCES = [("chn-overseas-30d", "chn-overseas-30d", sha_ov, "synth-ov")]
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
            self.assertEqual(r1["participationSummary"]["totalRows"], 2)
            self.assertEqual(r1["participationSummary"]["totalRowsWithFideId"], 1)
            self.assertEqual(r1["sixSourceSummary"]["alreadyInCurrentPool"], ["900010"])
            self.assertEqual(r1["singlePlayerPoolUniqueTailByWindow"]["pre-2026"], 1)
            c10 = next(c for c in r1["candidates"] if c["tnr"] == "900010")
            self.assertEqual(c10["playerFederation"], "CHN")
            self.assertEqual(c10["eventFederation"], "unknown")
            self.assertEqual(c10["eventCountry"], "unknown")
            self.assertEqual(before_hashes, {p.name: shadow.file_sha256(p) for p in (pub_path, pool_path, cap_path, ov_path)})


if __name__ == "__main__":
    unittest.main()
