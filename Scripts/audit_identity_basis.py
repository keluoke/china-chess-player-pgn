#!/usr/bin/env python3
"""Read-only D4 identity-basis audit for player-event-facts (R44).

Never modifies facts, registry, event details, or pools. Classifies every fact
into mutually exclusive D4 tiers (``S-confirmed``, ``A-high-candidate``,
``B-possible``, ``C-conflict``, ``insufficient-evidence``), emits risk flags,
explains inferred public-detail slots (including 1545492, 1498835, 759984),
computes old-vs-strict-S build impact, and reports stratified independent
sampling metrics with 95% Wilson confidence intervals.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
import math
import pathlib
import random
import re
from typing import Any


def clean(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def normalize_key(value: Any) -> str:
    return re.sub(r"[^0-9a-z一-鿿]", "", clean(value).casefold())


def wilson_ci_95(successes: int, total: int) -> tuple[float, float] | None:
    if total <= 0:
        return None
    z = 1.959963984540054
    p = successes / total
    denom = 1.0 + z * z / total
    center = (p + z * z / (2.0 * total)) / denom
    half = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * total)) / total) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def load_facts(path: pathlib.Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    return [r for r in (raw.get("rows") or raw.get("facts") or []) if isinstance(r, dict)]


def load_registry(path: pathlib.Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = raw.get("players") if isinstance(raw, dict) else raw
    return {clean(r.get("fideID")): r for r in (rows or []) if isinstance(r, dict) and clean(r.get("fideID"))}


def load_reviewed_links(path: pathlib.Path) -> set[tuple[str, str]]:
    links: set[tuple[str, str]] = set()
    if not path.is_file():
        return links
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            fid = clean(row.get("fide_id") or row.get("fideID"))
            tid = re.sub(r"^tnr", "", clean(row.get("tournament_id") or row.get("tournamentID")), flags=re.IGNORECASE)
            if fid and tid and clean(row.get("status") or "confirmed").lower() in {"confirmed", "approved", "verified"}:
                links.add((fid, tid))
    return links


def load_disputes(path: pathlib.Path) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if not path.is_file():
        return out
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            fid = clean(row.get("fide_id") or row.get("fideID"))
            tid = re.sub(r"^tnr", "", clean(row.get("tournament_id") or row.get("tournamentID")), flags=re.IGNORECASE)
            if fid or tid:
                out.add((fid, tid))
    return out


def audit_identity_basis(
    *,
    facts_path: pathlib.Path,
    registry_path: pathlib.Path,
    raw_details_dir: pathlib.Path | None = None,
    public_details_dir: pathlib.Path | None = None,
    links_path: pathlib.Path | None = None,
    disputes_path: pathlib.Path | None = None,
    sample_seed: int = 20270101,
    sample_size: int = 60,
    focus_tids: tuple[str, ...] = ("1545492", "1498835", "759984"),
) -> dict[str, Any]:
    facts = load_facts(facts_path)
    registry = load_registry(registry_path)
    reviewed_links = load_reviewed_links(links_path) if links_path else set()
    disputes = load_disputes(disputes_path) if disputes_path else set()

    # Pre-index registry name collisions & raw event details.
    name_to_fids: dict[str, set[str]] = defaultdict(set)
    for fid, row in registry.items():
        for key in ("displayName", "name", "chineseName", "pinyin"):
            nk = normalize_key(row.get(key))
            if nk:
                name_to_fids[nk].add(fid)
        for alias in row.get("aliases") or []:
            nk = normalize_key(alias)
            if nk:
                name_to_fids[nk].add(fid)

    # Index raw players per event for slot/source-FideID/homonym inspection.
    raw_cache: dict[str, dict[str, dict[str, Any]]] = {}
    same_event_homonyms: dict[str, set[str]] = {}
    raw_fid_multi_slot: dict[str, set[str]] = {}
    if raw_details_dir and raw_details_dir.is_dir():
        for p in raw_details_dir.glob("tnr*.json"):
            tid = re.sub(r"\D", "", p.stem)
            if not tid:
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            roster: dict[str, dict[str, Any]] = {}
            by_name: dict[str, set[str]] = defaultdict(set)
            by_fid: dict[str, set[str]] = defaultdict(set)
            for row in d.get("players") or []:
                pno = clean(row.get("playerNo"))
                if not pno:
                    continue
                roster[pno] = row
                nk = normalize_key(row.get("chineseName") or row.get("name"))
                if nk:
                    by_name[nk].add(pno)
                rfid = clean(row.get("fideID"))
                if rfid and rfid != "0":
                    by_fid[rfid].add(pno)
            raw_cache[tid] = roster
            h_pnos = {pno for pnos in by_name.values() if len(pnos) > 1 for pno in pnos}
            if h_pnos:
                same_event_homonyms[tid] = h_pnos
            m_fids = {fid for fid, pnos in by_fid.items() if len(pnos) > 1}
            if m_fids:
                raw_fid_multi_slot[tid] = m_fids

    # Track cross-event unique-name usage and inferred public details.
    urn_events_by_fid: dict[str, set[str]] = defaultdict(set)
    for f in facts:
        if f.get("identityBasis") == "unique-registry-name":
            urn_events_by_fid[clean(f.get("fideID"))].add(clean(f.get("tournamentID")))

    # Mutually exclusive D4 classification.
    tier_counts: Counter[str] = Counter()
    risk_counts: Counter[str] = Counter()
    basis_counts: Counter[str] = Counter()
    urn_events: set[str] = set()
    urn_players: set[str] = set()
    urn_facts_sample: list[dict[str, Any]] = []
    classified_urn_records: list[dict[str, Any]] = []
    focus_explanations: dict[str, dict[str, Any]] = {}

    for f in facts:
        fid = clean(f.get("fideID"))
        tid = clean(f.get("tournamentID"))
        pno = clean(f.get("playerNo"))
        basis = clean(f.get("identityBasis")) or "unknown"
        basis_counts[basis] += 1

        raw_row = (raw_cache.get(tid) or {}).get(pno, {})
        raw_fid = clean(raw_row.get("fideID"))
        reg_row = registry.get(fid, {})
        src_fed = clean(raw_row.get("federation")).upper()
        reg_fed = clean(reg_row.get("federation")).upper()
        has_dispute = (fid, tid) in disputes or ("", tid) in disputes
        has_fed_conflict = bool(src_fed and reg_fed and src_fed != reg_fed)
        has_raw_fid_mismatch = bool(raw_fid and raw_fid != "0" and raw_fid != fid)
        is_homonym = pno in same_event_homonyms.get(tid, set())
        is_multi_slot = fid in raw_fid_multi_slot.get(tid, set())
        has_cross_event_name = len(urn_events_by_fid.get(fid, set())) > 1
        has_chinese_name = bool(clean(raw_row.get("chineseName")) and clean(reg_row.get("chineseName")))

        if basis == "unique-registry-name":
            urn_events.add(tid)
            urn_players.add(fid)

        if has_dispute or has_raw_fid_mismatch or is_multi_slot:
            tier = "C-conflict"
        elif basis == "explicit-fide-id" and (not raw_cache.get(tid) or raw_fid == fid):
            tier = "S-confirmed"
        elif (fid, tid) in reviewed_links:
            tier = "S-confirmed"
        elif basis == "unique-registry-name":
            if has_fed_conflict or is_homonym:
                tier = "C-conflict"
            elif reg_row and (has_chinese_name or (src_fed and src_fed == reg_fed)):
                tier = "A-high-candidate"
            elif reg_row:
                tier = "B-possible"
            else:
                tier = "insufficient-evidence"
            rec = {
                "fideID": fid,
                "tournamentID": tid,
                "playerNo": pno,
                "tier": tier,
                "hasFedConflict": has_fed_conflict,
                "isHomonym": is_homonym,
                "hasCrossEventName": has_cross_event_name,
            }
            classified_urn_records.append(rec)
            if len(urn_facts_sample) < 20:
                urn_facts_sample.append(rec)
        else:
            tier = "insufficient-evidence"

        tier_counts[tier] += 1
        if is_homonym:
            risk_counts["sameEventHomonym"] += 1
        if is_multi_slot:
            risk_counts["sameFideIdMultiSlot"] += 1
        if basis == "unique-registry-name" and has_cross_event_name:
            risk_counts["crossEventSharedName"] += 1
        if has_fed_conflict:
            risk_counts["federationConflict"] += 1
        if has_raw_fid_mismatch:
            risk_counts["rawFideMismatch"] += 1

    # Explain specific focus events (54 inferred slots: 1545492=1, 1498835=1, 759984=52).
    if public_details_dir and public_details_dir.is_dir():
        for tid in focus_tids:
            pub_p = public_details_dir / f"tnr{tid}.json"
            raw_roster = raw_cache.get(tid, {})
            if not pub_p.is_file() or not raw_roster:
                continue
            pub_d = json.loads(pub_p.read_text(encoding="utf-8"))
            inferred_slots = []
            for prow in pub_d.get("players") or []:
                pno = clean(prow.get("playerNo"))
                pfid = clean(prow.get("fideID"))
                rfid = clean((raw_roster.get(pno) or {}).get("fideID"))
                if pfid and not rfid:
                    reg_r = registry.get(pfid, {})
                    inferred_slots.append({
                        "playerNo": pno,
                        "inferredFideID": pfid,
                        "inRegistry": bool(reg_r),
                        "fedMatch": (
                            clean((raw_roster.get(pno) or {}).get("federation")).upper()
                            == clean(reg_r.get("federation")).upper()
                            if (clean((raw_roster.get(pno) or {}).get("federation")) and clean(reg_r.get("federation")))
                            else None
                        ),
                    })
            urn_in_event = sum(1 for r in classified_urn_records if r["tournamentID"] == tid)
            focus_explanations[tid] = {
                "rawPlayers": len(raw_roster),
                "rawWithoutFideID": sum(1 for r in raw_roster.values() if not clean(r.get("fideID"))),
                "inferredInPublicDetail": len(inferred_slots),
                "urnFactsInEvent": urn_in_event,
                "fedMismatchCount": sum(1 for s in inferred_slots if s["fedMatch"] is False),
                "allInRegistry": all(s["inRegistry"] for s in inferred_slots),
                "sampleSlots": inferred_slots[:5],
            }

    # Stratified independent sample (distinct seed, never mutating production).
    rng = random.Random(sample_seed)
    by_tier_pool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in classified_urn_records:
        by_tier_pool[rec["tier"]].append(rec)
    sampled: list[dict[str, Any]] = []
    if classified_urn_records:
        per_tier = max(1, sample_size // max(1, len(by_tier_pool)))
        for t in sorted(by_tier_pool):
            pool_t = sorted(by_tier_pool[t], key=lambda x: (x["tournamentID"], x["playerNo"], x["fideID"]))
            rng.shuffle(pool_t)
            sampled.extend(pool_t[:per_tier])
    n_s = len(sampled)
    n_conflict = sum(1 for s in sampled if s["tier"] == "C-conflict")
    n_unresolved = sum(1 for s in sampled if s["tier"] != "S-confirmed")

    strict_s_count = tier_counts["S-confirmed"]
    return {
        "schemaVersion": 1,
        "networkRequests": 0,
        "productionWrites": 0,
        "factsPath": str(facts_path),
        "totalFacts": len(facts),
        "byBasis": dict(basis_counts),
        "byD4TierMutuallyExclusive": dict(tier_counts),
        "tierSumCheck": sum(tier_counts.values()) == len(facts),
        "uniqueRegistryNameScope": {
            "factsCount": len(urn_events) and sum(1 for f in facts if f.get("identityBasis") == "unique-registry-name") or 0,
            "eventsCount": len(urn_events),
            "playersCount": len(urn_players),
            "shareOfTotal": round(
                sum(1 for f in facts if f.get("identityBasis") == "unique-registry-name") / len(facts), 4
            ) if facts else 0.0,
            "note": "Audit scope only — NOT confirmed misattributions; no legacy rows deleted/unbound.",
        },
        "riskMarkers": dict(risk_counts),
        "focusEventInferredSlots": focus_explanations,
        "totalFocusInferredSlots": sum(v["inferredInPublicDetail"] for v in focus_explanations.values()),
        "oldVsStrictSDiff": {
            "currentPublishedTotal": len(facts),
            "strictSOnlyTotal": strict_s_count,
            "wouldShrinkByRows": len(facts) - strict_s_count,
            "recommendation": "retain-legacy-last-valid-enforce-S-for-new-writes-and-experiment-yield",
        },
        "independentStratifiedSample": {
            "seed": sample_seed,
            "sampleSize": n_s,
            "confirmedMisattributions": None,
            "conflictFlaggedInSample": n_conflict,
            "conflictRateCI95": wilson_ci_95(n_conflict, n_s),
            "unresolvedInSample": n_unresolved,
            "unresolvedRateCI95": wilson_ci_95(n_unresolved, n_s),
            "note": "Automated risk stratification only; human S-level adjudication required for confirmed error rate.",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    root = pathlib.Path(__file__).resolve().parents[1]
    parser.add_argument("--facts", type=pathlib.Path, default=root / "data/generated/player-event-facts/facts.json")
    parser.add_argument("--registry", type=pathlib.Path, default=root / "docs/data/registry/players.json")
    parser.add_argument("--raw-details", type=pathlib.Path, default=pathlib.Path("/Volumes/AI/coding/kimi/data/generated/chess-results-event-details"))
    parser.add_argument("--public-details", type=pathlib.Path, default=None)
    parser.add_argument("--links", type=pathlib.Path, default=root / "data/manual/player-identity-links.csv")
    parser.add_argument("--disputes", type=pathlib.Path, default=root / "data/manual/presentation-disputes.csv")
    parser.add_argument("--out", type=pathlib.Path, default=None)
    args = parser.parse_args()
    report = audit_identity_basis(
        facts_path=args.facts,
        registry_path=args.registry,
        raw_details_dir=args.raw_details,
        public_details_dir=args.public_details,
        links_path=args.links,
        disputes_path=args.disputes,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
