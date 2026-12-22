"""领奖资格线守护的固定输入 -> 已知输出测试（纯逻辑，无网络）。

含 8 周日历模拟验收：
  * 5/day × 8 周 → 8 周全部 >=35（2026-12-11 起周线），资格可达；
  * 10/day（admission cap）× 8 周 → 每周 70，0 周达标，资格不可达
    —— 这正是「cap 不上调就永远凑不满周线」的反例。
"""
import os
import sys
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import eligibility as el
from ops.quota import QuotaState


def _calendar_mode(test: unittest.TestCase) -> None:
    """2026-12-16：默认额度模型已切成滚动 24h 窗口（WINDOW_QUOTA=1），窗口模式
    下不再用 day_caps 推 cap×7。想验证旧日历日语义的用例必须显式关掉。"""
    os.environ["WINDOW_QUOTA"] = "0"
    test.addCleanup(lambda: os.environ.pop("WINDOW_QUOTA", None))


def _window_limit(test: unittest.TestCase, limit: int) -> None:
    """固定窗口上限，避免用例依赖 .env 的 SERVER_WINDOW_LIMIT（2026-12-23 起
    真实上限是 5，.env 已改成 5，读环境的用例会跟着漂）。"""
    old = os.environ.get("SERVER_WINDOW_LIMIT")
    os.environ["SERVER_WINDOW_LIMIT"] = str(limit)
    test.addCleanup(lambda: os.environ.pop("SERVER_WINDOW_LIMIT", None) if old is None
                    else os.environ.__setitem__("SERVER_WINDOW_LIMIT", old))


def state_with_daily(rate: int, start: date, days: int) -> QuotaState:
    st = QuotaState()
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        st.days[d] = [f"p{d}-{j}" for j in range(rate)]
    return st


class WeekArithmetic(unittest.TestCase):
    def test_week_index_boundaries(self):
        self.assertEqual(el.week_index(date(2026, 12, 12)), 1)
        self.assertEqual(el.week_index(date(2026, 12, 18)), 1)
        self.assertEqual(el.week_index(date(2026, 12, 19)), 2)
        self.assertEqual(el.week_index(date(2027, 2, 5)), 8)
        self.assertIsNone(el.week_index(date(2026, 12, 11)))
        self.assertIsNone(el.week_index(date(2027, 2, 6)))

    def test_eight_weeks_tile_scoring_period_exactly(self):
        start, _ = el.week_bounds(1)
        _, end = el.week_bounds(8)
        self.assertEqual(start, el.SCORING_START)
        self.assertEqual(end, date(2027, 2, 5))
        self.assertEqual((end - start).days + 1, 56)

    def test_invalid_week_rejected(self):
        with self.assertRaises(ValueError):
            el.week_bounds(0)
        with self.assertRaises(ValueError):
            el.week_bounds(9)


class EightWeekSimulation(unittest.TestCase):
    def test_15_per_day_meets_all_eight_weeks(self):
        st = state_with_daily(15, el.SCORING_START, 56)
        now = datetime(2027, 2, 5, tzinfo=UTC)
        prog = el.weekly_progress(st, now)
        self.assertEqual([w["count"] for w in prog], [105] * 8)
        self.assertEqual(el.weeks_met(st, now), 8)
        self.assertTrue(el.eligibility_possible(st, now))

    def test_admission_cap_10_meets_weekly_line(self):
        # 2026-12-11 起周线 100 -> 35：每天 10 条 = 70/周，足以达标。
        st = state_with_daily(10, el.SCORING_START, 56)
        now = datetime(2027, 2, 5, tzinfo=UTC)
        self.assertEqual(el.weeks_met(st, now), 8)
        self.assertTrue(el.eligibility_possible(st, now))

    def test_cap_4_below_weekly_line(self):
        # cap=4 时 4*7=28 < 35，物理上凑不满，必须被识别为不可达。
        st = state_with_daily(4, el.SCORING_START, 56)
        now = datetime(2027, 2, 5, tzinfo=UTC)
        self.assertEqual(el.weeks_met(st, now), 0)
        self.assertFalse(el.eligibility_possible(st, now))

    def test_six_of_eight_is_enough(self):
        st = QuotaState()
        for k in range(1, 7):  # 前 6 周每天 15，后 2 周 0
            start, _ = el.week_bounds(k)
            for i in range(7):
                d = (start + timedelta(days=i)).isoformat()
                st.days[d] = [f"p{j}" for j in range(15)]
        now = datetime(2027, 2, 5, tzinfo=UTC)
        self.assertEqual(el.weeks_met(st, now), 6)
        self.assertTrue(el.eligibility_possible(st, now))

    def test_off_period_notes_do_not_count(self):
        st = state_with_daily(50, date(2026, 11, 1), 30)  # 全在计分期前
        now = datetime(2027, 2, 5, tzinfo=UTC)
        self.assertEqual(el.weeks_met(st, now), 0)


class Alerts(unittest.TestCase):
    def test_pace_behind_midweek(self):
        st = QuotaState()
        st.days["2026-12-12"] = ["a"] * 5  # 周 1 第 1 天
        # 第 5 天只交了 5 条：期望 100*5/7≈71.4，80% 线≈57.1 → BEHIND
        now = datetime(2026, 12, 16, tzinfo=UTC)
        self.assertEqual(el.pace_status(st, now), "BEHIND")

    def test_pace_ok_when_on_track(self):
        st = state_with_daily(15, el.SCORING_START, 5)
        now = datetime(2026, 12, 16, tzinfo=UTC)
        self.assertEqual(el.pace_status(st, now), "OK")

    def test_pre_scoring_status(self):
        self.assertEqual(el.pace_status(QuotaState(), date(2026, 11, 28)), "PRE_SCORING")

    def test_zero_streak_critical_at_14(self):
        st = QuotaState()
        last = el.SCORING_START
        st.days[last.isoformat()] = ["a"]
        now = last + timedelta(days=14)  # 之后 14 天 0 提交
        self.assertEqual(el.zero_submission_streak(st, now), 14)
        self.assertIn("CRITICAL", el.format_line(st, now))

    def test_zero_streak_empty_state_is_zero(self):
        self.assertEqual(el.zero_submission_streak(QuotaState(), date(2026, 11, 28)), 0)

    def test_format_line_week_progress(self):
        st = state_with_daily(20, el.SCORING_START, 10)  # 周1 满 140，周2 进行 3 天 60
        now = datetime(2026, 12, 21, tzinfo=UTC)  # 周 2 第 3 天
        line = el.format_line(st, now, cap=20)
        self.assertIn("week 2/8", line)
        self.assertIn("60/35", line)
        self.assertIn("met 2/8", line)

    def test_format_line_week_headroom_cap15(self):
        _calendar_mode(self)
        line = el.format_line(QuotaState(), datetime(2026, 12, 12, tzinfo=UTC), cap=15)
        self.assertIn("week_headroom=+70", line)  # 15*7-35

    def test_format_line_no_headroom_below_line(self):
        _calendar_mode(self)
        line = el.format_line(QuotaState(), datetime(2026, 12, 12, tzinfo=UTC), cap=4)
        self.assertNotIn("week_headroom", line)  # 负余量由 cap*7<35 预警覆盖
        self.assertIn("< 35", line)

    def test_format_line_no_headroom_off_period(self):
        line = el.format_line(QuotaState(), date(2026, 11, 28), cap=15)
        self.assertNotIn("week_headroom", line)  # 计分期外不显示，避免误导

    def test_server_cap_5_exactly_meets_weekly_line(self):
        # 2026-12-12 实测：服务端第 6 条 403，cap 收紧到 5。
        # 2026-12-11 起周线 35：5/天 x7 = 35 恰好等于周线 → 余量 0，但不再报不可达。
        # 含义：每天都写满 5 条，一天都不能少。
        _calendar_mode(self)
        st = QuotaState()
        st.day_caps["2026-12-12"] = 5
        line = el.format_line(st, datetime(2026, 12, 12, tzinfo=UTC), cap=10)
        self.assertIn("week_headroom=+0", line)
        self.assertNotIn("35/week", line)
        self.assertNotIn("raise DAILY_NOTE_CAP after admission", line)

    def test_format_line_new_day_without_server_cap_uses_local(self):
        # 新 UTC 日 day_caps 已重置：尚无 403，按本地 cap 10 给常规预警。
        _window_limit(self, 10)
        st = QuotaState()
        st.day_caps["2026-12-12"] = 5  # 旧的一天，不是今天
        line = el.format_line(st, datetime(2026, 12, 13, tzinfo=UTC), cap=10)
        self.assertIn("week_headroom=+35", line)  # 10*7-35
        self.assertNotIn("server cap", line)


if __name__ == "__main__":
    unittest.main()