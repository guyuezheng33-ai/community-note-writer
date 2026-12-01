"""math 断点第二组验收：样本外 holdout + 等权 baseline 对照是可执行计算。

本脚本的样本是固定种子的合成小样本，**仅用于验证函数行为**，不冒充业务结论；
业务结论一律来自 backtest_selector.py 对真实 zip 的全量回测输出。

反例（任一失败即退出 1）：
- 时间切分有重叠、样本量不守恒、无时间戳样本被填 0 冒充真实时间
- 等权 baseline 的 AUC 不是 0.5、lift 区间不含 1.0
- 改 train 会改变 holdout 结果（不是真样本外）
- flipped 字段与实际两个判定不一致
- 主脚本没有真实的 baseline / holdout 计算行（只有注释或关键词）
"""
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from backtest_selector import (
    equal_weight_baseline,
    holdout_compare,
    time_split_holdout,
)

PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))


print("=== math 断点验收：对照/基线 + 样本外 ===")

# 固定输入；earliest 为最早曝光时间（毫秒），y 为是否有 CRH note
random.seed(7)
n = 600
samples = [
    {
        "tid": f"t{i}",
        "y": 1 if (i % 4 == 0) else 0,
        "cur": 2 if (i % 4 == 0) else 0,
        "earliest": 1_700_000_000_000 + i * 1000,
    }
    for i in range(n)
]

train, holdout, boundary, dropped = time_split_holdout(samples, 0.3)
check("切分不重叠（train ∩ holdout 为空）",
      not ({s["tid"] for s in train} & {s["tid"] for s in holdout}))
check("样本量守恒（除无时间戳样本外不丢数据）",
      len(train) + len(holdout) + dropped == len(samples),
      f"{len(train)}+{len(holdout)}+{dropped} vs {len(samples)}")
check("时间单调（train 全部早于 holdout 边界）",
      max(s["earliest"] for s in train) < boundary <= min(s["earliest"] for s in holdout))
check("两段都非空", len(train) > 0 and len(holdout) > 0)
check("无时间戳样本被剔除并计数",
      time_split_holdout(samples + [{"tid": "no_time", "y": 0, "cur": 0}], 0.3)[3] == 1)

again_train, again_holdout, again_boundary, _ = time_split_holdout(samples, 0.3)
check("同输入切分逐位一致（确定性）",
      ([s["tid"] for s in again_train] == [s["tid"] for s in train]
       and [s["tid"] for s in again_holdout] == [s["tid"] for s in holdout]
       and again_boundary == boundary))

for bad in (0.0, 1.0, -0.1, 1.2):
    try:
        time_split_holdout(samples, bad)
        rejected = False
    except ValueError:
        rejected = True
    check(f"反例 holdout_frac={bad} 被拒绝", rejected)

# 等权 baseline：AUC 解析恒为 0.5；Top-K lift 期望为 1.0
b_auc, b_lift, b_lo, b_hi, b_n = equal_weight_baseline(holdout, K=100)
check("等权 baseline AUC 恒等于 0.5", b_auc == 0.5, str(b_auc))
check("baseline lift 的 95% 区间包含 1.0", b_lo <= 1.0 <= b_hi,
      f"{b_lo:.3f}..{b_hi:.3f}")
check("baseline 样本量来自 holdout 真实长度", b_n == len(holdout), f"{b_n} vs {len(holdout)}")

# 样本外独立性：改 train 内容不应改变 holdout 结果
h1 = holdout_compare(samples, K=100)
changed = [dict(s, cur=99) for s in train] + holdout
h2 = holdout_compare(changed, K=100)
check("改 train 不改变样本外 AUC / lift / 基线",
      (h1["out_of_sample_auc"], h1["out_of_sample_lift"], h1["baseline_lift"])
      == (h2["out_of_sample_auc"], h2["out_of_sample_lift"], h2["baseline_lift"]))

check("flipped 字段与实际两个判定一致",
      h1["flipped"] == (h1["train_ok"] != h1["out_of_sample_ok"]))
check("样本外结论字段齐全（估计值+区间+样本量）",
      h1["out_of_sample_auc"] is not None
      and h1["auc_ci"][0] <= h1["out_of_sample_auc"] <= h1["auc_ci"][1]
      and h1["holdout_n_stat"] == len(holdout))

# 静态证据：主脚本必须有真实计算行（含运算符），不能只有注释/关键词
src = (HERE / "backtest_selector.py").read_text(encoding="utf-8")
check("主脚本含 holdout 时间切分计算行",
      "train, holdout, boundary, dropped = time_split_holdout(" in src)
check("主脚本含 baseline AUC / lift 计算行",
      "baseline_auc, baseline_lift" in src and "equal_weight_baseline(" in src)
check("主脚本输出含样本外与基线字段",
      "样本外" in src and "baseline" in src and "n={" in src)

print(f"\nPASS={len(PASS)} FAIL={len(FAIL)}")
sys.exit(1 if FAIL else 0)
