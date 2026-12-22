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


if __name__=='__main__':unittest.main()
