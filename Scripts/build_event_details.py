#!/usr/bin/env python3
"""Build public domestic-event standings/round payloads and PGN cross-links."""

from __future__ import annotations

import csv
import datetime as dt
import json
import pathlib
import re
from collections import defaultdict
from typing import Any

from apply_aliases_to_registry import sanitize_person_name
from canonical_player_facts import PLAYER_GAME_FACTS, load_fact_dataset, manifest_reference
from snapshot_context import stamp
from stable_json import write_json


ROOT = pathlib.Path(__file__).resolve().parents[1]
GENERATED = ROOT / "data" / "generated" / "chess-results-event-details"
COMPLETENESS = ROOT / "data" / "generated" / "event-completeness-report.json"
OUTPUT = ROOT / "docs" / "data" / "index" / "event-details"
REGISTRY = ROOT / "docs" / "data" / "registry" / "players.json"
MAPPINGS = ROOT / "data" / "community" / "tournament-name-mappings.csv"
PUBLIC_REGIONS = (
    "北京", "上海", "天津", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江",
    "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
    "广东", "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海", "内蒙古",
    "广西", "西藏", "宁夏", "新疆", "香港", "澳门",
)


def clean(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def normalize_name(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", clean(value).casefold())


def round_number(value: Any) -> str:
    match = re.match(r"(\d+)", clean(value))
    return match.group(1) if match else clean(value)


# Legitimate Chess-Results results are built from 0/1/½/+/- plus an optional
# forfeit marker "K". Letters otherwise (e.g. a federation code "CHN" landing
# in the result column) or a digits-only player name (e.g. "0") indicate a
# column-shift misparse of the source table.
RESULT_LETTER_RE = re.compile(r"[A-JL-Za-jl-z]")
RESULT_CORE_RE = re.compile(r"[01½+\-]")


def round_anomalies(rounds: list[dict[str, Any]]) -> int:
    """Count structurally impossible pairings in per-round data."""
    count = 0
    for round_row in rounds or []:
        for pairing in round_row.get("pairings") or []:
            result = clean(pairing.get("result"))
            white = clean((pairing.get("white") or {}).get("name"))
            black = clean((pairing.get("black") or {}).get("name"))
            if result and (RESULT_LETTER_RE.search(result) or not RESULT_CORE_RE.search(result)):
                count += 1
            if (white and white.isdigit()) or (black and black.isdigit()):
                count += 1
    return count


def read_json(path: pathlib.Path, default: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def mapping_index() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if not MAPPINGS.exists():
        return result
    with MAPPINGS.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if clean(row.get("source")).casefold() != "chess-results":
                continue
            tid = clean(row.get("tournament_id"))
            if tid:
                result[tid] = {key: clean(value) for key, value in row.items()}
    return result


def name_index() -> dict[str, str]:
    hits: dict[str, set[str]] = defaultdict(set)
    for player in read_json(REGISTRY, []):
        fide_id = clean(player.get("fideID"))
        if not fide_id:
            continue
        for value in [player.get("displayName"), player.get("name"), player.get("chineseName"), player.get("pinyin"), *(player.get("aliases") or [])]:
            key = normalize_name(value)
            if key:
                hits[key].add(fide_id)
    return {key: next(iter(values)) for key, values in hits.items() if len(values) == 1}


def registry_index() -> dict[str, dict[str, Any]]:
    return {
        clean(player.get("fideID")): player
        for player in read_json(REGISTRY, [])
        if clean(player.get("fideID"))
    }


def apply_registry_identity(person: dict[str, Any], registry: dict[str, dict[str, Any]]) -> None:
    fide_id = clean(person.get("fideID"))
    authority = registry.get(fide_id)
    if not authority:
        # Unresolved source text is event evidence, not a player-authority row.
        if person.get("chineseName"):
            person["chineseName"] = sanitize_person_name(person.get("chineseName"))
        return
    # Raw source text never survives into the public projection: the registry
    # value replaces it outright, and the raw observation stays in the private
    # capture layer for maintainer audit (de-sourcing contract, AGENTS.md).
    for target_key, registry_key in (("name", "name"), ("chineseName", "chineseName"), ("federation", "federation")):
        new = clean(authority.get(registry_key))
        if new:
            person[target_key] = new
        else:
            person.pop(target_key, None)
    person["displayName"] = clean(authority.get("displayName") or authority.get("name") or f"FIDE {fide_id}")
    pinyin = clean(authority.get("pinyin"))
    if pinyin:
        person["pinyin"] = pinyin
    else:
        person.pop("pinyin", None)


def minimize_public_location(person: dict[str, Any]) -> None:
    """Remove raw club/school affiliation from the public event projection."""
    raw_club = clean(person.pop("club", ""))
    explicit = clean(person.pop("province", "") or person.get("publicLocation"))
    if explicit:
        person["publicLocation"] = explicit
        return
    for region in PUBLIC_REGIONS:
        if region in raw_club:
            person["publicLocation"] = region
            return
    person.pop("publicLocation", None)


def prepare_public_person(
    person: dict[str, Any],
    names: dict[str, str],
    registry: dict[str, dict[str, Any]],
) -> None:
    attach_fide_id(person, names)
    apply_registry_identity(person, registry)
    minimize_public_location(person)


def prepare_event_people(
    payload: dict[str, Any],
    names: dict[str, str],
    registry: dict[str, dict[str, Any]],
    *,
    tournament_id: str = "",
    legacy_name_keys: set[tuple[str, str, str]] | None = None,
    explicit_s_keys: set[tuple[str, str, str]] | None = None,
    reviewed_links: set[tuple[str, ...]] | None = None,
) -> None:
    """A name-only or event-level confirmation must never assign one FIDE ID to two roster slots, override federation conflicts, or bind new unconfirmed names (R44/R52/R59)."""
    from build_player_facts import _conflicted_reviewed_pairs, _split_reviewed_links
    event_reviewed_links, slot_reviewed_links = _split_reviewed_links(reviewed_links)
    conflicted_review_pairs = _conflicted_reviewed_pairs(slot_reviewed_links)
    tid = clean(tournament_id or payload.get("tournamentID"))
    people = [
        person for collection in ("players", "standings")
        for person in payload.get(collection, [])
    ]
    people.extend(
        side for round_row in payload.get("rounds", [])
        for pairing in round_row.get("pairings", [])
        for key in ("white", "black")
        if isinstance(side := pairing.get(key), dict)
    )
    candidates: list[tuple[dict[str, Any], str, str, bool, bool, str]] = []
    slots: dict[str, set[str]] = defaultdict(set)
    explicit_slots: dict[str, set[str]] = defaultdict(set)
    roster_vs_standings_explicit: dict[str, set[str]] = defaultdict(set)
    for collection in ("players", "standings"):
        for person in payload.get(collection, []):
            slot = clean(person.get("playerNo"))
            raw_fid = clean(person.get("fideID"))
            if raw_fid and raw_fid != "0" and slot:
                roster_vs_standings_explicit[slot].add(raw_fid)
    conflicted_slots = {slot for slot, fids in roster_vs_standings_explicit.items() if len(fids) > 1}
    for person in people:
        slot = clean(person.get("playerNo"))
        raw_explicit = clean(person.get("fideID"))
        if raw_explicit == "0":
            raw_explicit = ""
        # R52: Non-registry explicit FIDE ID must NEVER fall back to name matching.
        non_registry_explicit = bool(raw_explicit and registry and raw_explicit not in registry)
        explicit = raw_explicit if not non_registry_explicit else ""
        candidate = explicit or ("" if non_registry_explicit else infer_fide_id(person, names))
        if candidate and slot:
            slots[candidate].add(slot)
            if explicit:
                explicit_slots[candidate].add(slot)
        candidates.append((person, candidate, slot, bool(explicit), non_registry_explicit, raw_explicit))
    for person, candidate, slot, explicit, non_registry_explicit, raw_explicit in candidates:
        if slot in conflicted_slots:
            if raw_explicit:
                person["sourceFideID"] = raw_explicit
            person.pop("fideID", None)
            person["fideIdSource"] = "blocked-slot-source-conflict"
            person["formalPlayerLink"] = False
            minimize_public_location(person)
            continue
        if non_registry_explicit:
            person["sourceFideID"] = raw_explicit
            person["fideIdSource"] = "blocked-non-registry-explicit-id"
            person["formalPlayerLink"] = False
            minimize_public_location(person)
            continue
        confirmed = explicit_slots.get(candidate, set())
        reg_row = registry.get(candidate, {}) if candidate else {}
        src_fed = clean(person.get("federation")).upper()
        reg_fed = clean(reg_row.get("federation")).upper()
        fed_conflict = bool(src_fed and reg_fed and src_fed != reg_fed)
        in_conflicted_review = bool(candidate and tid and (candidate, tid) in conflicted_review_pairs)
        in_slot_reviewed = bool((not in_conflicted_review) and candidate and tid and slot and (candidate, tid, slot) in slot_reviewed_links)
        in_event_reviewed = bool((not in_conflicted_review) and candidate and tid and (candidate, tid) in event_reviewed_links)
        in_legacy_a = bool(legacy_name_keys is not None and candidate and tid and (tid, slot, candidate) in legacy_name_keys)
        in_legacy_s = bool(explicit_s_keys is not None and candidate and tid and (tid, slot, candidate) in explicit_s_keys)
        name_allowed = (legacy_name_keys is None) or in_slot_reviewed or in_event_reviewed or in_legacy_a
        multi_slot_conflict = len(slots.get(candidate, set())) > 1
        explicit_multi_slot = len(explicit_slots.get(candidate, set())) > 1
        inferred_safe = (
            in_legacy_a
            or (
                not in_conflicted_review
                and not fed_conflict
                and name_allowed
                and (
                    not multi_slot_conflict
                    or in_slot_reviewed
                    or (len(confirmed) == 1 and slot in confirmed)
                )
            )
        )
        if explicit:
            if in_legacy_s:
                person["fideIdSource"] = "source-explicit"
                person["formalPlayerLink"] = True
            elif in_conflicted_review:
                # A2: Conflicting slot confirmations (2+) block ALL slots symmetrically.
                person["sourceFideID"] = raw_explicit
                person.pop("fideID", None)
                person["fideIdSource"] = "blocked-conflicting-slot-reviews"
                person["formalPlayerLink"] = False
                minimize_public_location(person)
                continue
            elif in_slot_reviewed and not fed_conflict:
                person["sourceFideID"] = raw_explicit
                person["fideIdSource"] = "reviewed-slot-link"
                person["formalPlayerLink"] = True
            elif explicit_multi_slot:
                # R59: Symmetric with build_player_facts — event-level confirmation
                # cannot resolve duplicate explicit slots; keep raw source ID separate.
                person["sourceFideID"] = raw_explicit
                person.pop("fideID", None)
                person["fideIdSource"] = "blocked-explicit-multi-slot-conflict"
                person["formalPlayerLink"] = False
                minimize_public_location(person)
                continue
            elif explicit_s_keys is not None and fed_conflict:
                person["sourceFideID"] = raw_explicit
                person["fideIdSource"] = "blocked-explicit-federation-conflict"
                person.pop("fideID", None)
                person["formalPlayerLink"] = False
                minimize_public_location(person)
                continue
            else:
                person["fideIdSource"] = "source-explicit"
                person["formalPlayerLink"] = True
        elif in_conflicted_review and not in_legacy_a:
            person["fideIdSource"] = "blocked-conflicting-slot-reviews"
            person["formalPlayerLink"] = False
        elif candidate and not name_allowed:
            person["fideIdSource"] = "blocked-unconfirmed-name-match"
            person["formalPlayerLink"] = False
        elif candidate and inferred_safe:
            person["fideID"] = candidate
            person["fideIdSource"] = "reviewed-slot-link" if in_slot_reviewed else ("reviewed-link" if in_event_reviewed else "inferred-unique-name")
            person["formalPlayerLink"] = True
        elif candidate and fed_conflict:
            person["fideIdSource"] = "blocked-federation-conflict"
            person["formalPlayerLink"] = False
        elif candidate and multi_slot_conflict:
            person["fideIdSource"] = "blocked-multi-slot-conflict"
            person["formalPlayerLink"] = False
        apply_registry_identity(person, registry)
        minimize_public_location(person)


def game_fact_lookups() -> tuple[
    dict[tuple[str, str, tuple[str, str]], dict[str, Any]],
    dict[tuple[str, str, str], dict[str, Any]],
    dict[str, Any],
]:
    """Current-snapshot canonical facts indexed by names and natural key."""
    facts, manifest = load_fact_dataset(PLAYER_GAME_FACTS, "player-game-facts")
    names_lookup: dict[tuple[str, str, tuple[str, str]], dict[str, Any]] = {}
    board_lookup: dict[tuple[str, str, str], dict[str, Any]] = {}
    for fact in facts:
        tid = clean(fact.get("tournamentID"))
        round_id = round_number(fact.get("round"))
        game_id = clean(fact.get("id") or fact.get("gameSha256"))
        public_path = clean(fact.get("publicPgnPath"))
        if not tid or not round_id or not game_id or not public_path:
            continue
        record = {
            "id": f"game-{game_id[:20]}",
            "tournamentID": tid,
            "round": round_id,
            "board": clean(fact.get("board")),
            "white": clean(fact.get("white")),
            "black": clean(fact.get("black")),
            "result": clean(fact.get("result")),
            "pgnPath": "./" + public_path.lstrip("/"),
            "gameIndex": fact.get("gameIndex"),
            "sha256": clean(fact.get("gameSha256")),
            "quality": fact.get("quality"),
            "playerFideIDs": sorted({clean(value) for value in fact.get("playerFideIDs") or [] if clean(value)}),
        }
        names = tuple(sorted([normalize_name(record["white"]), normalize_name(record["black"])]))
        names_lookup[(tid, round_id, names)] = record
        if record["board"]:
            board_lookup[(tid, round_id, record["board"])] = record
    return names_lookup, board_lookup, manifest_reference(PLAYER_GAME_FACTS, manifest)


def event_game_lookup() -> dict[tuple[str, str, tuple[str, str]], dict[str, Any]]:
    return game_fact_lookups()[0]


def event_archive_game_lookup() -> dict[tuple[str, str, str], dict[str, Any]]:
    return game_fact_lookups()[1]


def infer_fide_id(side: dict[str, Any], names: dict[str, str]) -> str:
    for value in (side.get("chineseName"), side.get("name")):
        hit = names.get(normalize_name(value))
        if hit:
            return hit
    return ""


def attach_fide_id(side: dict[str, Any], names: dict[str, str]) -> None:
    if not side.get("fideID") and (hit := infer_fide_id(side, names)):
        side["fideID"] = hit


# De-sourcing contract: public event details never carry source identity,
# external links or capture evidence. The private capture layer keeps them.
_PRIVATE_TOP_KEYS = (
    "source", "sourceName", "sourceRefs", "evidence", "sourceSnapshots",
    "releasePolicy", "captureStatus", "captureErrorCode", "failedPage",
    "roundCandidates", "parserVersion", "coverageScope",
)
_PRIVATE_PERSON_KEYS = ("sourceName", "sourceChineseName", "sourceFederation", "club", "school")


def strip_private_fields(payload: dict[str, Any]) -> None:
    for key in _PRIVATE_TOP_KEYS:
        payload.pop(key, None)
    for round_row in payload.get("rounds", []) or []:
        round_row.pop("sourceURL", None)
        for pairing in round_row.get("pairings", []) or []:
            pairing.pop("pgnURL", None)
            for side_key in ("white", "black"):
                side = pairing.get(side_key)
                if isinstance(side, dict):
                    for key in _PRIVATE_PERSON_KEYS:
                        side.pop(key, None)
    for collection in ("players", "standings"):
        for person in payload.get(collection, []) or []:
            for key in _PRIVATE_PERSON_KEYS:
                person.pop(key, None)


def completeness_index() -> dict[str, dict[str, Any]]:
    report = read_json(COMPLETENESS, {})
    return {
        clean(item.get("tournamentID")): item
        for item in report.get("events", []) or []
        if clean(item.get("tournamentID"))
    }


def public_completeness(report: dict[str, Any]) -> dict[str, Any]:
    """User-facing completeness: understandable statuses, no internal codes."""
    counts = report.get("counts") or {}
    return {
        "replayCoverage": report.get("replayCoverage"),
        **({"eventStatus": report.get("eventStatus")} if report.get("eventStatus") else {}),
        "counts": counts,
        "resultsStatus": report.get("resultsStatus"),
        "pgnAvailability": report.get("pgnAvailability"),
        "pgnSourceStatus": report.get("pgnSourceStatus"),
        "pgnLastAttemptedAt": report.get("pgnLastAttemptedAt"),
        "pgnCoverageScope": report.get("pgnCoverageScope"),
        "archiveStatus": report.get("archiveStatus"),
        "pgnIngestStatus": report.get("pgnIngestStatus"),
        "nonByePairings": counts.get("nonByePairings"),
        "advertisedPGN": counts.get("advertisedPGN"),
        "lichessBroadcastGames": counts.get("lichessBroadcastGames"),
        "matchedPairings": counts.get("matchedPairings"),
        "advertisedCoverage": report.get("advertisedCoverage"),
        "allBoardCoverage": report.get("allBoardCoverage"),
        "eventComplete": bool(report.get("eventComplete")),
        "playableComplete": bool(report.get("playableComplete")),
    }


def build() -> tuple[list[dict[str, Any]], dict[str, int]]:
    mappings = mapping_index()
    names = name_index()
    registry = registry_index()
    from build_player_facts import load_legacy_identity_baseline
    legacy_name_keys, explicit_s_keys = load_legacy_identity_baseline(required=True)
    from build_player_facts import EVENT_SLOT_REVIEWS, _parse_reviewed_links_csv
    ev_links, sl_links = _parse_reviewed_links_csv(EVENT_SLOT_REVIEWS)
    reviewed_links: set[tuple[str, ...]] = set(ev_links) | set(sl_links)
    games, archive_games, game_fact_input = game_fact_lookups()
    completeness = completeness_index()
    manifest_events: list[dict[str, Any]] = []
    totals = {
        "events": 0, "standings": 0, "rounds": 0, "pairings": 0,
        "pairingsWithLocalPGN": 0, "resultsComplete": 0, "eventComplete": 0,
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for source_path in sorted(GENERATED.glob("tnr*.json")):
        payload = read_json(source_path, {})
        tid = clean(payload.get("tournamentID"))
        if not tid:
            continue
        report = completeness.get(tid, {})
        if not report.get("publishable"):
            # Only results-complete events enter the public projection; partial
            # captures stay quarantined in the private layer (plan §5.2).
            continue
        mapping = mappings.get(tid, {})
        payload["canonicalEventID"] = mapping.get("canonical_event_id") or None
        payload["chineseName"] = mapping.get("chinese_name") or None
        payload["title"] = clean(payload.get("sourceName")) or None
        payload["displayName"] = mapping.get("chinese_name") or payload.get("sourceName") or f"tnr{tid}"
        # Structural gate: misparsed rounds (result "CHN", digit-only names)
        # are never published. Final standings stay; rounds are withheld and
        # visibly marked pending re-verification.
        anomalies = round_anomalies(payload.get("rounds", []))
        if anomalies:
            payload["roundsPendingVerification"] = True
            payload["roundAnomalies"] = anomalies
            payload["withheldRounds"] = len(payload.get("rounds", []))
            payload["rounds"] = []
            totals["withheldRoundEvents"] = totals.get("withheldRoundEvents", 0) + 1
        prepare_event_people(
            payload,
            names,
            registry,
            tournament_id=tid,
            legacy_name_keys=legacy_name_keys,
            explicit_s_keys=explicit_s_keys,
            reviewed_links=reviewed_links,
        )
        for round_row in payload.get("rounds", []):
            round_id = round_number(round_row.get("round"))
            for pairing in round_row.get("pairings", []):
                key = (tid, round_id, tuple(sorted([
                    normalize_name(pairing.get("white", {}).get("name")),
                    normalize_name(pairing.get("black", {}).get("name")),
                ])))
                local_game = games.get(key)
                archive_game = archive_games.get((tid, round_id, clean(pairing.get("board"))))
                if archive_game:
                    pairing_names = tuple(sorted([
                        normalize_name(pairing.get("white", {}).get("name")),
                        normalize_name(pairing.get("black", {}).get("name")),
                    ]))
                    archive_names = tuple(sorted([
                        normalize_name(archive_game.get("white")),
                        normalize_name(archive_game.get("black")),
                    ]))
                    if not any(archive_names) or archive_names == pairing_names:
                        archive_game = dict(archive_game)
                        archive_game["playerFideIDs"] = sorted({
                            clean(pairing.get(side, {}).get("fideID"))
                            for side in ("white", "black")
                            if clean(pairing.get(side, {}).get("fideID"))
                        })
                        local_game = archive_game
                if local_game:
                    pairing["localGame"] = local_game
                    totals["pairingsWithLocalPGN"] += 1
                totals["pairings"] += 1
        if report:
            payload["completeness"] = public_completeness(report)
            ev_status = report.get("eventStatus") if isinstance(report.get("eventStatus"), dict) else {}
            if ev_status:
                payload["eventStatus"] = ev_status
                payload["standingsFinal"] = bool(ev_status.get("standingsFinal", True))
                if ev_status.get("standingsThroughRound") is not None:
                    payload["standingsThroughRound"] = ev_status["standingsThroughRound"]
            if report.get("resultsStatus") == "results-complete":
                totals["resultsComplete"] += 1
            elif report.get("resultsStatus") == "standings-lagging":
                st_gate = (report.get("gates") or {}).get("standings") or {}
                payload["standingsFinal"] = False
                payload["standingsLagging"] = True
                if st_gate.get("standingsThroughRound") is not None:
                    payload["standingsThroughRound"] = st_gate["standingsThroughRound"]
                payload["standingsNotice"] = (
                    f"来源排名截至第 {st_gate.get('standingsThroughRound')} 轮，尚滞后于已核实对阵；"
                    "当前排名不作为最终名次。"
                    if st_gate.get("standingsThroughRound") is not None
                    else "来源排名与已核实对阵积分存在跨轮滞后；当前排名不作为最终名次。"
                )
            if report.get("eventComplete"):
                totals["eventComplete"] += 1
        strip_private_fields(payload)
        output_path = OUTPUT / f"tnr{tid}.json"
        write_json(output_path, stamp(payload), ensure_ascii=False, indent=2)
        ev_status_m = report.get("eventStatus") if (report and isinstance(report.get("eventStatus"), dict)) else {}
        manifest_events.append({
            "tournamentID": tid,
            "path": f"data/index/event-details/tnr{tid}.json",
            "displayName": payload["displayName"],
            "dateBegin": payload.get("dateBegin"),
            "dateEnd": payload.get("dateEnd"),
            "roundCount": payload.get("roundCount") or len(payload.get("rounds", [])),
            "standingCount": len(payload.get("standings", [])),
            **({"roundsPendingVerification": True} if payload.get("roundsPendingVerification") else {}),
            **({"pgnAvailability": report.get("pgnAvailability")} if report else {}),
            **({"pgnSourceStatus": report.get("pgnSourceStatus")} if report else {}),
            **({"eventComplete": True} if report.get("eventComplete") else {}),
            "replayCoverage": report.get("replayCoverage"),
            **({"eventStatus": ev_status_m} if ev_status_m else {}),
            **({"standingsFinal": False} if ev_status_m.get("standingsFinal") is False else {}),
            **({"standingsLagging": True} if payload.get("standingsLagging") else {}),
            **({"standingsThroughRound": payload.get("standingsThroughRound")} if payload.get("standingsThroughRound") is not None else {}),
            **({"playableComplete": True} if report.get("playableComplete") else {}),
        })
        totals["events"] += 1
        totals["standings"] += len(payload.get("standings", []))
        totals["rounds"] += len(payload.get("rounds", []))
    totals["factInputs"] = {"playerGames": game_fact_input}
    return manifest_events, totals


def main() -> int:
    if not COMPLETENESS.exists():
        raise SystemExit(
            "event-completeness-report.json missing — run "
            "Scripts/build_completeness_report.py first (publication gate)."
        )
    report_events = len((read_json(COMPLETENESS, {}) or {}).get("events") or [])
    visible = len(list(GENERATED.glob("tnr*.json")))
    if report_events and visible < report_events:
        raise SystemExit(
            "EVENT_DETAIL_INPUT_INCOMPLETE: structured event inputs are fewer than "
            f"the completeness report ({visible} < {report_events}); refusing warm-output reproject"
        )
    events, totals = build()
    # Prune projections for events that fell out of the publishable set so a
    # stale file can never keep serving a withdrawn event.
    published = {f"tnr{item['tournamentID']}.json" for item in events}
    for path in OUTPUT.glob("tnr*.json"):
        if path.name not in published:
            path.unlink()
    fact_inputs = totals.pop("factInputs", {})
    manifest = stamp({
        "schemaVersion": 2,
        "totals": totals,
        "events": events,
        "factInputs": fact_inputs,
    })
    write_json(OUTPUT / "manifest.json", manifest, ensure_ascii=False, indent=2)
    print(json.dumps(totals, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
