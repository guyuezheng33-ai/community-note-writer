"""配额预测口径（hitrate.analyse）单测（2026-12-12）。

对应官方论文 arXiv 2609.40067 Appendix A 的分支：熔断 -> 新 writer -> ramp。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from offline.hitrate import analyse


def _note(status, i=1):
    return {"id": str(i), "status": status, "info": {"post_id": str(i)}}


class HitrateTest(unittest.TestCase):
    def test_new_writer_below_20_notes(self):
        notes = [_note("needs_more_ratings", i) for i in range(5)]
        res = analyse(notes)
        self.assertEqual(res["predicted_daily_limit"], 10)
        self.assertEqual(res["reason"], "new writer: T=5<20")

    def test_killswitch_last5_three_crnh(self):
        # 最新 5 条里有 3 条 CRNH：把 CRNH 放在 id 最大的三条上。
        notes = [_note("needs_more_ratings", i) for i in range(5)]
        notes += [_note("currently_rated_not_helpful", i) for i in range(5, 8)]
        res = analyse(notes)
        self.assertEqual(res["crnh_last5"], 3)
        self.assertEqual(res["predicted_daily_limit"], 5)

    def test_killswitch_last10_eight_crnh(self):
        notes = [_note("currently_rated_helpful", i) for i in range(4)]
        notes += [_note("currently_rated_not_helpful", i) for i in range(4, 12)]
        res = analyse(notes)
        self.assertEqual(res["predicted_daily_limit"], 2)
        self.assertTrue(res["reason"].startswith("killswitch"))

    def test_high_hit_rate_ramps_up(self):
        # 20 条里 4 CRH / 0 CRNH -> HR=0.20 -> WL=500（未受 5*DN 限制，本函数不建模 DN）
        notes = ([_note("currently_rated_helpful", i) for i in range(4)]
                 + [_note("needs_more_ratings", i) for i in range(4, 20)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate_all"], 0.2, places=4)
        self.assertEqual(res["predicted_daily_limit"], 500)

    def test_mid_hit_rate_between_10_and_15_percent(self):
        # 20 条里 2 CRH + 1 CRNH -> HR=0.05 -> WL=15
        notes = ([_note("currently_rated_helpful", 0), _note("currently_rated_helpful", 1)]
                 + [_note("currently_rated_not_helpful", 2)]
                 + [_note("needs_more_ratings", i) for i in range(3, 20)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate_all"], 0.05, places=4)
        self.assertEqual(res["predicted_daily_limit"], 15)

    def test_empty_input_is_safe(self):
        res = analyse([])
        self.assertEqual(res["total_live_notes"], 0)
        self.assertEqual(res["predicted_daily_limit"], 10)


if __name__ == "__main__":
    unittest.main()