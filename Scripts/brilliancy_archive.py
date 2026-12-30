"""Find exact archived PGNs by game fingerprint without relying on player IDs."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import io
import json
import re
import chess.pgn

import build_static_player_pgn as pgn_helper


DATE_CORRECTIONS = Path("data/manual/brilliancies/archive-date-corrections.json")


def load_date_corrections(root: Path) -> dict:
    path = root / DATE_CORRECTIONS
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ValueError("BRILLIANCY_ARCHIVE_DATE_CORRECTIONS_INVALID")
    obj = json.loads(path.read_text(encoding="utf-8"))
    rows = obj.get("items") if isinstance(obj, dict) else None
    if not isinstance(rows, dict) or obj.get("schemaVersion") != 1:
        raise ValueError("BRILLIANCY_ARCHIVE_DATE_CORRECTIONS_INVALID")
    allowed_keys = (
        {"from", "to", "archiveSha256"},
        {"from", "to", "archiveSha256", "previousBroadcast"},
        {"from", "to", "archiveSha256", "previousBroadcast", "eventDate"},
    )
    for item_id, row in rows.items():
        if (not re.fullmatch(r"br-[0-9a-f]{64}", item_id)
                or not isinstance(row, dict)
                or set(row) not in allowed_keys
                or not all(isinstance(row[k], str) for k in ("from", "to", "archiveSha256"))
                or not re.fullmatch(r"[0-9a-f]{64}", row["archiveSha256"])
                or row["from"] == row["to"]
                or any(not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", row[k]) for k in ("from", "to"))):
            raise ValueError("BRILLIANCY_ARCHIVE_DATE_CORRECTIONS_INVALID")
        if "eventDate" in row:
            ev_date = row["eventDate"]
            if (not isinstance(ev_date, str)
                    or not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", ev_date)
                    or ev_date > row["to"]):
                raise ValueError("BRILLIANCY_ARCHIVE_DATE_CORRECTIONS_INVALID")
        if "previousBroadcast" in row:
            previous = row["previousBroadcast"]
            if (not isinstance(previous, dict)
                    or set(previous) != {"asset", "gameIndex", "archiveSha256"}
                    or not isinstance(previous["asset"], str)
                    or not re.fullmatch(r"docs/data/bulk/youth/pgn/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.pgn", previous["asset"])
                    or type(previous["gameIndex"]) is not int or previous["gameIndex"] < 0
                    or not isinstance(previous["archiveSha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", previous["archiveSha256"])):
                raise ValueError("BRILLIANCY_ARCHIVE_DATE_CORRECTIONS_INVALID")
    return rows


def _norm_player_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()


def verify_previous_broadcast(
    root: Path | None,
    item: dict,
    proof: dict,
    previous_date: str,
    *,
    target_headers: dict[str, str] | None = None,
) -> bool:
    if root is None:
        return False
    asset = root.resolve() / proof["asset"]
    if asset.resolve() != asset.absolute() or not asset.is_file():
        return False
    games = pgn_helper.split_pgn_games(asset.read_text(encoding="utf-8"))
    index = proof["gameIndex"]
    if not 0 <= index < len(games):
        return False
    raw = games[index]
    if pgn_helper.stable_game_hash(raw) != proof["archiveSha256"]:
        return False
    game = chess.pgn.read_game(io.StringIO(raw))
    if game is None or game.errors:
        return False
    if target_headers is not None:
        for side in ("White", "Black"):
            if _norm_player_name(game.headers.get(side)) != _norm_player_name(target_headers.get(side)):
                return False
    canonical = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))
    return (game.headers.get("Date") == previous_date
            and game.headers.get("BroadcastURL", "").startswith("https://lichess.org/broadcast/")
            and pgn_helper.game_fingerprint(canonical) == item["game"]["fingerprint"]
            and game.board().fen() == item["game"]["initialFen"]
            and [move.uci() for move in game.mainline_moves()] == item["game"]["movesUci"]
            and game.headers.get("Result") == item["game"]["result"])


def apply_reviewed_date(item: dict, matches: dict[str, str], correction: dict, *, root: Path | None = None) -> None:
    """Verify both dates from the exact original, then run the normal rebind gate."""
    expected = correction["archiveSha256"]
    raw = matches.get(expected)
    when = item.get("event", {}).get("date")
    if (not raw or pgn_helper.stable_game_hash(raw) != expected
            or when not in (correction["from"], correction["to"])):
        raise ValueError(f"BRILLIANCY_ARCHIVE_DATE_PROOF_MISMATCH: {item['id']}")
    headers = pgn_helper.pgn_headers(raw)
    previous = correction.get("previousBroadcast")
    if previous is not None:
        expected_event_date = correction.get("eventDate") or correction["to"]
        if expected_event_date > correction["to"]:
            raise ValueError(f"BRILLIANCY_ARCHIVE_DATE_PROOF_MISMATCH: {item['id']}")
        date_proof = (
            headers.get("EventDate") == expected_event_date
            and verify_previous_broadcast(root, item, previous, correction["from"], target_headers=headers)
        )
    else:
        date_proof = headers.get("EventDate") == correction["from"]
    if not date_proof or headers.get("Date") != correction["to"]:
        raise ValueError(f"BRILLIANCY_ARCHIVE_DATE_PROOF_MISMATCH: {item['id']}")
    proposed = {**item, "event": {**item["event"], "date": correction["to"]}}
    if choose_game(proposed, matches) != expected:
        raise ValueError(f"BRILLIANCY_ARCHIVE_DATE_PROOF_NOT_UNIQUE: {item['id']}")
    # Update the projection only, never the approved data or engine proof.
    item["event"] = proposed["event"]
    item["game"]["id"] = expected


def move_signature(value: str) -> str:
    """Cheap prefilter only; every surviving game is parsed and fingerprinted."""
    value = re.sub(r'^\[[^\]]*\]\s*$', '', value, flags=re.MULTILINE)
    result = []; variation = comment = 0; semicolon = False
    for char in value:
        if semicolon:
            if char == '\n': semicolon = False
            continue
        if char == ';' and not comment:
            semicolon = True; continue
        if char == '{': comment += 1; continue
        if char == '}' and comment: comment -= 1; continue
        if comment: continue
        if char == '(': variation += 1; continue
        if char == ')' and variation: variation -= 1; continue
        if not variation: result.append(char)
    value = re.sub(r'\$\d+|\d+\.(\.\.)?|\.\.\.', ' ', ''.join(result))
    value = re.sub(r'[?!+#=]', '', value)
    tokens = []
    for token in value.split():
        if token in ('*', '1-0', '0-1', '1/2-1/2', '½-½', 'e.p.'):
            continue
        token = token.replace('0', 'O')
        squares = re.findall(r'[a-h][1-8]', token)
        if squares:
            piece = token[0] if token[0] in 'KQRBN' else 'P'
            promotion = token[-1] if token[-1] in 'QRBN' else ''
            token = piece + squares[-1] + promotion
        tokens.append(token)
    return '|'.join(tokens)


def matching_games(root: Path, fingerprints: set[str], games=None) -> dict[str, dict[str, str]]:
    """Return only requested games, grouped by fingerprint and exact PGN hash.

    Player archive paths are provenance, never evidence that a PGN name has a
    verified FIDE identity. Multiple copies with the same body are collapsed;
    distinct bodies remain visible to the caller's ambiguity gate.
    """
    matches: dict[str, dict[str, str]] = defaultdict(dict)
    if not fingerprints:
        return matches
    directory = root / "docs/data/pgn/by-player"
    seen = set()
    signatures = ({move_signature(' '.join(game['movesSan'])) for game in games}
                  if games and all(game.get('movesSan') for game in games) else None)
    for path in sorted(directory.glob("fide-*/all.pgn")):
        for raw in pgn_helper.split_pgn_games(path.read_text(encoding="utf-8")):
            game_hash = pgn_helper.stable_game_hash(raw)
            if game_hash in seen:
                continue
            seen.add(game_hash)
            if signatures is not None and move_signature(raw) not in signatures:
                continue
            game = chess.pgn.read_game(io.StringIO(raw))
            if game is None or game.errors:
                continue
            # Queue fingerprints use canonical, comment-free export. Raw PGN
            # spacing/move numbers differ and must not disqualify ID-less games.
            canonical = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))
            fingerprint = pgn_helper.game_fingerprint(canonical)
            if fingerprint in fingerprints:
                matches[fingerprint].setdefault(game_hash, raw)
    return matches


def choose_game(candidate: dict, matches: dict[str, str]) -> str:
    """Coalesce provider cosmetics only after proving identical full game facts."""
    def date(value):
        if not isinstance(value, str):
            return None
        parts = re.fullmatch(r'(\d{4})[.-](\d{1,2})[.-](\d{1,2})', value)
        return tuple(map(int, parts.groups())) if parts else None
    wanted_date = date(candidate.get('event', {}).get('date'))
    wanted_event = candidate.get('event', {}).get('id')
    wanted_event = str(wanted_event) if wanted_event and wanted_event != 'event-unknown' else None
    facts, choices = {}, []
    for game_hash, raw in matches.items():
        game = chess.pgn.read_game(io.StringIO(raw))
        if game is None or game.errors:
            continue
        headers = game.headers
        observed_date = date(headers.get('Date'))
        event = headers.get('TournamentID') or headers.get('EventID')
        if ((wanted_date and observed_date and wanted_date != observed_date)
                or (wanted_event and event and wanted_event != event)
                or game.board().fen() != candidate['game']['initialFen']
                or [m.uci() for m in game.mainline_moves()] != candidate['game']['movesUci']
                or headers.get('Result') != candidate['game']['result']):
            continue
        values = {'date': observed_date, 'event': event,
                  'white': headers.get('WhiteFideId'), 'black': headers.get('BlackFideId')}
        for field, value in values.items():
            if value and value not in ('?', '0'):
                facts.setdefault(field, set()).add(value)
        completeness = sum(bool(v) for v in values.values())
        choices.append((-completeness, game_hash))
    if not choices or any(len(values) > 1 for values in facts.values()):
        raise ValueError('ORIGINAL_GAME_MATCH_NOT_UNIQUE')
    return min(choices)[1]
