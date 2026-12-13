"""配额预测口径（hitrate.analyse）单测（2026-12-12，2026-12-13 改官方口径）。

口径来源：官方 AI Note Writer API 文档原文
  * NH_5 / NH_10 = "Number of notes with CRNH status among last 5/10 notes
    **with a non-NMR status**" -> 只看已定状态的 note。
  * HR 只统计「≥10 评级」的 note -> 本地用「已定状态」做代理。

分支顺序：熔断（NH_10>=8 -> 2 / NH_5>=3 -> 5）-> 新 writer（T<20 -> 10）-> ramp。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from offline.hitrate import analyse

CRH = "currently_rated_helpful"
CRNH = "currently_rated_not_helpful"
NMR = "needs_more_ratings"


def _note(status, i=1):
    return {"id": str(i), "status": status, "info": {"post_id": str(i)}}


class HitrateTest(unittest.TestCase):
    def test_new_writer_below_20_notes(self):
        notes = [_note(NMR, i) for i in range(5)]
        res = analyse(notes)
        self.assertEqual(res["predicted_daily_limit"], 10)
        self.assertEqual(res["reason"], "new writer: T=5<20")
        # 全是 NMR：没有已定状态的 note，HR 退化为 0，且窗口里没 CRNH
        self.assertEqual(res["resolved_notes"], 0)
        self.assertEqual(res["crnh_last5"], 0)

    def test_pending_notes_do_not_crowd_out_crnh_in_window(self):
        """核心回归：最新 5 条全是 pending 时，窗口必须回退到 5 条已定状态的 note。"""
        notes = [_note(NMR, i) for i in range(20, 25)]          # 最新 5 条 pending
        notes += [_note(CRNH, i) for i in range(17, 20)]        # 次新 3 条 CRNH
        res = analyse(notes)
        self.assertEqual(res["crnh_last5"], 3)
        self.assertEqual(res["crnh_last10"], 3)
        self.assertEqual(res["predicted_daily_limit"], 5)

    def test_killswitch_last5_three_crnh(self):
        notes = [_note(NMR, i) for i in range(5)]
        notes += [_note(CRNH, i) for i in range(5, 8)]
        res = analyse(notes)
        self.assertEqual(res["crnh_last5"], 3)
        self.assertEqual(res["predicted_daily_limit"], 5)

    def test_killswitch_last10_eight_crnh(self):
        notes = [_note(CRH, i) for i in range(4)]
        notes += [_note(CRNH, i) for i in range(4, 12)]
        res = analyse(notes)
        self.assertEqual(res["crnh_last10"], 8)
        self.assertEqual(res["predicted_daily_limit"], 2)
        self.assertTrue(res["reason"].startswith("killswitch"))

    def test_high_hit_rate_ramps_up(self):
        # T=20（含 pending），已定状态 4 条全 CRH -> HR=1.0 -> 顶格 500
        notes = ([_note(CRH, i) for i in range(4)]
                 + [_note(NMR, i) for i in range(4, 20)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate"], 1.0, places=4)
        self.assertEqual(res["predicted_daily_limit"], 500)

    def test_five_percent_segment(self):
        # 已定状态 40 条、21 CRH / 19 CRNH -> HR=(21-19)/40=0.05 -> WL=15
        # CRNH 放旧 id，避免误触「近 10 条 CRNH>=8」熔断
        notes = ([_note(CRNH, i) for i in range(19)]
                 + [_note(CRH, 100 + i) for i in range(21)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate"], 0.05, places=4)
        self.assertEqual(res["predicted_daily_limit"], 15)

    def test_ten_percent_segment(self):
        # 已定状态 20 条、11 CRH / 9 CRNH -> HR=(11-9)/20=0.10 -> WL=50
        notes = ([_note(CRNH, i) for i in range(9)]
                 + [_note(CRH, 100 + i) for i in range(11)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate"], 0.10, places=4)
        self.assertEqual(res["predicted_daily_limit"], 50)

    def test_hit_rate_all_kept_for_continuity(self):
        # 全量口径仍输出（16 条里 4 CRH / 8 CRNH -> -0.25），仅作观测，不参与 WL
        notes = ([_note(CRH, i) for i in range(4)]
                 + [_note(CRNH, 4 + i) for i in range(8)]
                 + [_note(NMR, 12 + i) for i in range(4)])
        res = analyse(notes)
        self.assertAlmostEqual(res["hit_rate_all"], -0.25, places=4)

    def test_empty_input_is_safe(self):
        res = analyse([])
        self.assertEqual(res["total_live_notes"], 0)
        self.assertEqual(res["resolved_notes"], 0)
        self.assertEqual(res["predicted_daily_limit"], 10)


if __name__ == "__main__":
    unittest.main()