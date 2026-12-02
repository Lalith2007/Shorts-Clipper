import unittest

from backend.editing.loop_rank import rank_loops
from tests.test_opening_rank import word


class LoopRankTests(unittest.TestCase):
    def test_only_rank_grounded_opening_and_ending(self):
        clips = [{'start': 0, 'end': 15}, {'start': 25, 'end': 40}]
        rows = [word(25.1, 25.9, 'pickup truck'), word(38.9, 39.8, 'truck pickup')]
        transcript = {'segments': [{'words': rows}]}
        self.assertIs(rank_loops(clips, transcript, 0), clips)
        expected = [clips[1] | {'loop_strength': 1.0}, clips[0]]
        self.assertEqual(rank_loops(clips, transcript, .8), expected)
        self.assertEqual(clips[1], {'start': 25, 'end': 40})
        self.assertEqual(rank_loops(clips, transcript, .1), [clips[0],expected[0]])
        for tail in (word(37.5, 38.5, 'pickup truck'), word(39, 40.2, 'pickup truck'),
                     word(39, 39.8, 'only pickup'), rows[-1] | {'probability': .4}):
            self.assertIs(rank_loops(clips, {'segments': [{'words': [rows[0], tail]}]}, .8), clips)
