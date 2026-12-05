"""2026-12-05 score-driven ranking refinements.

Evidence (real 75 scored notes, _analysis_official_notes.json):
  * base correction_signal recognised 14/28 High notes; a broad explicit
    negation signal recognises 25/28 while still penalising vague negation.
  * >=2 independent external URLs: High 10/37, Medium 3/38.
  * Within the 10 same-claim-band High/Medium pairs, the original key ranked
    High first 4/10; adding broad correction + multi-source as secondary
    tie-breaks gives 7/10 with zero reversals of existing wins.

All changes are best-of-N tie-breaks only: no gate, quota, claim score or
coverage behaviour is altered.
"""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("PYTHONPATH", "src")

import main
from note_writer import text_features as tf


class RankSignalRefinementTests(unittest.TestCase):
    def test_broad_signal_recovers_real_high_pattern(self):
        # Verbatim shape from a real High note that base EXPLICIT_RE missed.
        text = (
            "According to Raw Story, Lutnick's post referred to his upcoming "
            "testimony to Congress, not a public hearing. "
            "https://www.rawstory.com/howard-lutnick-2678600795/"
        )
        self.assertEqual(tf.correction_signal(text), 0)
        self.assertEqual(tf.broad_correction_signal(text), 1)
        self.assertTrue(tf.correction_features(text)["broad_explicit_correction"])

    def test_broad_signal_covers_fabrication_and_contractions(self):
        self.assertEqual(tf.broad_correction_signal("The alleged call is fabricated."), 1)
        self.assertEqual(tf.broad_correction_signal("The video is fake."), 1)
        self.assertEqual(tf.broad_correction_signal("Morgan Freeman is not dead."), 1)
        self.assertEqual(tf.broad_correction_signal("The clip didn't show that."), 1)

    def test_vague_negation_stays_penalised(self):
        text = "The claim is not supported by the available evidence."
        self.assertEqual(tf.correction_signal(text), -1)
        self.assertEqual(tf.broad_correction_signal(text), -1)

    def test_paired_parenthesis_url_is_not_truncated(self):
        url = "https://ballotpedia.org/California_Proposition_50_(2026)"
        note = f"According to Ballotpedia, the measure is on the ballot. {url}"
        context = f"Source links suggested by note requesters:\n- {url}"
        self.assertEqual(tf._URL_TOKEN_RE.findall(note), [url])
        self.assertEqual(tf.hallucinated_urls(note, context), [])
        self.assertEqual(tf.external_source_count(note), 1)
        self.assertFalse(tf.only_internal_sources(note))

    def test_unmatched_trailing_paren_still_normalised(self):
        url = "https://www.example.com/article"
        self.assertEqual(tf._norm_url(url + ")"), url)
        self.assertEqual(tf._norm_url(url + "."), url)

    def test_external_count_ignores_x_posts(self):
        note = (
            "According to the account, the clip is from the game. "
            "https://x.com/ironmangame/status/1 "
            "https://en.wikipedia.org/wiki/Iron_Man_(game)"
        )
        self.assertEqual(tf.external_source_count(note), 1)
        self.assertFalse(tf.only_internal_sources(note))

    def test_broad_correction_breaks_only_base_ties(self):
        common = {"score": -0.5, "target": 0.0, "band": 0.1, "authority": 0,
                  "domain_prior": 0.08, "domain_penalty": 0.0}
        broad = main.candidate_rank_key(**common, corr=0, broad_corr=1)
        neutral = main.candidate_rank_key(**common, corr=0, broad_corr=0)
        self.assertGreater(broad, neutral)
        # Original base signal remains primary: never let a broad hit overrule it.
        base_hit = main.candidate_rank_key(**common, corr=1, broad_corr=0)
        broad_only = main.candidate_rank_key(**common, corr=0, broad_corr=1)
        self.assertGreater(base_hit, broad_only)

    def test_multi_external_breaks_next_tie(self):
        common = {"score": -0.5, "target": 0.0, "band": 0.1, "corr": 1, "broad_corr": 1,
                  "authority": 0, "domain_prior": 0.08, "domain_penalty": 0.0}
        multi = main.candidate_rank_key(**common, multi_external=1)
        single = main.candidate_rank_key(**common, multi_external=0)
        self.assertGreater(multi, single)

    def test_new_signals_never_override_claim_score(self):
        high = main.candidate_rank_key(
            score=1.0, target=0.0, band=0.1, corr=0, authority=0,
            domain_prior=0.08, domain_penalty=0.0, internal_only_penalty=1.0,
            broad_corr=0, multi_external=0,
        )
        low = main.candidate_rank_key(
            score=-1.0, target=0.0, band=0.1, corr=1, authority=9,
            domain_prior=0.9, domain_penalty=0.0, internal_only_penalty=0.0,
            broad_corr=1, multi_external=1,
        )
        self.assertGreater(high, low)

    def test_legacy_six_argument_call_still_works(self):
        key = main.candidate_rank_key(-0.5, 0.0, 0.1, 1, 0, 0.08, 0.0)
        self.assertIsInstance(key, tuple)

    def test_best_gated_candidate_emits_new_fields_and_ranks_by_them(self):
        broad_note = (
            "According to Raw Story, Lutnick's post referred to his upcoming "
            "testimony to Congress, not a public hearing. "
            "https://www.rawstory.com/howard-lutnick-2678600795/"
        )
        multi_note = (
            "According to Ballotpedia, the measure is on the ballot. "
            "https://ballotpedia.org/California_Proposition_50_(2026) "
            "https://www.example.com/measure"
        )
        candidates = [
            SimpleNamespace(note_text=multi_note, source_authority=0, weak_sources_only=False),
            SimpleNamespace(note_text=broad_note, source_authority=0, weak_sources_only=False),
        ]
        logs = []
        domain = SimpleNamespace(penalty=0.0, as_log=dict)
        gate_result = SimpleNamespace(
            passed=True, reason="passed", claim_opinion_score=-0.5,
            url_valid=True, url_detail=[], char_count=100, tone_ok=True,
            evaluation_available=True, grounding_ok=True, grounding_reason=None,
            below_target=False,
        )
        env = {
            "MIN_CLAIM_SCORE": "0.0", "INTERNAL_SOURCE_PENALTY": "0",
            "BROAD_CORRECTION_RANK": "true", "MULTI_SOURCE_RANK": "true",
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(main, "gate", return_value=gate_result), \
                mock.patch.object(main, "_note_domain_score", return_value=domain), \
                mock.patch.object(main, "_note_domain_prior", return_value=0.0), \
                mock.patch.object(main, "_log", side_effect=lambda ctx, stage, pid, **kw: logs.append(kw)):
            best, _ = main._best_gated_candidate(candidates, "123", {"url_gate_mode": "live"}, "ctx")
        self.assertIs(best, candidates[1])  # broad correction outranks multi-source
        gate_logs = [e for e in logs if "broad_correction_signal" in e]
        self.assertEqual(len(gate_logs), 2)
        self.assertEqual([e["broad_correction_signal"] for e in gate_logs], [0, 1])
        self.assertEqual([e["multi_external_sources"] for e in gate_logs], [1, 0])


if __name__ == "__main__":
    unittest.main()
