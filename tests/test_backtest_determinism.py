"""回测可复现性：同一输入两次运行必须逐位一致。

真实缺陷背景：samples 由 `set & set` 构造，迭代顺序受 PYTHONHASHSEED 影响；
Top-500 在大量并列分数（legacy 只有 0/1/2/3 四档）上按输入顺序取边界，
于是"同一命令两次运行给出不同 CI"（实测 0.936–1.388 vs 0.929–1.388）。
修复后并列按 feed 曝光时刻（与产品同分时的实际取法一致）+ tid 兜底。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from offline.backtest_selector import time_split_holdout, topk_lift


def make_samples():
    out = []
    for i in range(400):
        out.append({
            "tid": f"t{i:04d}",
            "y": 1 if i % 7 == 0 else 0,
            "n_sugg": i % 3,              # 大量并列
            "earliest": 1000 + (i % 5),   # 同毫秒曝光
        })
    return out


class Determinism(unittest.TestCase):
    def test_topk_lift_twice_identical(self):
        s = make_samples()
        a = topk_lift(s, "n_sugg", 50, n_boot=100)
        b = topk_lift(s, "n_sugg", 50, n_boot=100)
        self.assertEqual(a, b)

    def test_time_split_stable_on_ties(self):
        s = make_samples()
        self.assertEqual(time_split_holdout(s, 0.3), time_split_holdout(s, 0.3))

    def test_topk_ignores_input_order_for_point_estimate(self):
        s = make_samples()
        shuffled = list(reversed(s))
        self.assertAlmostEqual(topk_lift(s, "n_sugg", 50, n_boot=0)[0],
                               topk_lift(shuffled, "n_sugg", 50, n_boot=0)[0], places=12)


if __name__ == "__main__":
    unittest.main()
