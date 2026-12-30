"""Archive matching cannot depend on raw PGN typography or FIDE metadata."""
import io
from pathlib import Path
import sys
import tempfile
import unittest
import chess.pgn

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'Scripts'))
from brilliancy_archive import matching_games, choose_game, apply_reviewed_date
from build_static_player_pgn import game_fingerprint, stable_game_hash


class BrilliancyArchiveTests(unittest.TestCase):
    def test_canonical_moves_match_idless_game_with_different_typography(self):
        raw='[Event "Synthetic"]\n[White "Alpha"]\n[Black "Beta"]\n[Result "*"]\n\n1.e4 {synthetic comment} (1.d4 d5) e5 2.Nf3 Nc6 *'
        game=chess.pgn.read_game(io.StringIO(raw))
        canonical=game.accept(chess.pgn.StringExporter(headers=True,variations=False,comments=False))
        fingerprint=game_fingerprint(canonical)
        self.assertNotEqual(game_fingerprint(raw),fingerprint)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'docs/data/pgn/by-player/fide-1/all.pgn'
            path.parent.mkdir(parents=True);path.write_text(raw)
            result=matching_games(root,{fingerprint})
        self.assertEqual(result,{fingerprint:{stable_game_hash(raw):raw}})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'docs/data/pgn/by-player/fide-1/all.pgn'
            path.parent.mkdir(parents=True);path.write_text(raw)
            result=matching_games(root,{fingerprint},[{'movesSan':['e4','e5','Nf3','Nc6']}])
        self.assertIn(stable_game_hash(raw),result[fingerprint])

    def test_cosmetic_provider_copies_coalesce_but_different_dates_do_not(self):
        raw='[Event "Synthetic"]\n[Date "2026.01.01"]\n[White "Alpha"]\n[Black "Beta"]\n[Result "*"]\n\n1. e4 e5 *'
        other=raw.replace('Synthetic','Translated synthetic')
        board=chess.Board()
        candidate={'game':{'initialFen':board.fen(),'movesUci':['e2e4','e7e5'],'result':'*'},'event':{}}
        matches={stable_game_hash(x):x for x in (raw,other)}
        chosen=choose_game(candidate,matches)
        self.assertEqual(chosen,choose_game(candidate,dict(reversed(list(matches.items())))))
        different=other.replace('2026.01.01','2026.01.02')
        with self.assertRaisesRegex(ValueError,'NOT_UNIQUE'):
            choose_game(candidate,{stable_game_hash(x):x for x in (raw,different)})


    def test_reviewed_date_uses_original_date_without_changing_candidate_moves(self):
        raw = ('[Event "Synthetic"]\n[EventDate "2026.01.01"]\n[Date "2026.01.02"]\n'
               '[White "Alpha"]\n[Black "Beta"]\n[Result "*"]\n\n1. e4 e5 *')
        digest = stable_game_hash(raw)
        candidate = {
            'id': 'br-fixture', 'event': {'date': '2026.01.01'},
            'game': {'id': 'prior', 'initialFen': chess.Board().fen(),
                     'movesUci': ['e2e4', 'e7e5'], 'result': '*'},
        }
        proof = {'from': '2026.01.01', 'to': '2026.01.02', 'archiveSha256': digest}
        with self.assertRaisesRegex(ValueError, 'PROOF_MISMATCH'):
            apply_reviewed_date(candidate, {digest: raw.replace('2026.01.02', '2026.01.03')}, proof)
        self.assertEqual(candidate['event']['date'], '2026.01.01')
        with self.assertRaisesRegex(ValueError, 'NOT_UNIQUE'):
            apply_reviewed_date(
                {**candidate, 'game': {**candidate['game'], 'movesUci': ['d2d4', 'd7d5']}}, {digest: raw}, proof)
        apply_reviewed_date(candidate, {digest: raw}, proof)
        self.assertEqual(candidate['event']['date'], '2026.01.02')
        self.assertEqual(candidate['game']['id'], digest)
        self.assertEqual(candidate['game']['movesUci'], ['e2e4', 'e7e5'])
        apply_reviewed_date(candidate, {digest: raw}, proof)


    def test_reviewed_date_cross_archive_requires_exact_broadcast_proof(self):
        raw = ('[Event "Synthetic"]\n[EventDate "2026.01.02"]\n[Date "2026.01.02"]\n'
               '[White "Alpha"]\n[Black "Beta"]\n[Result "*"]\n\n1. e4 e5 *')
        previous = (raw.replace('2026.01.02', '2026.01.01')
                    .replace('[Result', '[BroadcastURL "https://lichess.org/broadcast/example"]\n[Result'))
        canonical = chess.pgn.read_game(io.StringIO(raw)).accept(
            chess.pgn.StringExporter(headers=True, variations=False, comments=False))
        item = {'id': 'br-fixture', 'event': {'date': '2026.01.01'},
                'game': {'fingerprint': game_fingerprint(canonical), 'id': 'previous',
                         'initialFen': chess.Board().fen(), 'movesUci': ['e2e4', 'e7e5'], 'result': '*'}}
        digest = stable_game_hash(raw)
        asset = 'docs/data/bulk/youth/pgn/U10/fixture.pgn'
        proof = {'from': '2026.01.01', 'to': '2026.01.02', 'archiveSha256': digest,
                 'previousBroadcast': {'asset': asset, 'gameIndex': 0, 'archiveSha256': stable_game_hash(previous)}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / asset
            path.parent.mkdir(parents=True)
            path.write_text(previous.replace('e4 e5', 'd4 d5'))
            with self.assertRaisesRegex(ValueError, 'PROOF_MISMATCH'):
                apply_reviewed_date(item, {digest: raw}, proof, root=root)
            self.assertEqual(item['event']['date'], '2026.01.01')
            path.write_text(previous)
            apply_reviewed_date(item, {digest: raw}, proof, root=root)
        self.assertEqual(item['event']['date'], '2026.01.02')
        self.assertEqual(item['game']['id'], digest)
        self.assertEqual(item['game']['movesUci'], ['e2e4', 'e7e5'])

    def test_reviewed_date_multiday_event_date_and_strict_rejections(self):
        from brilliancy_archive import load_date_corrections
        raw = ('[Event "Multi-day"]\n[EventDate "2026.08.22"]\n[Date "2026.08.29"]\n'
               '[White "Zuo, Junyu"]\n[Black "Lee, Jiwoo"]\n[Result "1-0"]\n\n1. e4 e5 1-0')
        previous = (
            '[Event "Multi-day"]\n[Date "2026.08.21"]\n'
            '[White "Zuo, Junyu"]\n[Black "Lee, Jiwoo"]\n'
            '[BroadcastURL "https://lichess.org/broadcast/example"]\n[Result "1-0"]\n\n1. e4 e5 1-0'
        )
        canonical = chess.pgn.read_game(io.StringIO(raw)).accept(
            chess.pgn.StringExporter(headers=True, variations=False, comments=False))
        digest = stable_game_hash(raw)
        asset = 'docs/data/bulk/youth/pgn/U12/multiday.pgn'
        item_id = 'br-' + ('a' * 64)
        base_item = {
            'id': item_id,
            'event': {'date': '2026.08.21'},
            'game': {
                'fingerprint': game_fingerprint(canonical),
                'id': 'prev',
                'initialFen': chess.Board().fen(),
                'movesUci': ['e2e4', 'e7e5'],
                'result': '1-0',
            },
        }
        proof = {
            'from': '2026.08.21',
            'to': '2026.08.29',
            'eventDate': '2026.08.22',
            'archiveSha256': digest,
            'previousBroadcast': {
                'asset': asset,
                'gameIndex': 0,
                'archiveSha256': stable_game_hash(previous),
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / asset
            path.parent.mkdir(parents=True)
            path.write_text(previous, encoding='utf-8')

            # Wrong eventDate (does not match header) rejected without mutating item
            item_bad_ev = {**base_item, 'event': dict(base_item['event']), 'game': dict(base_item['game'])}
            with self.assertRaisesRegex(ValueError, 'PROOF_MISMATCH'):
                apply_reviewed_date(item_bad_ev, {digest: raw}, {**proof, 'eventDate': '2026.08.23'}, root=root)
            self.assertEqual(item_bad_ev['event']['date'], '2026.08.21')

            # eventDate > to rejected in loader and apply
            bad_cfg = root / 'data/manual/brilliancies/archive-date-corrections.json'
            bad_cfg.parent.mkdir(parents=True)
            import json
            bad_cfg.write_text(json.dumps({
                'schemaVersion': 1,
                'items': {item_id: {**proof, 'eventDate': '2026.08.30'}},
            }), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'CORRECTIONS_INVALID'):
                load_date_corrections(root)

            # Wrong player name between previous broadcast and official archive rejected
            wrong_player_prev = previous.replace('Lee, Jiwoo', 'Other, Player')
            path.write_text(wrong_player_prev, encoding='utf-8')
            wrong_player_proof = {
                **proof,
                'previousBroadcast': {**proof['previousBroadcast'], 'archiveSha256': stable_game_hash(wrong_player_prev)},
            }
            item_bad_p = {**base_item, 'event': dict(base_item['event']), 'game': dict(base_item['game'])}
            with self.assertRaisesRegex(ValueError, 'PROOF_MISMATCH'):
                apply_reviewed_date(item_bad_p, {digest: raw}, wrong_player_proof, root=root)

            # Wrong game date rejected
            path.write_text(previous, encoding='utf-8')
            item_bad_dt = {**base_item, 'event': dict(base_item['event']), 'game': dict(base_item['game'])}
            with self.assertRaisesRegex(ValueError, 'PROOF_MISMATCH'):
                apply_reviewed_date(item_bad_dt, {digest: raw}, {**proof, 'to': '2026.08.28'}, root=root)

            # Multi-candidate conflicting dates without correction still raises NOT_UNIQUE
            alt = raw.replace('2026.08.29', '2026.08.28')
            with self.assertRaisesRegex(ValueError, 'NOT_UNIQUE'):
                choose_game(base_item, {digest: raw, stable_game_hash(alt): alt})

            # Valid multi-day correction passes and preserves game moves/result
            item_ok = {**base_item, 'event': dict(base_item['event']), 'game': dict(base_item['game'])}
            apply_reviewed_date(item_ok, {digest: raw}, proof, root=root)
            self.assertEqual(item_ok['event']['date'], '2026.08.29')
            self.assertEqual(item_ok['game']['id'], digest)
            self.assertEqual(item_ok['game']['movesUci'], ['e2e4', 'e7e5'])


if __name__=='__main__':unittest.main()
