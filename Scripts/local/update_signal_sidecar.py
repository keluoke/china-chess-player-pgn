#!/usr/bin/env python3
"""P2B-0B read-only update-signal sidecar (never suppresses formal rechecks).

Evaluates normalized HTML content hashing against real EvidenceStore
multi-snapshot pairs (e.g. 1475608 Round 3 noise vs Round 3->4 flip) and
controlled synthetic mutations (score edit, standings revision, late PGN,
withdraw/re-upload, mirror-node/timestamp noise).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sqlite3
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from evidence_store import EvidenceStore  # noqa: E402
from source_policy import local_state_root  # noqa: E402
from sync_static_pgn import decode_response  # noqa: E402

_VOLATILE_ATTR_RE = [
    re.compile(r'(<input[^>]*name=["\']__VIEWSTATE(?:GENERATOR)?["\'][^>]*value=["\'])[^"\']*(["\'])', re.I),
    re.compile(r'(<input[^>]*name=["\']__EVENTVALIDATION["\'][^>]*value=["\'])[^"\']*(["\'])', re.I),
    re.compile(r"(Servertime\s*[:：]?\s*)[0-9./:\s-]+", re.I),
    re.compile(r"(Last\s+update\s*[:：]?\s*)[0-9./:\s-]+", re.I),
    re.compile(r"https?://s[1-9]\.chess-results\.com", re.I),
    re.compile(r"([?&])SNode=[^&\"'\s]+", re.I),
]


def normalize_html_for_signal(html_text: str) -> str:
    text = html_text
    for pat in _VOLATILE_ATTR_RE[:2]:
        text = pat.sub(r"\1__STRIPPED__\2", text)
    for pat in _VOLATILE_ATTR_RE[2:4]:
        text = pat.sub(r"\1__TIME__", text)
    text = _VOLATILE_ATTR_RE[4].sub("https://chess-results.com", text)
    text = _VOLATILE_ATTR_RE[5].sub(r"\1SNode=__NODE__", text)
    return re.sub(r"\s+", " ", text).strip()


def signal_sha256(html_text: str) -> str:
    return hashlib.sha256(normalize_html_for_signal(html_text).encode("utf-8")).hexdigest()


def evaluate_pair(label: str, html_a: str, html_b: str, *, business_changed: bool) -> dict[str, Any]:
    raw_a = hashlib.sha256(html_a.encode("utf-8")).hexdigest()
    raw_b = hashlib.sha256(html_b.encode("utf-8")).hexdigest()
    norm_a = signal_sha256(html_a)
    norm_b = signal_sha256(html_b)
    norm_changed = norm_a != norm_b
    if business_changed and norm_changed:
        outcome = "truePositive"
    elif business_changed and not norm_changed:
        outcome = "falseNegative"
    elif not business_changed and norm_changed:
        outcome = "falsePositive"
    else:
        outcome = "trueNegative"
    return {
        "label": label,
        "businessChanged": business_changed,
        "rawChanged": raw_a != raw_b,
        "normChanged": norm_changed,
        "normShaA": norm_a[:16],
        "normShaB": norm_b[:16],
        "outcome": outcome,
    }


def run_synthetic_suite() -> list[dict[str, Any]]:
    base = (
        '<html><body><h2>Open</h2>'
        '<form action="https://s2.chess-results.com/tnr1.aspx?lan=1&SNode=S0">'
        '<input type="hidden" name="__VIEWSTATE" value="AAA"/>'
        '<input type="hidden" name="__EVENTVALIDATION" value="BBB"/>'
        '<div>Servertime 30.12.2026 10:00:00</div>'
        '<div>Last update 30.12.2026 09:50:00</div>'
        '<table><tr><td>1</td><td>Player A</td><td>1-0</td></tr></table>'
        '</form></body></html>'
    )
    cases = [
        ("timestamp-and-viewstate-noise", base, base.replace("AAA", "ZZZ").replace("10:00:00", "12:30:00").replace("09:50:00", "12:25:00"), False),
        ("mirror-node-and-snode-shift", base, base.replace("s2.chess-results.com", "s3.chess-results.com").replace("SNode=S0", "SNode=S1"), False),
        ("existing-round-score-edit", base, base.replace("1-0", "0-1"), True),
        ("standings-revision", base, base.replace("<td>1</td>", "<td>2</td>"), True),
        ("late-pgn-added", base, base.replace("</table>", '<tr><td><a href="pgn.aspx?g=1">PGN</a></td></tr></table>'), True),
        ("withdraw-and-reupload", base, base.replace("Player A", "Player B"), True),
    ]
    return [evaluate_pair(lbl, a, b, business_changed=chg) for lbl, a, b, chg in cases]


def evaluate_evidence_pairs(ev_root: pathlib.Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    idx = ev_root / "index.sqlite"
    if not idx.is_file():
        return results
    store = EvidenceStore(ev_root)
    conn = sqlite3.connect(str(idx))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, target_id, page_kind, sha256, raw_bytes, fetched_at FROM records WHERE target_id='1475608' AND page_kind IN ('live-t2-art1', 'r2-h07-art1') ORDER BY fetched_at ASC"
        ).fetchall()
    finally:
        conn.close()
    decoded = []
    for r in rows:
        try:
            decoded.append((dict(r), decode_response(store.read_blob(r["sha256"], r["raw_bytes"]))))
        except Exception:
            continue
    for i in range(1, len(decoded)):
        ma, ta = decoded[i - 1]
        mb, tb = decoded[i]
        ra = re.search(r"Rank after Round\s*(\d+)", ta, re.I)
        rb = re.search(r"Rank after Round\s*(\d+)", tb, re.I)
        biz_chg = bool(ra and rb and ra.group(1) != rb.group(1))
        results.append(evaluate_pair(
            f"1475608:{ma['id']}->{mb['id']}(R{ra.group(1) if ra else '?'}->R{rb.group(1) if rb else '?'})",
            ta, tb, business_changed=biz_chg,
        ))
    return results


def build_report(ev_root: pathlib.Path) -> dict[str, Any]:
    all_cases = evaluate_evidence_pairs(ev_root) + run_synthetic_suite()
    counts = {"truePositive": 0, "falsePositive": 0, "falseNegative": 0, "trueNegative": 0, "unknown": 0}
    for c in all_cases:
        counts[c["outcome"]] = counts.get(c["outcome"], 0) + 1
    return {
        "schemaVersion": 1,
        "suppressesFormalRecheck": False,
        "networkRequests": 0,
        "productionWrites": 0,
        "summary": counts,
        "realPairsCount": sum(1 for c in all_cases if c["label"].startswith("1475608:")),
        "syntheticPairsCount": sum(1 for c in all_cases if not c["label"].startswith("1475608:")),
        "insufficientSamplesNote": "Only 1 real live round flip observed so far (1475608 R3->R4); keep sidecar-only.",
        "cases": all_cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-store", type=pathlib.Path, default=local_state_root() / "evidence-store")
    parser.add_argument("--out", type=pathlib.Path)
    args = parser.parse_args()
    report = build_report(args.evidence_store)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
