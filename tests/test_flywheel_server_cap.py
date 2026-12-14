"""飞轮必须尊重 X 服务端 403 收紧的日上限（2026-12-12 实测 server cap=5）。

背景：本地 .env DAILY_NOTE_CAP=10、论文预测新作者 10/day，但计分期首日第 6 条
被 X API 以 "daily limit for writing notes" 403 拒绝，state.day_caps 收紧到 5。
旧飞轮只看代理质量，仍输出 RAISE->15，是会误导人工上调 .env 的脚枪。
全部离线，不调 xurl。
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import flywheel
from ops.quota import QuotaState

HIGH_Q = 0.9
N_ENOUGH = 60


class TestServerCapOverride(unittest.TestCase):
    def test_high_quality_raise_blocked_by_tighter_server(self):
        a = flywheel.advise(HIGH_Q, N_ENOUGH, current_cap=10,
                           server_cap=5, server_cap_day="2026-12-12")
        self.assertEqual(a.action, "BLOCKED_BY_SERVER")
        self.assertEqual(a.suggested_cap, 5)
        self.assertEqual(a.server_cap, 5)
        self.assertEqual(a.server_cap_day, "2026-12-12")
        self.assertIn("403", a.basis)

    def test_blocked_when_server_cap_below_weekly_target(self):
        # 2026-12-11 周线 35 -> 需 5/day。服务端只给 3 时，周线物理上凑不满。
        a = flywheel.advise(HIGH_Q, N_ENOUGH, current_cap=5,
                           server_cap=3, server_cap_day="2026-12-12")
        self.assertEqual(a.action, "BLOCKED_BY_SERVER")
        self.assertEqual(a.suggested_cap, 3)

    def test_already_at_weekly_target_is_keep_not_blocked(self):
        # 周线 35 只要 5/day：cap 已是 5 且服务端也是 5 时，应当 KEEP 而不是报警。
        a = flywheel.advise(HIGH_Q, N_ENOUGH, current_cap=5,
                           server_cap=5, server_cap_day="2026-12-12")
        self.assertEqual(a.action, "KEEP")
        self.assertEqual(a.suggested_cap, 5)

    def test_server_cap_above_wanted_keeps_normal_raise(self):
        a = flywheel.advise(HIGH_Q, N_ENOUGH, current_cap=2,
                           server_cap=20, server_cap_day="2026-12-12")
        self.assertEqual(a.action, "RAISE")
        self.assertEqual(a.suggested_cap, 5)  # 周线 35/7=5，且 <= 服务端 20
        self.assertEqual(a.server_cap, 20)

    def test_no_server_cap_backward_compatible(self):
        a = flywheel.advise(HIGH_Q, N_ENOUGH, current_cap=2)
        self.assertEqual(a.action, "RAISE")
        self.assertEqual(a.suggested_cap, 5)
        self.assertIsNone(a.server_cap)
        self.assertIsNone(a.server_cap_day)

    def test_low_quality_lower_not_relabeled_blocked(self):
        # 低质量本来就建议降到 5，与服务端 5 一致：保留 LOWER，不伪装成 BLOCKED。
        a = flywheel.advise(0.2, N_ENOUGH, current_cap=10,
                           server_cap=5, server_cap_day="2026-12-12")
        self.assertEqual(a.action, "LOWER")
        self.assertEqual(a.suggested_cap, 5)

    def test_no_data_hold_unchanged_with_server_cap(self):
        a = flywheel.advise(None, 0, current_cap=10, server_cap=5)
        # 无回执时 base 是 HOLD(suggested None)，wanted 回退 current=10 > 5，
        # 仍应被服务端收敛为 BLOCKED，避免在服务端受限日给出任何上调暗示。
        self.assertEqual(a.action, "BLOCKED_BY_SERVER")
        self.assertEqual(a.suggested_cap, 5)


class TestLatestServerCap(unittest.TestCase):
    def test_picks_latest_utc_day(self):
        st = QuotaState(day_caps={"2026-12-11": 10, "2026-12-12": 5})
        cap, day = flywheel.latest_server_cap(st)
        self.assertEqual((cap, day), (5, "2026-12-12"))

    def test_empty_state(self):
        self.assertEqual(flywheel.latest_server_cap(QuotaState()), (None, None))

    def test_duck_typed_object(self):
        obj = SimpleNamespace(day_caps={"2026-12-12": 5})
        self.assertEqual(flywheel.latest_server_cap(obj), (5, "2026-12-12"))

    def test_missing_attr(self):
        self.assertEqual(flywheel.latest_server_cap(SimpleNamespace()), (None, None))


if __name__ == "__main__":
    unittest.main()
