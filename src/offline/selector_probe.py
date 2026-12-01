"""只读扫描：可得特征在 holdout 上的 AUC / Top-K lift 天花板。
不训练、不改产品；用于判断 lift>=1.5 是否在特征层面可达。
"""
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from backtest_selector import auc, bootstrap_ci, time_split_holdout, topk_lift

CACHE = Path(r"D:\桌面\Writing Agents for Community Notes\note-writer\data\cache\holdout_samples.json")
K = 500


def load():
    with open(CACHE, encoding="utf-8") as fh:
        return json.load(fh)["samples"]


def cur_score(s):
    return (2.0 if s["n_sugg"] > 0 else 0.0) + (1.0 if s["n_src"] > 0 else 0.0)


FEATS = {
    "cur(二值化)": cur_score,
    "n_sugg(连续)": lambda s: float(s["n_sugg"]),
    "n_src(连续)": lambda s: float(s["n_src"]),
    "layers": lambda s: float(s["layers"]),
    "log1p(sugg)": lambda s: math.log1p(s["n_sugg"]),
    "log1p(src)": lambda s: math.log1p(s["n_src"]),
    "sugg+src": lambda s: s["n_sugg"] + s["n_src"],
    "sugg+src+layers": lambda s: s["n_sugg"] + s["n_src"] + s["layers"],
    "2*sugg+src": lambda s: 2 * s["n_sugg"] + s["n_src"],
    "log和": lambda s: math.log1p(s["n_sugg"]) + math.log1p(s["n_src"]) + 0.5 * s["layers"],
    "双信号×层": lambda s: (1.0 if s["n_sugg"] > 0 and s["n_src"] > 0 else 0.0) * (1 + s["layers"]),
}


def main():
    samples = load()
    train, holdout, boundary, dropped = time_split_holdout(samples, 0.3)
    print(f"train n={len(train):,}  holdout n={len(holdout):,}  boundary={boundary}  dropped={dropped}")
    base_h = sum(s["y"] for s in holdout) / len(holdout)
    print(f"holdout 基准 CRH 率 = {base_h:.4f}  -> lift 1.5 需要 top{K} 命中 >= {base_h*1.5:.4f}\n")

    print(f"{'特征':<16} {'train_AUC':>9} {'hold_AUC':>9} {'hold_lift':>10} {'CI':>18}")
    for name, fn in FEATS.items():
        tr = [(fn(s), s["y"]) for s in train]
        ho = [(fn(s), s["y"]) for s in holdout]
        a_tr, *_ = bootstrap_ci(tr, auc, n_boot=200)
        a_ho, lo, hi, _ = bootstrap_ci(ho, auc, n_boot=500)
        lf, ll, lh, _ = topk_lift(holdout, "__f__", K, n_boot=500) if False else (None, None, None, None)
        # topk_lift 需要字段名，临时注入
        for s in holdout:
            s["__f__"] = fn(s)
        lf, ll, lh, _ = topk_lift(holdout, "__f__", K, n_boot=500)
        print(f"{name:<16} {(a_tr or 0):9.4f} {(a_ho or 0):9.4f} {lf:10.3f}  [{ll:.3f}-{lh:.3f}]")

    # 分箱率表：train 上定箱与率，holdout 只做查表
    print("\n=== 分箱率表（train 拟合 -> holdout 查表） ===")
    import bisect

    def bin_rate_model(feat_name, fn, nbins=8):
        vals = sorted(fn(s) for s in train)
        cuts = [vals[int(len(vals) * i / nbins)] for i in range(1, nbins)]
        # train 每箱正率（加 1 平滑，避免零样本箱）
        pos = [1] * nbins
        tot = [2] * nbins
        for s in train:
            b = bisect.bisect_right(cuts, fn(s))
            tot[b] += 1
            pos[b] += s["y"]
        rates = [pos[i] / tot[i] for i in range(nbins)]

        def score(s):
            return rates[bisect.bisect_right(cuts, fn(s))]
        return score, cuts, rates

    for name in ("n_sugg(连续)", "n_src(连续)", "layers", "sug小计"):
        fn = FEATS.get(name) or (lambda s: s["n_sugg"] + s["n_src"])
        score, _cuts, rates = bin_rate_model(name, fn)
        ho = [(score(s), s["y"]) for s in holdout]
        a, lo, hi, _ = bootstrap_ci(ho, auc, n_boot=500)
        for s in holdout:
            s["__b__"] = score(s)
        lf, ll, lh, _ = topk_lift(holdout, "__b__", K, n_boot=500)
        print(f"{name:<12} AUC={a:7.4f} [{lo:.4f}-{hi:.4f}]  lift={lf:6.3f} [{ll:.3f}-{lh:.3f}]  rates={[round(r,3) for r in rates]}")

    # 两两组合（率表相加）
    print("\n=== 率表相加（sugg_rate + src_rate + 0.5*layers_rate） ===")
    m = {}
    for key in ("n_sugg", "n_src", "layers"):
        fn = FEATS["n_sugg(连续)"] if key == "n_sugg" else (FEATS["n_src(连续)"] if key == "n_src" else FEATS["layers"])
        m[key] = bin_rate_model(key, fn)[0]

    def combo(s):
        return m["n_sugg"](s) + m["n_src"](s) + 0.5 * m["layers"](s)

    ho = [(combo(s), s["y"]) for s in holdout]
    a, lo, hi, _ = bootstrap_ci(ho, auc, n_boot=500)
    for s in holdout:
        s["__c__"] = combo(s)
    lf, ll, lh, _ = topk_lift(holdout, "__c__", K, n_boot=500)
    print(f"combo         AUC={a:7.4f} [{lo:.4f}-{hi:.4f}]  lift={lf:6.3f} [{ll:.3f}-{lh:.3f}]")


if __name__ == "__main__":
    main()
