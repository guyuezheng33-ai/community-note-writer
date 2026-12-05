"""Regression: a note citing ONLY an X/Twitter post must rank below an
equally-scored note that cites an external primary source.

Evidence (_analysis_official_notes.json, 75 scored notes, 2026-12-05):
  0/48 High notes cite x.com as sole URL; 4 Medium + 1 Low do.
  This is a best-of-N RANKING demotion only — never a gate rejection, never a
  change to claim_score / hard floor. With N=1 or a single passing candidate,
  the note is still selected (no coverage loss).
"""
import os
import unittest

os.environ.setdefault("PYTHONPATH", "src")

import main


class InternalSourceRankingTests(unittest.TestCase):
    def test_sole_internal_source_ranks_below_external(self):
        # identical claim score / corr / authority / domain prior; only the
        # internal-source penalty differs -> external wins.
        common = {"score": -0.5, "target": 0.0, "band": 0.1, "corr": 1,
                  "authority": 6, "domain_prior": 0.08, "domain_penalty": 0.0}
        ext = main.candidate_rank_key(**common, internal_only_penalty=0.0)
        internal = main.candidate_rank_key(**common, internal_only_penalty=1.0)
        self.assertGreater(ext, internal)

    def test_penalty_does_not_cross_claim_band(self):
        # A clearly better note must still win even if the competitor has no
        # internal-source penalty (we never let demotion override a higher score).
        hi = main.candidate_rank_key(score=2.0, target=0.0, band=0.1, corr=1,
                                     authority=0, domain_prior=0.08,
                                     domain_penalty=0.0, internal_only_penalty=1.0)
        lo = main.candidate_rank_key(score=-1.0, target=0.0, band=0.1, corr=1,
                                     authority=6, domain_prior=0.08,
                                     domain_penalty=0.0, internal_only_penalty=0.0)
        self.assertGreater(hi, lo)

    def test_backward_compatible_without_new_arg(self):
        # existing replay script calls with 6 positional args
        key = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 6, 0.08, 0.0)
        self.assertIsInstance(key, tuple)

    def test_zero_penalty_neutral(self):
        a = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 6, 0.08, 0.0, 0.0)
        b = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 6, 0.08, 0.0)
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
