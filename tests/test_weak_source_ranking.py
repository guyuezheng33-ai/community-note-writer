"""2026-12-07 score-driven weak-source tie-break.

Evidence: 89/103/104/109 real test-mode snapshots (see
``WEAK_SOURCE_RANK_DECISION_20261207.md``). Inserting ``-weak_source`` after the
claim-score band raises same-band High-first from 7->10 / 12->15 / 12->15 /
12->15 with zero reversals, and adds +3 wins with zero reversals on all
High/Medium pairs. Inserting it before the band causes 36+ cross-band reversals
and is explicitly rejected.

This is a best-of-N tie-break only: no gate, quota, claim_score or provider
behaviour is changed.
"""
import os
import unittest

os.environ.setdefault("PYTHONPATH", "src")

import main
from note_writer.text_features import weak_unindependent_sources


class WeakSourceRankingTests(unittest.TestCase):
    def test_detector_finds_social_and_dictionary_hosts(self):
        self.assertTrue(weak_unindependent_sources(
            "See https://www.instagram.com/p/DgdJ5WKj0xL/ for the clip."))
        self.assertTrue(weak_unindependent_sources(
            "Translation: https://translate.com/content/claim"))
        self.assertFalse(weak_unindependent_sources(
            "According to NBC Sports, https://www.nbcsports.com/fantasy/football/x"))

    def test_weak_source_loses_within_same_claim_band(self):
        common = {"score": -0.5, "target": 0.0, "band": 0.1, "corr": 1,
                  "authority": 0, "domain_prior": 0.08, "domain_penalty": 0.0}
        clean = main.candidate_rank_key(**common, weak_source=0)
        weak = main.candidate_rank_key(**common, weak_source=1)
        self.assertGreater(clean, weak)

    def test_weak_source_does_not_override_claim_band(self):
        # A higher-band candidate must win even when it cites a weak host.
        high = main.candidate_rank_key(score=0.5, target=0.0, band=0.1, corr=0,
                                       authority=0, domain_prior=0.08,
                                       domain_penalty=0.0, weak_source=1)
        low = main.candidate_rank_key(score=-1.5, target=0.0, band=0.1, corr=1,
                                      authority=5, domain_prior=0.5,
                                      domain_penalty=0.0, weak_source=0)
        self.assertGreater(high, low)

    def test_default_argument_keeps_legacy_calls_identical(self):
        a = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 6, 0.08, 0.0)
        b = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 6, 0.08, 0.0,
                                    weak_source=0)
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
