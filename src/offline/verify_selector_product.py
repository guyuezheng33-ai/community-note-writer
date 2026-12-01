"""选贴器「产品口径」正式回测。

背景：写up 此前报的 holdout lift 1.185 测的是旧二值打分 cur
(2*sugg>0 + 1*src>0)，而 main.py::selection_score 早已改为连续
len(note_request_suggestions)。测废弃口径会低估产品，也会让判据
看起来未达。本脚本以「代码实际使用的打分」为主评估对象，旧口径
保留为对照，判据数字不变（Top-500 lift >= 1.5 且 AUC > 0.55）。

只读官方 zip 的缓存样本；不训练、不改判据、不调阈值。
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))   # 让 backtest_selector 里的 `offline.ingest` 可解析
sys.path.insert(0, str(HERE))

from backtest_selector import (
    auc,
    bootstrap_ci,
    equal_weight_baseline,
    fmt,
    fmt3,
    log,
    time_split_holdout,
    topk_lift,
)

CACHE = Path(r"D:\桌面\Writing Agents for Community Notes\note-writer\data\cache\holdout_samples.json")
OUT = Path(r"D:\桌面\Writing Agents for Community Notes\note-writer\data\tables\selector_current.json")
K = 500


def product_score(s):
    """与 main.py::selection_score 逐字一致：连续 suggestions 计数。"""
    return float(s["n_sugg"])


def legacy_score(s):
    """旧二值打分，仅作对照。suggestions>0 +2, sourceLinks>0 +1。"""
    return (2.0 if s["n_sugg"] > 0 else 0.0) + (1.0 if s["n_src"] > 0 else 0.0)


def eval_rows(samples, label, fn, n_boot=300):
    train, holdout, boundary, dropped = time_split_holdout(samples, 0.3)
    for s in train:
        s["_f"] = fn(s)
    for s in holdout:
        s["_f"] = fn(s)
    tr_auc, *_ = bootstrap_ci([(s["_f"], s["y"]) for s in train], auc, n_boot=200)
    tr_lift, *_ = topk_lift(train, "_f", K, n_boot=200)
    ho_auc, a_lo, a_hi, _a_n = bootstrap_ci([(s["_f"], s["y"]) for s in holdout], auc, n_boot=n_boot)
    ho_lift, l_lo, l_hi, l_n = topk_lift(holdout, "_f", K, n_boot=n_boot)
    tops = {}
    for k in (100, 1000):
        v, *_ = topk_lift(holdout, "_f", k, n_boot=0)
        tops[f"top{k}"] = v
    return {
        "label": label, "train_n": len(train), "holdout_n": len(holdout),
        "boundary": boundary, "dropped": dropped,
        "train_auc": tr_auc, "train_lift": tr_lift,
        "holdout_auc": ho_auc, "auc_ci": [a_lo, a_hi],
        "holdout_lift": ho_lift, "lift_ci": [l_lo, l_hi],
        "topk_extra": tops, "n_stat": l_n,
        "pass": bool(ho_auc and ho_auc > 0.55 and ho_lift and ho_lift >= 1.5),
    }


def main():
    with open(CACHE, encoding="utf-8") as fh:
        samples = json.load(fh)["samples"]
    # bootstrap 的重采样按下标取样，输入顺序会改变抽样结果；按 tid 排序后，
    # 无论缓存是哪次构建的（旧版用 set 顺序写的）都能得到同一组数字。
    samples.sort(key=lambda s: str(s.get("tid", "")))
    log(f"样本 {len(samples):,}，正例 {sum(s['y'] for s in samples):,}")

    rows = [eval_rows(samples, "product(n_sugg 连续)", product_score),
            eval_rows(samples, "legacy(二值化对照)", legacy_score)]

    # 等权基线（同一 holdout）
    _train, holdout, boundary, _ = time_split_holdout(samples, 0.3)
    b_auc, b_lift, b_lo, b_hi, b_n = equal_weight_baseline(holdout, K, n_boot=300)
    base_rate = sum(s["y"] for s in holdout) / len(holdout)

    log("\n=== 产品口径 vs 旧口径（时间切分，无未来数据）===")
    log(f"  holdout 基准 CRH 率={base_rate:.4f}，n={len(holdout):,}，boundary={boundary}")
    for r in rows:
        log(f"  {r['label']:<22} train AUC={fmt(r['train_auc'])} lift={fmt3(r['train_lift'])} | "
            f"holdout AUC={fmt(r['holdout_auc'])} [{fmt(r['auc_ci'][0])}-{fmt(r['auc_ci'][1])}] "
            f"lift={fmt3(r['holdout_lift'])} [{fmt3(r['lift_ci'][0])}-{fmt3(r['lift_ci'][1])}] "
            f"top100={fmt3(r['topk_extra']['top100'])} top1000={fmt3(r['topk_extra']['top1000'])}")
    log(f"  等权基线                  holdout AUC={fmt(b_auc)} lift={fmt3(b_lift)} [{fmt3(b_lo)}-{fmt3(b_hi)}]")

    verdict = rows[0]["pass"]
    log("\n判据（Top-500 lift >= 1.5 且 AUC > 0.55）："
        + ("PASS — 产品口径达标" if verdict else "FAIL — 未达，按实写披露"))
    log("说明：本脚本不改判据、不调阈值；旧口径 1.185 保留作为改进来源的对照。")

    payload = {
        "generated_by": "src/offline/verify_selector_product.py",
        "cache": str(CACHE), "K": K, "base_rate": base_rate,
        "boundary": boundary, "rows": rows,
        "baseline": {"auc": b_auc, "lift": b_lift, "ci": [b_lo, b_hi], "n": b_n},
        "verdict_pass": verdict,
        "note": "product 口径 = main.py::selection_score（连续 n_suggestions）；legacy = 旧二值打分，仅对照",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    log(f"\n表已写入 {OUT}")
    return verdict


if __name__ == "__main__":
    main()
