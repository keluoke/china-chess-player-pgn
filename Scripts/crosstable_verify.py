#!/usr/bin/env python3
"""Offline Chess-Results crosstable (art=4) parser, verifier, and M3 diff tool.

Separates:
- Unique Rk. -> SNo mapping using starting-rank player metadata (never silently
  pretending rank numbers are starting numbers).
- Played OTB games vs forfeits vs byes/unpaired vs unknown cells.
- Bidirectional pairing symmetry and per-player score conservation.
- Exact diff against structured M3 event JSON (surfacing missing rounds such as
  tnr1571719 Round 9).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections import Counter, defaultdict
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def _norm_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", (value or "").casefold()).strip()


def _parse_float(value: str | None) -> float | None:
    text = (value or "").strip().replace("½", ".5").replace(",", ".")
    if not text:
        return None
    if text == ".5":
        return 0.5
    try:
        return float(text)
    except ValueError:
        return None


def _build_player_index(starting_players: list[dict[str, Any]] | dict[str, dict[str, Any]] | None):
    rows: list[dict[str, Any]] = []
    if isinstance(starting_players, dict):
        rows = list(starting_players.values())
    elif isinstance(starting_players, list):
        rows = list(starting_players)
    by_name_fide: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_name_rtg_fed: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    by_name: dict[str, list[str]] = defaultdict(list)
    for p in rows:
        sno = str(p.get("playerNo") or "").strip()
        if not sno:
            continue
        name = _norm_name(p.get("name"))
        fide = re.sub(r"\D", "", str(p.get("fideID") or ""))
        rtg = re.sub(r"\D", "", str(p.get("rating") or ""))
        fed = str(p.get("federation") or "").strip().upper()
        if name and fide:
            by_name_fide[(name, fide)].append(sno)
        if name:
            by_name_rtg_fed[(name, rtg, fed)].append(sno)
            by_name[name].append(sno)
    return by_name_fide, by_name_rtg_fed, by_name


def _resolve_sno(
    *,
    explicit_sno: str,
    name: str,
    fide: str,
    rtg: str,
    fed: str,
    rk: str,
    indexes,
    has_starting_players: bool,
) -> tuple[str, str]:
    """Return (playerNo, status) where status in explicit/mapped-*/unmapped/ambiguous/rank-only."""
    if explicit_sno:
        return explicit_sno, "explicit"
    if not has_starting_players:
        return rk, "rank-only"
    by_name_fide, by_name_rtg_fed, by_name = indexes
    n = _norm_name(name)
    f = re.sub(r"\D", "", fide or "")
    r = re.sub(r"\D", "", rtg or "")
    fd = (fed or "").strip().upper()
    if n and f:
        hits = list(dict.fromkeys(by_name_fide.get((n, f), [])))
        if len(hits) == 1:
            return hits[0], "mapped-fide"
        if len(hits) > 1:
            return "", "ambiguous"
    if n:
        hits = list(dict.fromkeys(by_name_rtg_fed.get((n, r, fd), [])))
        if len(hits) == 1:
            return hits[0], "mapped-rtg-fed"
        if len(hits) > 1:
            return "", "ambiguous"
        hits = list(dict.fromkeys(by_name.get(n, [])))
        if len(hits) == 1:
            return hits[0], "mapped-name"
        if len(hits) > 1:
            return "", "ambiguous"
    return "", "unmapped"


def parse_crosstable(
    html_text: str,
    base_url: str,
    *,
    starting_players: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse art=4 crosstable HTML with explicit Rk->SNo mapping and self-checks."""
    from sync_chess_results_event import clean, normalized_header, parse_html

    parser = parse_html(html_text, base_url)
    target_table = None
    for tbl in parser.tables:
        if len(tbl) < 3:
            continue
        hdrs = [normalized_header(c.text) for c in tbl[0]]
        if "name" in hdrs and any(re.fullmatch(r"\d+\.?(?:rd)?", h) for h in hdrs):
            target_table = tbl
            break
    if target_table is None:
        return {"found": False, "tableCount": len(parser.tables)}

    hdrs = [normalized_header(c.text) for c in target_table[0]]
    raw_hdrs = [c.text for c in target_table[0]]
    round_cols = [
        (i, int(re.match(r"(\d+)", h).group(1)))
        for i, h in enumerate(hdrs)
        if re.fullmatch(r"\d+\.?(?:rd)?", h)
    ]
    idx_rk = next((i for i, h in enumerate(hdrs) if h in {"rk", "rank"}), None)
    idx_sno = next((i for i, h in enumerate(hdrs) if h in {"sno", "no"}), None)
    idx_name = next((i for i, h in enumerate(hdrs) if h == "name"), None)
    idx_fide = next((i for i, h in enumerate(hdrs) if h == "fideid"), None)
    idx_rtg = next((i for i, h in enumerate(hdrs) if h == "rtg"), None)
    idx_fed = next((i for i, h in enumerate(hdrs) if h == "fed"), None)
    idx_pts = next((i for i, h in enumerate(hdrs) if h in {"pts", "pts."}), None)
    tb_indices = [i for i, h in enumerate(hdrs) if h.startswith("tb")]

    has_starting = bool(starting_players)
    indexes = _build_player_index(starting_players)
    raw_rows: list[dict[str, Any]] = []
    rk_to_id: dict[str, str] = {}
    mapping_counts: Counter[str] = Counter()
    fide_count = 0

    for row in target_table[1:]:
        if idx_name is None or idx_name >= len(row):
            continue
        name = clean(row[idx_name].text)
        if not name:
            continue
        rk = clean(row[idx_rk].text) if idx_rk is not None and idx_rk < len(row) else ""
        explicit_sno = clean(row[idx_sno].text) if idx_sno is not None and idx_sno < len(row) else ""
        fide = clean(row[idx_fide].text) if idx_fide is not None and idx_fide < len(row) else ""
        rtg = clean(row[idx_rtg].text) if idx_rtg is not None and idx_rtg < len(row) else ""
        fed = clean(row[idx_fed].text) if idx_fed is not None and idx_fed < len(row) else ""
        pts = _parse_float(clean(row[idx_pts].text)) if idx_pts is not None and idx_pts < len(row) else None
        if re.fullmatch(r"\d{5,10}", fide):
            fide_count += 1
        pid, map_status = _resolve_sno(
            explicit_sno=explicit_sno,
            name=name,
            fide=fide,
            rtg=rtg,
            fed=fed,
            rk=rk,
            indexes=indexes,
            has_starting_players=has_starting,
        )
        mapping_counts[map_status] += 1
        if rk and pid:
            rk_to_id[rk] = pid
        cells = {rno: (clean(row[col_i].text) if col_i < len(row) else "") for col_i, rno in round_cols}
        raw_rows.append({
            "rk": rk,
            "pid": pid,
            "mapStatus": map_status,
            "name": name,
            "pts": pts,
            "cells": cells,
        })

    # Opponent numbers in Chess-Results art=4 crosstables refer to the row's
    # Rk. number when SNo is absent, or to SNo when SNo is present.
    opp_is_rank = idx_sno is None
    played_edges: dict[tuple[int, str, str], list[tuple[str, str, str]]] = {}
    forfeit_edges: dict[tuple[int, str, str], list[tuple[str, str, str]]] = {}
    bye_cells = 0
    unknown_cells: list[str] = []
    forfeit_cell_samples: list[str] = []
    score_anomalies: list[dict[str, Any]] = []
    score_checked = 0

    points_map = {"1": 1.0, "0": 0.0, "0.5": 0.5, "½": 0.5, "=": 0.5}

    for r in raw_rows:
        pid = r["pid"]
        row_sum = 0.0
        row_parseable = True
        for rno, cell in r["cells"].items():
            if not cell:
                continue
            m = re.fullmatch(r"(\d+)([wb])([01½=]|0\.5)([kKfF+\-*]*)", cell)
            if m:
                opp_ref, color, res, flag = m.groups()
                norm_res = "0.5" if res in {"½", "="} else res
                row_sum += points_map[norm_res]
                opp_id = rk_to_id.get(opp_ref, "") if opp_is_rank else opp_ref
                if not pid or not opp_id:
                    continue
                w_no, b_no = (pid, opp_id) if color == "w" else (opp_id, pid)
                if flag:
                    forfeit_cell_samples.append(cell)
                    forfeit_edges.setdefault((rno, w_no, b_no), []).append((pid, color, norm_res + flag))
                else:
                    played_edges.setdefault((rno, w_no, b_no), []).append((pid, color, norm_res))
                continue
            mf = re.fullmatch(r"(\d+)([wb])([+\-])", cell)
            if mf:
                opp_ref, color, sign = mf.groups()
                norm_res = "1" if sign == "+" else "0"
                row_sum += points_map[norm_res]
                forfeit_cell_samples.append(cell)
                opp_id = rk_to_id.get(opp_ref, "") if opp_is_rank else opp_ref
                if not pid or not opp_id:
                    continue
                w_no, b_no = (pid, opp_id) if color == "w" else (opp_id, pid)
                forfeit_edges.setdefault((rno, w_no, b_no), []).append((pid, color, norm_res + sign))
                continue
            # Bye / unpaired / non-pairing score cells: "-1", "+1", "-½", "-0", "1", "½", "0", "not paired"
            mb = re.fullmatch(r"([+\-]?)(1|0|½|0\.5)", cell)
            if mb:
                row_sum += points_map["0.5" if mb.group(2) == "½" else mb.group(2)]
                bye_cells += 1
            elif cell.casefold() in {"- -", "--", "-", "bye", "not paired", "notplayed"}:
                bye_cells += 1
            else:
                row_parseable = False
                if len(unknown_cells) < 20:
                    unknown_cells.append(cell)
        if r["pts"] is not None and row_parseable:
            score_checked += 1
            if abs(row_sum - r["pts"]) > 1e-6:
                score_anomalies.append({
                    "rk": r["rk"],
                    "playerNo": pid,
                    "name": r["name"],
                    "reportedPts": r["pts"],
                    "computedPts": row_sum,
                })

    def _symmetry(edges_map: dict[tuple[int, str, str], list[tuple[str, str, str]]]) -> tuple[int, int, int]:
        ok = conflict = single = 0
        opp_res = {"1": "0", "0": "1", "0.5": "0.5"}
        for obs in edges_map.values():
            if len(obs) == 2:
                (_, _, r1), (_, _, r2) = obs
                b1, b2 = r1.rstrip("kKfF+-*"), r2.rstrip("kKfF+-*")
                if opp_res.get(b1) == b2:
                    ok += 1
                else:
                    conflict += 1
            else:
                single += 1
        return ok, conflict, single

    all_edges = {**played_edges, **forfeit_edges}
    for k, v in forfeit_edges.items():
        if k in played_edges:
            all_edges[k] = played_edges[k] + v
    sym_ok, sym_conflict, single_sided = _symmetry(all_edges)

    if idx_sno is not None:
        id_mode = "explicit-sno"
    elif has_starting:
        id_mode = "mapped-to-sno"
    else:
        id_mode = "rank-only"

    return {
        "found": True,
        "idMode": id_mode,
        "headers": raw_hdrs,
        "hasStartingNo": idx_sno is not None,
        "hasRank": idx_rk is not None,
        "hasFideID": idx_fide is not None,
        "hasPts": idx_pts is not None,
        "tieBreakColumns": len(tb_indices),
        "rowsParsed": len(raw_rows),
        "fideRows": fide_count,
        "mappingCounts": dict(mapping_counts),
        "unmappedRows": mapping_counts.get("unmapped", 0),
        "ambiguousRows": mapping_counts.get("ambiguous", 0),
        "roundColumns": [r for _, r in round_cols],
        "playedEdges": len(played_edges),
        "forfeitEdges": len(forfeit_edges),
        "uniquePairEdges": len(all_edges),
        "byeCells": bye_cells,
        "symmetricAgree": sym_ok,
        "symmetricConflict": sym_conflict,
        "singleSided": single_sided,
        "scoreChecked": score_checked,
        "scoreAnomalies": len(score_anomalies),
        "scoreAnomalySamples": score_anomalies[:10],
        "specialCellSamples": list(dict.fromkeys(forfeit_cell_samples + unknown_cells))[:20],
        "unknownCells": unknown_cells[:20],
        "_edges": {
            (r, w, b): obs[0][2].rstrip("kKfF+-*") if obs[0][1] == "w" else (
                "1" if obs[0][2].rstrip("kKfF+-*") == "0" else
                "0" if obs[0][2].rstrip("kKfF+-*") == "1" else "0.5"
            )
            for (r, w, b), obs in all_edges.items()
        },
        "_forfeitKeys": set(forfeit_edges),
    }


def _norm_m3_result(value: str) -> str | None:
    text = re.sub(r"\s+", "", (value or "").strip()).replace("½", "1/2")
    if text in {"1-0", "1-0K", "1-0k", "+--", "1-0F"} or text.startswith("1-0"):
        return "1"
    if text in {"0-1", "0-1K", "0-1k", "--+", "0-1F"} or text.startswith("0-1"):
        return "0"
    if text in {"1/2-1/2", "1/2-1/2K"} or text.startswith("1/2-1/2"):
        return "0.5"
    return None


def diff_crosstable_vs_m3(crosstable_result: dict[str, Any], m3_json: dict[str, Any]) -> dict[str, Any]:
    """Compare parsed crosstable edges against M3 non-bye pairings.

    R16: Never count an unknown result on either side as a result match.
    Separately report pairingPresent, colorAgree, resultAgree, resultUnknown,
    resultConflict, flippedColor, and missingInCrosstable.
    """
    ct_edges: dict[tuple[int, str, str], str] = crosstable_result.get("_edges") or {}
    m3_edges: dict[tuple[int, str, str], str] = {}
    m3_byes = 0
    m3_forfeits = 0
    for rrow in m3_json.get("rounds") or []:
        rno = int(rrow.get("round") or 0)
        for pair in rrow.get("pairings") or []:
            wn = str((pair.get("white") or {}).get("playerNo") or "")
            bn = str((pair.get("black") or {}).get("playerNo") or "")
            res = str(pair.get("result") or "").strip()
            if not wn or not bn:
                m3_byes += 1
                continue
            if re.search(r"[kKfF+]|--|\+-|-\+", res):
                m3_forfeits += 1
            m3_edges[(rno, wn, bn)] = res

    pairing_present = color_agree = result_agree = result_unknown = result_conflict = 0
    color_flip = only_in_m3 = 0
    unknown_samples: list[dict[str, Any]] = []
    conflict_samples: list[dict[str, Any]] = []
    flipped_samples: list[dict[str, Any]] = []
    missing_samples: list[dict[str, Any]] = []
    for (rno, wn, bn), raw_res in sorted(m3_edges.items()):
        if (rno, wn, bn) in ct_edges:
            pairing_present += 1
            color_agree += 1
            ct_res = ct_edges[(rno, wn, bn)]
            m3_norm = _norm_m3_result(raw_res)
            if m3_norm is None or ct_res not in {"1", "0", "0.5"}:
                result_unknown += 1
                if len(unknown_samples) < 10:
                    unknown_samples.append({"round": rno, "white": wn, "black": bn, "m3": raw_res, "crosstable": ct_res})
            elif m3_norm == ct_res:
                result_agree += 1
            else:
                result_conflict += 1
                if len(conflict_samples) < 10:
                    conflict_samples.append({"round": rno, "white": wn, "black": bn, "m3": raw_res, "crosstable": ct_res})
        elif (rno, bn, wn) in ct_edges:
            pairing_present += 1
            color_flip += 1
            if len(flipped_samples) < 10:
                flipped_samples.append({"round": rno, "white": wn, "black": bn})
        else:
            only_in_m3 += 1
            if len(missing_samples) < 10:
                missing_samples.append({"round": rno, "white": wn, "black": bn, "m3": raw_res})

    extra_keys = sorted(set(ct_edges) - set(m3_edges))
    extra_by_round: Counter[int] = Counter(r for r, _, _ in extra_keys)
    return {
        "m3Players": len(m3_json.get("players") or []),
        "m3Standings": len(m3_json.get("standings") or []),
        "m3Rounds": len(m3_json.get("rounds") or []),
        "m3NonByePairings": len(m3_edges),
        "m3Byes": m3_byes,
        "m3ForfeitLike": m3_forfeits,
        "pairingPresent": pairing_present,
        "colorAgree": color_agree,
        "resultAgree": result_agree,
        "resultUnknown": result_unknown,
        "resultConflict": result_conflict,
        "matchedExactColor": result_agree,
        "resultMismatch": result_conflict,
        "flippedColor": color_flip,
        "missingInCrosstable": only_in_m3,
        "extraInCrosstable": len(extra_keys),
        "extraInCrosstableByRound": dict(sorted(extra_by_round.items())),
        "resultUnknownSamples": unknown_samples,
        "resultConflictSamples": conflict_samples,
        "flippedColorSamples": flipped_samples,
        "missingSamples": missing_samples,
    }


def public_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Strip internal edge maps for JSON serialization."""
    return {k: v for k, v in result.items() if not k.startswith("_")}


def verify_crosstable(
    html_text: str,
    base_url: str,
    m3_json: dict[str, Any] | None = None,
    starting_players: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    players = starting_players if starting_players is not None else (m3_json.get("players") if m3_json else None)
    parsed = parse_crosstable(html_text, base_url, starting_players=players)
    if parsed.get("found") and m3_json:
        parsed["m3Comparison"] = diff_crosstable_vs_m3(parsed, m3_json)
    return public_summary(parsed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-tid", required=True, help="Tournament ID in EvidenceStore")
    parser.add_argument("--page-kind", default="crosstable-art4")
    parser.add_argument("--m3", type=pathlib.Path, help="Optional M3 event JSON path for diff")
    args = parser.parse_args()

    from evidence_store import EvidenceStore
    from sync_static_pgn import decode_response

    ev = EvidenceStore()
    rec = ev.get_latest("chess-results-event", args.evidence_tid, args.page_kind)
    if not rec:
        print(json.dumps({"ok": False, "error": f"No evidence blob for tnr{args.evidence_tid}/{args.page_kind}"}))
        return 1
    m3_json = json.loads(args.m3.read_text(encoding="utf-8")) if args.m3 and args.m3.is_file() else None
    summary = verify_crosstable(decode_response(rec["body"]), rec["url"], m3_json=m3_json)
    print(json.dumps({"ok": True, "tid": args.evidence_tid, **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
