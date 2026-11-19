"""L1 选贴器诚实回测。

问题：main.py::_rank_posts 用 (suggestions +2, source_links +1, quoted/reply +1)
排序，从未验证过。本脚本用公开数据检验这套打分是否真能预测 CRH。

设计（严守"选贴时可得"原则，避免数据泄漏）：
- 候选池 = batSignals 里的 tweetId（这些是"被请求 note 的帖子"，即真实 feed）
- 特征   = 仅用 batSignals 字段（suggestions 数、sourceLinks 数、命中几层 feed、
           最早曝光时间）——选贴时全部可得，不含任何 note 文本/标签
- 标签   = 该 tweet 是否存在至少一条 M 类且 CRH 的 note
           （join notes + nsh，用与 build_signals.py 相同的 CRH 定义）
- 现状对照 = 复刻 _rank_posts 的打分，看它 vs 随机 vs 单一特征的效果

若 Top-K lift < 1.5 或 AUC 接近 0.5 → 判定现选贴器无效，必须重做。
不放宽判据。
"""
import csv
import io
import json
import random
import zipfile
from collections import defaultdict

csv.field_size_limit(10**7)
BASE = "D:/桌面/Writing Agents for Community Notes/"
CRH = "CURRENTLY_RATED_HELPFUL"
M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
random.seed(0)


def log(*a):
    print(*a, flush=True)


def tsv_rows(zname):
    with zipfile.ZipFile(BASE + zname) as z:
        with z.open(z.namelist()[0]) as fh:
            r = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"), delimiter="\t")
            for row in r:
                yield row


def auc(scores_labels):
    """Mann-Whitney AUC。"""
    data = sorted(scores_labels)
    n = len(data)
    pos = sum(1 for _, y in data if y)
    neg = n - pos
    if pos == 0 or neg == 0:
        return None
    rank_sum = 0.0
    i = 0
    while i < n:
        j = i
        while j < n and data[j][0] == data[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        rank_sum += avg_rank * sum(1 for _, y in data[i:j] if y)
        i = j
    return (rank_sum - pos * (pos + 1) / 2.0) / (pos * neg)


def main():
    # ---------- Pass 1: batSignals -> feed 特征 ----------
    log("Pass 1: 读 batSignals 请求信号...")
    feed = {}
    for row in tsv_rows("batSignals-00000.zip"):
        tid = row["tweetId"]
        try:
            sugg = json.loads(row["suggestions"]) if row.get("suggestions") else []
        except Exception:
            sugg = []
        src = row.get("sourceLinks") or ""
        feed_layers = sum(
            1 for k in ("noteRequestFeedEligibleAtMillis", "apiSmallFeedEligibleAtMillis",
                        "apiLargeFeedEligibleAtMillis", "apiXlFeedEligibleAtMillis")
            if row.get(k, "-1") != "-1"
        )
        # 最早非零曝光时间（越早曝光→越早能写 note）
        times = [int(row[k]) for k in ("noteRequestFeedEligibleAtMillis", "apiSmallFeedEligibleAtMillis",
                                       "apiLargeFeedEligibleAtMillis", "apiXlFeedEligibleAtMillis")
                 if row.get(k, "-1") != "-1"]
        earliest = min(times) if times else None
        feed[tid] = {
            "n_sugg": len(sugg),
            "n_src": src.count("http"),
            "layers": feed_layers,
            "earliest": earliest,
        }
    log(f"  feed 候选帖 {len(feed):,}")

    # ---------- Pass 2: notes -> tweetId 的 M 类 noteId ----------
    log("Pass 2: 读 notes，取 M 类 noteId -> tweetId...")
    note_tweet = {}
    m_notes = set()
    for row in tsv_rows("notes-00000.zip"):
        nid = row["noteId"]
        note_tweet[nid] = row["tweetId"]
        if row["classification"] == M:
            m_notes.add(nid)
    log(f"  notes {len(note_tweet):,}，其中 M 类 {len(m_notes):,}")

    # ---------- Pass 3: nsh -> CRH noteId ----------
    log("Pass 3: 读 nsh，取 CRH noteId...")
    crh_tweets = set()
    for row in tsv_rows("noteStatusHistory-00000.zip"):
        nid = row["noteId"]
        if nid in m_notes and row.get("mostRecentNonNMRStatus") == CRH:
            tid = note_tweet.get(nid)
            if tid:
                crh_tweets.add(tid)
    log(f"  有 M 类 CRH note 的 tweet {len(crh_tweets):,}")

    # ---------- Join：只在"有 note 的 feed 帖"上算，避免选择性偏差 ----------
    # 只有实际写过 note 的帖子才知道 CRH 与否；未写 note 的帖子无标签，剔除。
    wrote = set(note_tweet.values()) & set(feed.keys())
    log(f"  交集：写过 note 的 feed 帖 {len(wrote):,}")
    samples = []
    for tid in wrote:
        f = feed[tid]
        # 现选贴器打分（复刻 _rank_posts：suggestions>0 +2, sourceLinks +1；
        # quoted/reply 离线不可得，此处只能近似为 0，故现状分数上限较低——如实记录）
        cur_score = (2 if f["n_sugg"] > 0 else 0) + (1 if f["n_src"] > 0 else 0)
        samples.append({
            "tid": tid,
            "y": 1 if tid in crh_tweets else 0,
            "cur": cur_score,
            "n_sugg": f["n_sugg"],
            "n_src": f["n_src"],
            "layers": f["layers"],
        })
    base_rate = sum(s["y"] for s in samples) / len(samples)
    log(f"\n基准 CRH 率（写过 note 的 feed 帖）= {base_rate:.4f}，样本 {len(samples):,}")

    # ---------- 各特征 AUC ----------
    log("\n=== 单特征 AUC（0.5=随机）===")
    for feat in ("cur", "n_sugg", "n_src", "layers"):
        a = auc([(float(s[feat]), s["y"]) for s in samples])
        log(f"  {feat:8s}: AUC={a:.4f}" if a else f"  {feat}: 无正负样本")

    # ---------- Top-K lift ----------
    log("\n=== Top-K CRH 率 vs 随机（lift）===")
    for feat in ("cur", "n_sugg", "layers"):
        ranked = sorted(samples, key=lambda s: s[feat], reverse=True)
        for K in (100, 500, 1000):
            top = ranked[:K]
            top_rate = sum(s["y"] for s in top) / len(top)
            lift = top_rate / base_rate if base_rate else 0
            log(f"  {feat:8s} K={K:5d}: top_rate={top_rate:.4f}  lift={lift:.3f}")
    # 随机对照（多次取平均）
    rnd_rates = []
    for _ in range(20):
        pick = random.sample(samples, 500)
        rnd_rates.append(sum(s["y"] for s in pick) / len(pick))
    log(f"  {'random':8s} K=  500: rate={sum(rnd_rates)/len(rnd_rates):.4f}  lift≈1.0")

    # ---------- verdict ----------
    a_cur = auc([(float(s["cur"]), s["y"]) for s in samples])
    ranked = sorted(samples, key=lambda s: s["cur"], reverse=True)[:500]
    top_rate = sum(s["y"] for s in ranked) / len(ranked)
    lift = top_rate / base_rate if base_rate else 0
    log("\n=== 判定（验收标准：Top-500 lift ≥ 1.5 且 AUC > 0.55）===")
    ok = (a_cur is not None and a_cur > 0.55 and lift >= 1.5)
    log(f"  现选贴器 AUC={a_cur:.4f}, Top-500 lift={lift:.3f}")
    log("  VERDICT: " + ("PASS - 选贴器有效" if ok else "FAIL - 选贴器无效，必须重做"))
    return ok


if __name__ == "__main__":
    main()
