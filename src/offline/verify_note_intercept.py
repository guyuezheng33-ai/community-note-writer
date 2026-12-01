"""note_intercept.py 验收：口径、反例、确定性、边界声明。

运行：python src/offline/verify_note_intercept.py
不跑全量 ratings；用纯函数与合成的小样本验证逻辑，全量数字由
note_intercept.py 主脚本单独产出，二者职责分离。
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from offline.note_intercept import (
    BOUNDARY,
    OUT,
    bootstrap_median,
    intercept,
    rating_weight,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main():
    print("=== 两代评分格式兼容 ===")
    check("HELPFUL=1", rating_weight({"helpfulnessLevel": "HELPFUL"}) == 1.0)
    check("SOMEWHAT_HELPFUL=0.5", rating_weight({"helpfulnessLevel": "SOMEWHAT_HELPFUL"}) == 0.5)
    check("NOT_HELPFUL=0", rating_weight({"helpfulnessLevel": "NOT_HELPFUL"}) == 0.0)
    check("旧格式 helpful=1", rating_weight({"helpful": "1", "notHelpful": "0"}) == 1.0)
    check("旧格式 notHelpful=1", rating_weight({"helpful": "0", "notHelpful": "1"}) == 0.0)
    check("新格式优先于旧格式", rating_weight({"helpfulnessLevel": "NOT_HELPFUL", "helpful": "1"}) == 0.0)

    print("=== 反例：不编造 ===")
    check("冲突评分剔除", rating_weight({"helpful": "1", "notHelpful": "1"}) is None)
    check("空评分剔除", rating_weight({}) is None)
    check("未知枚举剔除", rating_weight({"helpfulnessLevel": "MAYBE"}) is None)
    check("零分母返回 None", intercept(0, 0) is None)
    check("空样本 bootstrap 返回 None", bootstrap_median([])[3] == 0)

    print("=== intercept 性质 ===")
    check("全 helpful 为正", intercept(10, 10) > 0)
    check("全 not helpful 为负", intercept(0, 10) < 0)
    check("对称", abs(intercept(10, 10) + intercept(0, 10)) < 1e-9)
    check("平滑防极端", -4 < intercept(10, 10) < 4)

    print("=== bootstrap 确定性与区间 ===")
    vals = [-1.0, 0.0, 0.5, 1.0, 2.0]
    a = bootstrap_median(vals, n_boot=200, seed=0)
    b = bootstrap_median(vals, n_boot=200, seed=0)
    check("同种子逐值一致", a == b)
    check("样本量=5", a[3] == 5)
    check("中位=0.5", abs(a[0] - 0.5) < 1e-9, str(a[0]))
    check("CI 下界<=点估计<=上界", a[1] <= a[0] <= a[2], str(a))

    print("=== 边界声明与产物结构 ===")
    d = json.loads(OUT.read_text(encoding="utf-8"))
    check("boundary 与 holdout 一致", d["boundary"] == BOUNDARY)
    check("边界声明保留", "非本产品计分期实测" in d["boundary_note"])
    check("不声称名次", "不声称名次" in d["boundary_note"])
    for k in ("train", "holdout", "preferred"):
        check(f"{k} 有 median/n/n", all(x in d[k] for x in ("median", "ci", "n")))
    check("样本量充足(train)", d["train"]["n"] > 100, str(d["train"]["n"]))
    check("样本量充足(holdout)", d["holdout"]["n"] > 10, str(d["holdout"]["n"]))
    check("评分行数真实(>2亿)", d["ratings_rows"] > 200_000_000, str(d["ratings_rows"]))
    check("两代格式合并后 notes 远多于旧口径", d["notes_with_signal"] > 100_000,
          str(d["notes_with_signal"]))

    print(f"\nPASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
