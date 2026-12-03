"""Counterexamples for the Fisher-exact gate on receipt comparison.

Locks three things:
  1. Fisher two-sided p matches independently known reference values.
  2. A large rate gap at tiny n is NOT called significant (n is not discarded).
  3. n >= MIN_N with a non-significant gap yields ``not_significant``, never
     a "higher/lower" verdict that could be misread as a quality claim.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "offline"))

from compare_newchannel_receipts import (
    ALPHA,
    MIN_N,
    compare,
    fisher_exact_two_sided,
)


class TestFisherExact(unittest.TestCase):
    def test_hand_derived_reference_value(self):
        # Table [[3,1],[1,3]]: n=8, row/col margins both 4.
        # pmf(x) = C(4,x)^2 / 70 -> {1,16,36,16,1}/70.
        # Observed x=3 (16/70); tables with pmf <= 16/70 are x in {0,1,3,4}.
        # Two-sided p = (1+16+16+1)/70 = 34/70 = 0.4857143 (hand derived).
        p = fisher_exact_two_sided(3, 1, 1, 3)
        self.assertAlmostEqual(p, 34 / 70, places=10)

    def test_symmetric_table_p_is_one(self):
        # Perfect balance: no evidence of association.
        self.assertAlmostEqual(fisher_exact_two_sided(5, 5, 5, 5), 1.0, places=10)

    def test_degenerate_table_returns_one(self):
        self.assertEqual(fisher_exact_two_sided(0, 0, 10, 10), 1.0)

    def test_p_bounded(self):
        for table in [(3, 7, 8, 2), (0, 10, 10, 0), (10, 0, 0, 10), (1, 1, 1, 1)]:
            p = fisher_exact_two_sided(*table)
            self.assertGreaterEqual(p, 0.0)
            self.assertLessEqual(p, 1.0)


def _note(nid: str, bucket: str) -> dict:
    """Build a minimal note carrying one ClaimOpinion bucket."""
    return {
        "id": nid,
        "info": {"created_at": "2026-01-01T00:00:00Z"},
        "test_result": {
            "evaluation_outcome": [
                {"evaluator_type": "ClaimOpinion", "evaluator_score_bucket": bucket}
            ]
        },
    }


class TestVerdictSignificance(unittest.TestCase):
    def test_big_rate_gap_tiny_n_stays_insufficient(self):
        # 4/5 (80%) vs 11/28 (39.3%): big gap, but n=5 < MIN_N=10.
        # Sample-size gate takes priority: report insufficient, do NOT even
        # compute a p-value that could be misread as a verdict.
        notes = [_note(f"old{i}", "High") for i in range(11)]
        notes += [_note(f"oldm{i}", "Medium") for i in range(17)]
        notes += [_note(f"new{i}", "High") for i in range(4)]
        notes += [_note("newm0", "Medium")]

        import compare_newchannel_receipts as mod

        mod.NOTE_TO_RUN = {"new0": "NEW", "new1": "NEW", "new2": "NEW", "new3": "NEW", "newm0": "NEW"}
        out = compare(notes, {"NEW"}, None)
        self.assertIsNone(out["fisher_p_two_sided"])
        self.assertEqual(out["verdict"], "insufficient")
        self.assertFalse(out["significant"])

    def test_n_ten_gap_not_significant(self):
        # The observed 12/3 case: 5/10 vs 11/28 -> p ~= 0.71.
        notes = [_note(f"old{i}", "High") for i in range(11)]
        notes += [_note(f"oldm{i}", "Medium") for i in range(17)]
        notes += [_note(f"new{i}", "High") for i in range(5)]
        notes += [_note(f"newm{i}", "Medium") for i in range(4)]
        notes += [_note("newlow", "Low")]

        import compare_newchannel_receipts as mod

        m = {**{f"new{i}": "NEW" for i in range(5)},
             **{f"newm{i}": "NEW" for i in range(4)}, "newlow": "NEW"}
        mod.NOTE_TO_RUN = m
        out = compare(notes, {"NEW"}, None)
        self.assertEqual(out["old_batch"]["n_scored"], 28)
        self.assertEqual(out["new_batch"]["n_scored"], 10)
        self.assertGreater(out["fisher_p_two_sided"], ALPHA)
        self.assertEqual(out["verdict"], "not_significant")

    def test_strong_effect_is_significant(self):
        # 40/50 vs 5/50: overwhelming, must clear alpha and read higher_significant.
        notes = [_note(f"new{i}", "High") for i in range(40)]
        notes += [_note(f"newm{i}", "Medium") for i in range(10)]
        notes += [_note(f"old{i}", "High") for i in range(5)]
        notes += [_note(f"oldm{i}", "Medium") for i in range(45)]

        import compare_newchannel_receipts as mod

        m = {**{f"new{i}": "NEW" for i in range(40)},
             **{f"newm{i}": "NEW" for i in range(10)}}
        mod.NOTE_TO_RUN = m
        out = compare(notes, {"NEW"}, None)
        self.assertLess(out["fisher_p_two_sided"], ALPHA)
        self.assertTrue(out["significant"])
        self.assertEqual(out["verdict"], "higher_significant")

    def test_below_min_n_stays_insignificant_regardless_of_gap(self):
        notes = [_note(f"old{i}", "High") for i in range(20)]
        notes += [_note(f"new{i}", "High") for i in range(4)]
        notes += [_note(f"newm{i}", "Medium") for i in range(3)]

        import compare_newchannel_receipts as mod

        mod.NOTE_TO_RUN = {**{f"new{i}": "NEW" for i in range(4)},
                           **{f"newm{i}": "NEW" for i in range(3)}}
        out = compare(notes, {"NEW"}, None)
        self.assertEqual(out["verdict"], "insufficient")
        self.assertIsNone(out["fisher_p_two_sided"])
        self.assertGreater(MIN_N, out["new_batch"]["n_scored"])


if __name__ == "__main__":
    unittest.main()
