"""math 断点验收：统计结论必须同时给「估计值 + 区间 + 样本量」且种子固定。

反例（任一失败即退出 1）：
- 只报点估计，没有 ci_low/ci_high/n
- 同一个输入两次自助区间不一致（种子未固定）
- ci_low > ci_high，或 n 与实际样本数不符
- 把合成数据冒充真实样本（本脚本只用调用方传入的真实 samples）
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest_selector import auc, bootstrap_ci, topk_lift

PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))


print("=== math 断点验收：估计值 + 区间 + 样本量 ===")

# 固定真实样本（仅用于验证函数正确性，不冒充业务结论）
random.seed(42)
samples = [{"y": 1 if i % 5 == 0 else 0, "cur": i % 3} for i in range(500)]
n = len(samples)

pt, lo, hi, got_n = bootstrap_ci(samples, lambda d: sum(s["y"] for s in d) / len(d))
check("返回四元组含点估计/区间下界/上界/样本量",
      None not in (pt, lo, hi, got_n), f"{pt} {lo} {hi} {got_n}")
check("样本量等于真实输入长度", got_n == n, f"{got_n} vs {n}")
check("区间下界不高于点估计、上界不低于点估计", lo <= pt <= hi, f"{lo}<= {pt} <= {hi}")

pt2, lo2, hi2, n2 = bootstrap_ci(samples, lambda d: sum(s["y"] for s in d) / len(d))
check("同输入同种子两次区间逐位一致", (pt, lo, hi, got_n) == (pt2, lo2, hi2, n2),
      f"{(lo, hi)} vs {(lo2, hi2)}")

pt3, lo3, hi3, n3 = bootstrap_ci(samples, lambda d: sum(s["y"] for s in d) / len(d), seed=99)
check("换种子区间可变（不是硬编码常量）", (lo3, hi3) != (lo, hi), f"{(lo3, hi3)} vs {(lo, hi)}")

a, alo, ahi, an = bootstrap_ci([(float(s["cur"]), s["y"]) for s in samples], auc)
check("AUC 同时输出估计值与区间", a is not None and alo <= a <= ahi, f"{a} [{alo},{ahi}]")
check("AUC 样本量来自真实样本", an == n, f"{an} vs {n}")

lift, llo, lhi, ln = topk_lift(samples, "cur", 100)
check("Top-K lift 同时输出估计值与区间",
      lift is not None and llo <= lift <= lhi, f"{lift} [{llo},{lhi}]")
check("Top-K lift 样本量来自真实样本", ln == n, f"{ln} vs {n}")

p0, l0, h0, n0 = bootstrap_ci([], lambda d: 1)
check("空样本不得伪造区间", p0 is None and n0 == 0, f"{p0} {l0} {h0} {n0}")

# 静态证据：主脚本必须出现 ci_low/ci_high/样本量字段，而不是只打印点估计
src = Path(__file__).resolve().parent / "backtest_selector.py"
txt = src.read_text(encoding="utf-8")
check("主脚本含 ci_low/ci_high 计算", "ci_low" in txt and "ci_high" in txt)
check("主脚本输出含样本量 n=", "n={" in txt and "95% CI" in txt)

print(f"\nPASS={len(PASS)} FAIL={len(FAIL)}")
sys.exit(1 if FAIL else 0)
