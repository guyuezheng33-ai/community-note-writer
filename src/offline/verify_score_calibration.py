"""evaluate_note 阈值校准验收（2026-11-25 本轮真实 API 数据固化）。

来源：POST /2/notes/evaluate 对人工构造的好/坏 note 的真实返回，
证据见 _design/evidence/score_calibration.txt。这些不是编造的占位值。

判据（可被程序拒绝）：
- 阈值必须严格高于全部实测差 note 的最高分（-3.07）
- 阈值必须严格低于全部实测好 note 的最低分（-0.89）
- gate 在实测好分数上必须放行，在实测差分数上必须拒绝
- 2026-11-28 coverage-first 契约：MIN_CLAIM_SCORE 为软目标（排序项），
  CLAIM_HARD_FLOOR 为硬底线；硬底线同样必须落在差/好分数区间之间
- 官方 API 文档未给阈值/范围，任何"官方值"断言都是无依据的，不写入
"""
import os
import sys
from unittest import mock

# 本文件位于 <root>/src/offline/，所以 src 与 .env 都在 parents[1] / parents[2]。
SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC_DIR)

import dotenv

dotenv.load_dotenv(os.path.join(os.path.dirname(SRC_DIR), ".env"))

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

# gate 行为：用真实分数替换 evaluate_claim_opinion，URL 用 mock 保证通过。
# 2026-11-28 coverage-first 契约：MIN_CLAIM_SCORE 是软目标（排序项），
# 硬底线 CLAIM_HARD_FLOOR 负责拒差；好/差判别力要求不变。
# grounding fail-closed：gate 调用必须带 context_text。
import note_writer.gate as gate_mod

CTX = "A factual correction with source."
floor = gate_mod.claim_hard_floor()
check("硬底线高于全部实测差 note", floor > best_bad, f"floor={floor} > {best_bad:.3f}")
check("硬底线低于全部实测好 note", floor < worst_good, f"floor={floor} < {worst_good:.3f}")

for s in GOOD_SCORES:
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=s):
        g = gate_mod.gate("A factual correction with source. https://example.com/x", "123",
                          context_text=CTX)
    check(f"gate 放行实测好 note 分数 {s:.3f}", g.passed, g.reason)

for s in BAD_SCORES:
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=s):
        g = gate_mod.gate("A factual correction with source. https://example.com/x", "123",
                          context_text=CTX)
    check(f"gate 拒绝实测差 note 分数 {s:.3f}", not g.passed, g.reason)

# 边界（新契约）：软目标处等于/略低都放行（略低标记 below_target）；
# 硬底线处等于放行、略低必须拒绝（score < floor 语义）。
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=threshold):
    g_eq = gate_mod.gate("A factual correction. https://example.com/x", "123", context_text=CTX)
check("边界：分数恰好等于软目标放行", g_eq.passed, g_eq.reason)
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=threshold - 0.001):
    g_below = gate_mod.gate("A factual correction. https://example.com/x", "123", context_text=CTX)
check("软目标略低不再跳过，标记 below_target（coverage-first）",
      g_below.passed and g_below.below_target is True, g_below.reason)
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=floor):
    g_feq = gate_mod.gate("A factual correction. https://example.com/x", "123", context_text=CTX)
check("边界：分数恰好等于硬底线放行（score < floor 语义）", g_feq.passed, g_feq.reason)
with mock.patch.object(gate_mod, "_probe", return_value=200), \
     mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=floor - 0.001):
    g_fbelow = gate_mod.gate("A factual correction. https://example.com/x", "123", context_text=CTX)
check("反例：分数略低于硬底线必须拒绝", not g_fbelow.passed, g_fbelow.reason)

print(f"\nPASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("FAILED:", "; ".join(FAIL))
    sys.exit(1)
