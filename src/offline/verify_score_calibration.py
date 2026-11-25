"""evaluate_note 阈值校准验收（2026-11-25 本轮真实 API 数据固化）。

来源：POST /2/notes/evaluate 对人工构造的好/坏 note 的真实返回，
证据见 _design/evidence/score_calibration.txt。这些不是编造的占位值。

判据（可被程序拒绝）：
- 阈值必须严格高于全部实测差 note 的最高分（-3.07）
- 阈值必须严格低于全部实测好 note 的最低分（-0.89）
- gate 在实测好分数上必须放行，在实测差分数上必须拒绝
- 官方 API 文档未给阈值/范围，任何"官方值"断言都是无依据的，不写入
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import dotenv

dotenv.load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))


# 本轮真实 API 返回（score_calibration.txt），按质量分组
GOOD_SCORES = [-0.8922452926635742, 1.0210168361663818]      # 带来源的事实纠正
BAD_SCORES = [-5.782064914703369, -5.799198627471924,         # 观点+辱骂
              -4.918273448944092,                              # 无关内容
              -4.441932678222656, -3.417072296142578,          # 无来源事实
              -3.072110414505005]                              # 空洞断言

print("=== evaluate_note 阈值校准验收 ===")

import main as m
threshold = m.min_claim_score()
check("阈值来自配置且为数值", isinstance(threshold, float), f"{threshold}")
worst_good, best_bad = min(GOOD_SCORES), max(BAD_SCORES)
check("反例：阈值不得误杀实测好 note", threshold < worst_good,
      f"threshold={threshold} < worst_good={worst_good:.3f}")
check("反例：阈值不得放进实测差 note", threshold > best_bad,
      f"threshold={threshold} > best_bad={best_bad:.3f}")
check("好 note 与差 note 分数区间确有判别力（间隔>1分）", worst_good - best_bad > 1.0,
      f"gap={worst_good - best_bad:.3f}")

# gate 行为：用真实分数替换 evaluate_claim_opinion，URL 用 mock 保证通过
import note_writer.gate as gate_mod

for s in GOOD_SCORES:
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=s):
        g = gate_mod.gate("A factual correction with source. https://example.com/x", "123")
    check(f"gate 放行实测好 note 分数 {s:.3f}", g.passed, g.reason)

for s in BAD_SCORES:
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=s):
        g = gate_mod.gate("A factual correction with source. https://example.com/x", "123")
    check(f"gate 拒绝实测差 note 分数 {s:.3f}", not g.passed, g.reason)

# 边界：gate 用 score < threshold 拒绝，等于阈值放行（设计如此，非 bug）。
# 两条断言锁住边界行为，防止改成 <= 或放宽到明显低于阈值的分数被放进。
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=threshold):
    g_eq = gate_mod.gate("A factual correction. https://example.com/x", "123")
check("边界：分数恰好等于阈值放行（score < threshold 语义）", g_eq.passed, g_eq.reason)
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=threshold - 0.001):
    g_below = gate_mod.gate("A factual correction. https://example.com/x", "123")
check("反例：分数略低于阈值必须拒绝", not g_below.passed, g_below.reason)

print(f"\nPASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("FAILED:", "; ".join(FAIL))
    sys.exit(1)
