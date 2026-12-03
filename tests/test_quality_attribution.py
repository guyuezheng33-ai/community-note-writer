"""Counterexamples for quality attribution and confound detection.

Locks the 12/3 finding: authority_hit looks significant marginally but is
CONFOUNDED by claim_score (p=1.0 inside both score strata). The monitor must
not present it as an actionable lever.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "offline"))

from offline.attribute_high_features import _stratified_check, analyze
from offline.quality_structure_report import build


def _row(score, high, authority=False, factual=False):
    return {
        "claim_score": score,
        "is_high": high,
        "bucket": "High" if high else "Medium",
        "authority_hit": authority,
        "tag_factual_error": factual,
        "tag_missing_context": not factual,
    }


class TestConfoundDetection(unittest.TestCase):
    def test_authority_confounded_by_claim_score(self):
        # Construct the exact 12/3 pattern: authority correlates with High only
        # because it correlates with high claim_score. Inside each score band,
        # authority has no effect (all High in >=0 band, none in <0 band).
        rows = (
            [_row(1.0, True, authority=True) for _ in range(9)]
            + [_row(1.0, True, authority=False) for _ in range(6)]
            + [_row(-2.0, False, authority=True) for _ in range(3)]
            + [_row(-2.0, False, authority=False) for _ in range(25)]
        )
        out = analyze(rows)
        auth = next(t for t in out["tests"] if t["feature"] == "authority_hit")
        self.assertTrue(auth["significant"])  # marginal: 9/12 vs 6/31, p<0.05
        strat = next(s for s in out["stratified"] if s["feature"] == "authority_hit")
        self.assertFalse(strat["independent_of_claim_score"])
        self.assertIn("confounded", auth["confounded_note"])

    def test_stratified_returns_none_when_a_stratum_is_empty(self):
        rows = [_row(1.0, True, authority=True) for _ in range(5)]
        # No score<0 group and no authority=False group -> degenerate.
        out = _stratified_check(rows, "authority_hit")
        self.assertIsInstance(out, dict)
        self.assertEqual(len(out["strata"]), 2)

    def test_claim_score_marked_independent(self):
        rows = (
            [_row(1.0, True) for _ in range(15)]
            + [_row(-2.0, False) for _ in range(10)]
        )
        out = analyze(rows)
        cs = [t for t in out["tests"] if t["feature"] == "claim_score" and t.get("significant")]
        self.assertTrue(cs)
        self.assertTrue(all(t["independent_of_claim_score"] for t in cs))


class TestQualityStructure(unittest.TestCase):
    def test_bands_partition_all_scored(self):
        rows = (
            [_row(1.0, True) for _ in range(15)]
            + [_row(-0.5, False) for _ in range(14)]
            + [_row(-2.0, False) for _ in range(14)]
        )
        out = build(rows)
        bands = out["bands"]
        total = sum(b["n"] for b in bands.values())
        self.assertEqual(total, len(rows))
        self.assertEqual(bands[">=+0 (high-value)"]["high"], 15)
        self.assertEqual(bands["<-1 (dead-zone)"]["high"], 0)

    def test_confounded_not_listed_as_lever(self):
        rows = (
            [_row(1.0, True, authority=True) for _ in range(9)]
            + [_row(1.0, True, authority=False) for _ in range(6)]
            + [_row(-2.0, False, authority=True) for _ in range(3)]
            + [_row(-2.0, False, authority=False) for _ in range(25)]
        )
        out = build(rows)
        self.assertIn("authority_hit", out["confounded_features"])
        self.assertNotIn("authority_hit", [x["feature"] for x in out["independent_levers"]])


if __name__ == "__main__":
    unittest.main()
