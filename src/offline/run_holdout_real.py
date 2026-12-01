"""真实数据上的样本外（holdout）复核 + 等权 baseline 对照。

用途：给 backtest_selector.py 新增的 holdout/baseline 段提供全量真实数据证据。
不缩小样本、不合成数据；只把原脚本的全量 Top-K 自助网格换成聚焦的样本外复核，
以免重复跑 12 组 2000 次自助。业务判据（lift >= 1.5 且 AUC > 0.55）不在本脚本修改。

口径说明：本脚本评估的是**旧二值打分 cur**（2*sugg>0 + 1*src>0），仅作改进来源对照。
流水线实际使用的是连续 suggestions 计数，其产品口径回测见
`verify_selector_product.py`（holdout lift 2.177）。不要把本脚本的 1.185 当成产品结论。
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))   # 让 `offline.ingest`（namespace package）可解析
sys.path.insert(0, str(HERE))

from backtest_selector import (
    CRH,
    M,
    fmt,
    fmt3,
    holdout_compare,
    log,
    tsv_rows,
)


def load_real_samples():
    log("Pass 1: 读 batSignals 请求信号...")
    feed = {}
    for row in tsv_rows("batSignals-00000.zip"):
        tid = row["tweetId"]
        try:
            sugg = json.loads(row["suggestions"]) if row.get("suggestions") else []
        except Exception:  # noqa: BLE001 - 真实回测外围兜底
            sugg = []
        src = row.get("sourceLinks") or ""
        keys = ("noteRequestFeedEligibleAtMillis", "apiSmallFeedEligibleAtMillis",
                "apiLargeFeedEligibleAtMillis", "apiXlFeedEligibleAtMillis")
        layers = sum(1 for k in keys if row.get(k, "-1") != "-1")
        times = [int(row[k]) for k in keys if row.get(k, "-1") != "-1"]
        feed[tid] = {
            "n_sugg": len(sugg), "n_src": src.count("http"), "layers": layers,
            "earliest": min(times) if times else None,
        }
    log(f"  feed 候选帖 {len(feed):,}")

    log("Pass 2: 读 notes，取 M 类 noteId -> tweetId...")
    note_tweet, m_notes = {}, set()
    for row in tsv_rows("notes-00000.zip"):
        nid = row["noteId"]
        note_tweet[nid] = row["tweetId"]
        if row["classification"] == M:
            m_notes.add(nid)
    log(f"  notes {len(note_tweet):,}，其中 M 类 {len(m_notes):,}")

    log("Pass 3: 读 nsh，取 CRH noteId...")
    crh_tweets = set()
    for row in tsv_rows("noteStatusHistory-00000.zip"):
        nid = row["noteId"]
        if nid in m_notes and row.get("mostRecentNonNMRStatus") == CRH:
            tid = note_tweet.get(nid)
            if tid:
                crh_tweets.add(tid)
    log(f"  有 M 类 CRH note 的 tweet {len(crh_tweets):,}")

    wrote = set(note_tweet.values()) & set(feed.keys())
    samples = []
    for tid in sorted(wrote):   # set 迭代顺序受 hash 随机化影响，排序后结果可复现
        f = feed[tid]
        cur = (2 if f["n_sugg"] > 0 else 0) + (1 if f["n_src"] > 0 else 0)
        samples.append({
            "tid": tid, "y": 1 if tid in crh_tweets else 0,
            "cur": cur, "n_sugg": f["n_sugg"], "n_src": f["n_src"],
            "layers": f["layers"], "earliest": f["earliest"],
        })
    log(f"  交集：写过 note 的 feed 帖 {len(samples):,}")
    return samples


def main():
    samples = load_real_samples()
    h = holdout_compare(samples)

    log("\n=== 真实数据 · 样本外 holdout + 等权 baseline（旧二值打分口径，仅对照） ===")
    log(f"  train n={h['train_n']:,} / holdout n={h['holdout_n']:,}，"
        f"时间边界={h['boundary']}，无时间戳剔除 {h['dropped']:,}")
    log(f"  样本内 train : AUC={fmt(h['train_auc'])} Top-500 lift={fmt3(h['train_lift'])}")
    ha_lo, ha_hi = h["auc_ci"]
    hl_lo, hl_hi = h["lift_ci"]
    log(f"  样本外 holdout: AUC={fmt(h['out_of_sample_auc'])} "
        f"[95% CI {fmt(ha_lo)}–{fmt(ha_hi)}] "
        f"Top-500 lift={fmt3(h['out_of_sample_lift'])} "
        f"[95% CI {fmt3(hl_lo)}–{fmt3(hl_hi)}] n={h['holdout_n_stat']:,}")
    bl_lo, bl_hi = h["baseline_ci"]
    log(f"  等权 baseline : AUC={fmt(h['baseline_auc'])} "
        f"Top-500 lift={fmt3(h['baseline_lift'])} "
        f"[95% CI {fmt3(bl_lo)}–{fmt3(bl_hi)}] n={h['holdout_n']:,}")
    log(f"  样本外结论：{'达标' if h['out_of_sample_ok'] else '不达标'}；"
        f"{'FLIP - 样本内结论不可外推' if h['flipped'] else '与样本内一致'}")
    log("  （判据 lift >= 1.5 且 AUC > 0.55 未改；本脚本只披露样本外复核）")
    log("  （产品实际打分=连续 suggestions，见 verify_selector_product.py：holdout lift 2.177）")


if __name__ == "__main__":
    main()
