import unittest

from backend.editing.opening_rank import rank_openings


def word(start, end, text, probability=1):
    return dict(start=start, end=end, word=text, probability=probability)


class OpeningRankTests(unittest.TestCase):
    def test_zero_preserves_candidate_objects_and_order(self):
        clips = [{'start': 0, 'end': 20}, {'start': 25, 'end': 45}]
        self.assertIs(rank_openings(clips, {}, 50, 0), clips)
        self.assertNotIn('opening_strength', clips[0])

    def test_specific_question_beats_filler_and_snaps_out_of_word(self):
        weak = {'start': 0, 'end': 20}
        strong = {'start': 25.1, 'end': 45}
        transcript = {'segments': [{'words': [word(0, .2, 'Um,'), word(.3, .6, 'uh'),
            word(25, 25.25, 'Why'), word(25.3, 25.5, 'did'), word(25.5, 26, '3'),
            word(26, 26.4, 'engines'), word(26.5, 27, 'fail?')]}]}
        ranked = rank_openings([weak, strong], transcript, 50, 1)
        self.assertEqual(ranked[0]['start'], 25)
        self.assertGreater(ranked[0]['opening_strength'], ranked[1]['opening_strength'])
        self.assertEqual(strong['start'], 25.1)

    def test_unreliable_timestamps_do_not_move_a_boundary(self):
        clip = {'start': 2.1, 'end': 18}
        transcript = {'segments': [{'words': [word(2, 2.3, 'wait', .2)]}]}
        self.assertEqual(rank_openings([clip], transcript, 30, 1), [clip])

    def test_pause_snap_and_overlap_guards(self):
        clip = {'start': 2.2, 'end': 18}
        rows = [word(1.7, 2, 'last.'), word(2.55, 2.8, 'Why?')]
        transcript = {'segments': [{'words': rows}]}
        ranked = rank_openings([clip], transcript, 30, .6)
        self.assertAlmostEqual(ranked[0]['start'], 2.47)
        self.assertEqual(ranked[0]['end'], 18)
        self.assertEqual(rank_openings([clip | {'gameplay': True}], transcript, 30, .6)[0]['start'], 2.2)
        for words in (rows + [word(2.22, 2.31, 'maybe', .3)], [word(2.1, 2.4, 'one'), word(2.15, 2.35, 'two')]):
            self.assertEqual(rank_openings([clip], {'segments':[{'words':words}]}, 30, .6)[0]['start'], 2.2)
