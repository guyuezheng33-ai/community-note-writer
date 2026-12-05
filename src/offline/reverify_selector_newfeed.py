"""§3 新 feed 下的排序重验与边界声明（2026-12-05）。

做两件事，口径与 verify_selector_product.py 完全相同（同一缓存、同一时间切分 holdout_frac=0.3、
同一打分 n_sugg、同一指标 Top-500 lift + AUC、同一 bootstrap 种子），不换切分、不换指标、不换样本：

1. 主数字复算：重跑一次产品口径，确认 holdout lift / AUC 与 selector_current.json 逐位一致。
   结论只标为"旧 feed 口径"。
2. 新 feed 可重算性检查：列出缓存样本的全部字段，检查是否含新 feed 门槛字段。
   官方 12 月更新只说"上榜所需用户需求提高"，没有给出数值门槛；缓存里只有 n_sugg（请求附带的
   suggestion 条数）这一个"需求强度"代理。因此**新 feed 下无法重算**，只能给出边界分析：
   在同一 holdout 内按 n_sugg >= k 截取（模拟"门槛提高、池子更集中在高需求帖"），观察同一
   打分在池内是否还有区分力。这是条件分析，不是新 feed 实测，不替代主数字，也不作为任何结论。

运行：.venv\\Scripts\\python.exe src\\offline\\reverify_selector_newfeed.py
输出：data/tables/selector_newfeed_boundary.json
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from backtest_selector import auc, bootstrap_ci, time_split_holdout, topk_lift
from verify_selector_product import CACHE, K, eval_rows, product_score

PROJECT = HERE.parent.parent
OUT = PROJECT / "data" / "tables" / "selector_newfeed_boundary.json"
CURRENT = PROJECT / "data" / "tables" / "selector_current.json"
THRESHOLDS = (1, 2, 3, 5)
# 新 feed 门槛若存在于数据中，字段名应能体现（帖子级需求计数 / 门槛标记）。
NEW_FEED_FIELD_HINTS = ("threshold", "demand", "request_count", "n_requests", "eligible_v2", "feed_version")


def main():
    with open(CACHE, encoding="utf-8") as fh:
        samples = json.load(fh)["samples"]
    samples.sort(key=lambda s: str(s.get("tid", "")))
    fields = sorted({k for s in samples[:1000] for k in s})
    has_new_field = any(h in f.lower() for f in fields for h in NEW_FEED_FIELD_HINTS)

    row = eval_rows(samples, "product(n_sugg 连续)", product_score)
    with open(CURRENT, encoding="utf-8") as fh:
        cur = json.load(fh)["rows"][0]
    same = (abs(row["holdout_lift"] - cur["holdout_lift"]) < 1e-12
            and abs(row["holdout_auc"] - cur["holdout_auc"]) < 1e-12
            and row["holdout_n"] == cur["holdout_n"] and row["train_n"] == cur["train_n"])

    _train, holdout, boundary, _ = time_split_holdout(samples, 0.3)
    for s in holdout:
        s["_f"] = product_score(s)
    boundary_rows = []
    for k in THRESHOLDS:
        sub = [s for s in holdout if s["n_sugg"] >= k]
        base = sum(s["y"] for s in sub) / len(sub) if sub else None
        a, a_lo, a_hi, _ = bootstrap_ci([(s["_f"], s["y"]) for s in sub], auc, n_boot=300)
        if len(sub) > K:
            lift, l_lo, l_hi, _ = topk_lift(sub, "_f", K, n_boot=300)
        else:
            lift = l_lo = l_hi = None
        boundary_rows.append({
            "pool": f"holdout n_sugg>={k}", "n": len(sub),
            "share_of_holdout": round(len(sub) / len(holdout), 4),
            "base_crh_rate": base, "auc": a, "auc_ci": [a_lo, a_hi],
            "top500_lift": lift, "lift_ci": [l_lo, l_hi],
        })

    out = {
        "generated_by": "src/offline/reverify_selector_newfeed.py",
        "label": "OLD FEED (pre-2026-12 eligibility) — historical batSignals cache",
        "main_recomputed": {"holdout_lift": row["holdout_lift"], "lift_ci": row["lift_ci"],
                            "holdout_auc": row["holdout_auc"], "auc_ci": row["auc_ci"],
                            "train_n": row["train_n"], "holdout_n": row["holdout_n"],
                            "boundary_ms": boundary, "matches_selector_current": same},
        "cache_fields": fields,
        "new_feed_threshold_field_present": has_new_field,
        "new_feed_recomputable": False if not has_new_field else None,
        "boundary_analysis": boundary_rows,
        "extrapolation_scope": (
            "Valid only for ranking requested posts by suggestion count inside a pool drawn like the "
            "historical feed. Not valid for: the post-2026-12 feed (higher demand threshold, smaller pool), "
            "predicting CRH counts, or this writer's own CRH rate."),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)

    print(f"[old feed] holdout lift={row['holdout_lift']:.3f} [{row['lift_ci'][0]:.3f}-{row['lift_ci'][1]:.3f}] "
          f"AUC={row['holdout_auc']:.4f} [{row['auc_ci'][0]:.4f}-{row['auc_ci'][1]:.4f}] "
          f"train_n={row['train_n']} holdout_n={row['holdout_n']} matches selector_current.json: {same}")
    print(f"cache fields: {fields}")
    print(f"new-feed threshold field present: {has_new_field} -> new feed recomputable: "
          f"{'NO' if not has_new_field else 'check manually'}")
    print("boundary analysis (same holdout, same score, conditional pools; NOT a new-feed measurement):")
    for b in boundary_rows:
        lift = "n/a(pool<=K)" if b["top500_lift"] is None else (
            f"{b['top500_lift']:.3f} [{b['lift_ci'][0]:.3f}-{b['lift_ci'][1]:.3f}]")
        print(f"  {b['pool']:<20} n={b['n']:>6} share={b['share_of_holdout']:.3f} "
              f"base={b['base_crh_rate']:.4f} AUC={b['auc']:.4f} [{b['auc_ci'][0]:.4f}-{b['auc_ci'][1]:.4f}] "
              f"top500 lift={lift}")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
