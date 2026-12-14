"""admission quota 飞轮验收（本轮新证据）。

判据（全部可程序拒绝的反例）：
  1. 无真实回执 -> HOLD，不给 cap 建议（不凭空上调）；
  2. 低质量 -> LOWER，绝不上调（防 Not Helpful 掉配额）；
  3. 中等质量/样本不足 -> KEEP，不上调；
  4. 高质量+足够样本 -> RAISE 到 >=5/day（周线 35/7），且封顶 65；
  5. 代理标注 proxy=True，永不自动改 cap；
  6. 从真实结构是 evaluator 分桶聚合，未知桶不计入；
  7. 周线数学（12-11 起 35/周）：4/day=28<35，5/day=35>=35；5 恰好是 WI=0 的基础配额。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from ops.flywheel import (
    ADMISSION_CAP,
    HARD_CAP,
    HIGH_KEEP,
    HIGH_RAISE,
    MIN_CAP_FOR_WEEK,
    MIN_SAMPLES,
    advise,
    quality_from_notes,
    quality_from_outcomes,
)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def main() -> int:
    print("=== 1. 无真实回执不凭空上调 ===")
    a0 = advise(None, 0)
    check("无回执 HOLD", a0.action == "HOLD", a0.action)
    check("无回执不给 cap", a0.suggested_cap is None)
    a_empty = advise(0.9, 0)
    check("n=0 即使高率也 HOLD", a_empty.action == "HOLD")

    print("\n=== 2. 低质量绝不上调 ===")
    a_low = advise(0.2, 50)
    check("低质量 LOWER", a_low.action == "LOWER", a_low.action)
    check("低质量 cap 不升", (a_low.suggested_cap or 99) < ADMISSION_CAP,
          f"suggested={a_low.suggested_cap}")

    print("\n=== 3. 中等/样本不足不上调 ===")
    a_mid = advise(HIGH_KEEP + 0.01, 50)
    check("中等质量 KEEP", a_mid.action == "KEEP", a_mid.action)
    check("中等质量 cap 不变", a_mid.suggested_cap == ADMISSION_CAP)
    a_few = advise(0.95, MIN_SAMPLES - 1)
    check("样本不足不上调", a_few.action == "KEEP" and a_few.suggested_cap == ADMISSION_CAP)

    print("\n=== 4. 高质量+足够样本 -> 上调到周线 ===")
    # 周线 35 只需 5/day，所以必须从不达标的 cap 起测（默认 ADMISSION_CAP=10 已达标）
    a_raise = advise(0.8, 40, current_cap=4)
    check("高质量 RAISE", a_raise.action == "RAISE", a_raise.action)
    check("建议 cap>=5 (35/week)", (a_raise.suggested_cap or 0) >= 5,
          f"cap={a_raise.suggested_cap}")
    check("封顶 65/day", a_raise.suggested_cap <= HARD_CAP)
    a_max = advise(1.0, 1000, current_cap=999)
    check("current 超硬顶被夹到 65", a_max.suggested_cap == HARD_CAP)

    # 2026-11-30 口径 bug：cap 已达标仍打 RAISE，被误读成"还在升配额"。
    a_ok = advise(0.8, 40, current_cap=MIN_CAP_FOR_WEEK)
    check("cap 已达标收敛为 KEEP", a_ok.action == "KEEP", a_ok.action)
    check("cap 已达标不被下调", a_ok.suggested_cap == MIN_CAP_FOR_WEEK)
    a_higher = advise(0.8, 40, current_cap=20)
    check("cap 高于周线不回退",
          a_higher.action == "KEEP" and a_higher.suggested_cap == 20,
          f"{a_higher.action}/{a_higher.suggested_cap}")
    a_bad_high_cap = advise(0.2, 50, current_cap=20)
    check("低质量即使 cap 已达标仍 LOWER",
          a_bad_high_cap.action == "LOWER" and a_bad_high_cap.suggested_cap < 20)

    print("\n=== 5. 代理标注 / 人工确认 ===")
    check("飞轮是代理不是实测 CRH", a_raise.proxy is True)
    check("永不自动应用", a_raise.can_apply_automatically is False)
    d = a_raise.to_dict()
    check("输出标注需人工确认", d["requires_human_confirmation"] is True)
    check("输出不伪造 current_cap", d["current_cap"] is None)

    print("\n=== 6. evaluator 分桶聚合（真实结构）===")
    outs = [
        {"evaluator_score_bucket": "HIGH"},
        {"evaluator_score_bucket": "HIGH"},
        {"evaluator_score_bucket": "LOW"},
        {"evaluator_score_bucket": "UNKNOWN_SENTINEL"},
    ]
    q, n = quality_from_outcomes(outs)
    check("未知桶不计入", n == 3, f"n={n}")
    check("质量率=(1+1+0)/3", abs(q - 2 / 3) < 1e-9, f"q={q}")
    notes = [{"test_result": {"evaluation_outcome": outs[:2]}}, {"test_result": {}}]
    q2, n2 = quality_from_notes(notes)
    check("从 notes 结构聚合", n2 == 2 and abs(q2 - 1.0) < 1e-9, f"q={q2} n={n2}")

    print("\n=== 7. 周线数学反例 ===")
    check("4/day=28<35", 4 * 7 < 35)
    check("5/day=35>=35", MIN_CAP_FOR_WEEK * 7 >= 35)
    check("10/day 容错充足", ADMISSION_CAP * 7 >= 35)
    check("阈值声明一致", HIGH_KEEP < HIGH_RAISE and MIN_SAMPLES > 0)

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
