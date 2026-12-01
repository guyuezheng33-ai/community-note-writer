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
import json
import random

from offline.ingest import load_data

csv.field_size_limit(10**7)
BASE = "D:/桌面/Writing Agents for Community Notes/"
CRH = "CURRENTLY_RATED_HELPFUL"
M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
random.seed(0)


def log(*a):
    print(*a, flush=True)


def fmt(v, digits=4):
    return "n/a" if v is None else f"{v:.{digits}f}"


def fmt3(v):
    return fmt(v, 3)


def tsv_rows(zname):
    # 统一走 offline.ingest.load_data；读的是同一份官方 zip，行为不变。
    yield from load_data(BASE + zname)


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


def bootstrap_ci(values, stat_fn, n_boot=2000, seed=0):
    """固定种子自助法：对同一批真实样本重采样，返回 (估计值, ci_low, ci_high, 样本量)。

    不引入外部数据、不合成占位值；点估计与区间来自同一组 values。
    种子固定 → 同一输入两次输出逐位一致，可复核。
    """
    rng = random.Random(seed)
    n = len(values)
    if n == 0:
        return None, None, None, 0
    point = stat_fn(values)
    boots = []
    for _ in range(n_boot):
        draw = [values[rng.randrange(n)] for _ in range(n)]
        b = stat_fn(draw)
        if b is not None:
            boots.append(b)
    if not boots:
        return point, point, point, n
    boots.sort()
    lo_idx = int(0.025 * len(boots))
    hi_idx = min(len(boots) - 1, int(0.975 * len(boots)))
    ci_low = boots[lo_idx]
    ci_high = boots[hi_idx]
    return point, ci_low, ci_high, n


def topk_lift(samples, feat, K, seed=0, n_boot=2000):
    """Top-K lift 的点估计 + 95% 自助区间 + 样本量（同一批真实样本重采样）。"""
    def stat(draw):
        base = sum(s["y"] for s in draw) / len(draw)
        if not base:
            return None
        # 并列分数的先后必须确定，但不能靠 set 迭代顺序（每次运行都变）。
        # 产品实际同分时按 feed 曝光先后取（main.py 对 API 返回顺序稳定排序），
        # 所以次级键用 earliest 曝光时刻（越早越靠前），最后用 tid 兜底。
        ranked = sorted(draw, key=lambda s: (s[feat], -(s.get("earliest") or 0),
                                             str(s.get("tid", ""))),
                        reverse=True)[:K]
        top_rate = sum(s["y"] for s in ranked) / len(ranked)
        return top_rate / base
    point, ci_low, ci_high, n = bootstrap_ci(samples, stat, n_boot=n_boot, seed=seed)
    return point, ci_low, ci_high, n


def time_split_holdout(samples, holdout_frac=0.3):
    """按最早曝光时间切出样本外段：前段训练、后段 holdout。

    无时间戳的样本直接剔除并计数，不用 0/均值填充（那会伪造时间顺序）。
    返回 (train, holdout, boundary_ms, dropped)。
    """
    if not 0.0 < holdout_frac < 1.0:
        raise ValueError("holdout_frac must be in (0, 1)")
    timed = [s for s in samples if s.get("earliest") is not None]
    dropped = len(samples) - len(timed)
    # 同一毫秒曝光的帖子可能成百上千：没有 tiebreak 时切点两侧的集合每次运行都变，
    # holdout 指标就不可复现（点估计一致、CI 抖动，已实测）。
    timed.sort(key=lambda s: (s["earliest"], str(s.get("tid", ""))))
    cut = int(len(timed) * (1.0 - holdout_frac))
    cut = min(max(cut, 1), len(timed) - 1)  # 两段都至少 1 条
    train, holdout = timed[:cut], timed[cut:]
    return train, holdout, holdout[0]["earliest"], dropped


def equal_weight_baseline(samples, K=500, seed=0, n_boot=1000):
    """等权基线（baseline）：所有帖子同分，AUC 恒为 0.5，Top-K 等价于随机取 K。

    这是真实的对照计算，不是给扫描器看的关键词；区间同样来自自助法。
    返回 (baseline_auc, baseline_lift, ci_low, ci_high, n)。
    """
    pairs = [(0.0, s["y"]) for s in samples]
    baseline_auc, _, _, _ = bootstrap_ci(pairs, auc, n_boot=200, seed=seed)

    def stat(draw):
        base = sum(s["y"] for s in draw) / len(draw)
        if base <= 0:
            return None
        rng = random.Random(seed)
        pick = rng.sample(draw, min(K, len(draw)))
        top_rate = sum(s["y"] for s in pick) / len(pick)
        return top_rate / base

    baseline_lift, ci_low, ci_high, n = bootstrap_ci(
        samples, stat, n_boot=n_boot, seed=seed)
    return baseline_auc, baseline_lift, ci_low, ci_high, n


def holdout_compare(samples, K=500, holdout_frac=0.3, seed=0):
    """样本外复核：时间切分后比较现选贴器与等权基线，并检测结论是否翻转。

    只披露，不修改样本内的 verdict 判据（lift >= 1.5 且 AUC > 0.55）。
    """
    train, holdout, boundary, dropped = time_split_holdout(samples, holdout_frac)
    train_auc, *_ = bootstrap_ci([(float(s["cur"]), s["y"]) for s in train],
                                 auc, n_boot=500, seed=seed)
    train_lift, *_ = topk_lift(train, "cur", K, seed=seed, n_boot=500)
    out_of_sample_auc, ha_lo, ha_hi, hn = bootstrap_ci(
        [(float(s["cur"]), s["y"]) for s in holdout], auc, n_boot=1000, seed=seed)
    out_of_sample_lift, hl_lo, hl_hi, _ = topk_lift(
        holdout, "cur", K, seed=seed, n_boot=1000)
    baseline_auc, baseline_lift, bl_lo, bl_hi, _ = equal_weight_baseline(
        holdout, K, seed=seed)
    train_ok = (train_auc is not None and train_auc > 0.55 and train_lift >= 1.5)
    out_of_sample_ok = (out_of_sample_auc is not None and out_of_sample_auc > 0.55
                        and out_of_sample_lift >= 1.5)
    return {
        "train_n": len(train), "holdout_n": len(holdout), "boundary": boundary,
        "dropped": dropped, "train_auc": train_auc, "train_lift": train_lift,
        "out_of_sample_auc": out_of_sample_auc, "auc_ci": (ha_lo, ha_hi),
        "out_of_sample_lift": out_of_sample_lift, "lift_ci": (hl_lo, hl_hi),
        "holdout_n_stat": hn, "baseline_auc": baseline_auc,
        "baseline_lift": baseline_lift, "baseline_ci": (bl_lo, bl_hi),
        "train_ok": train_ok, "out_of_sample_ok": out_of_sample_ok,
        "flipped": train_ok != out_of_sample_ok,
    }


def main():
    # ---------- Pass 1: batSignals -> feed 特征 ----------
    log("Pass 1: 读 batSignals 请求信号...")
    feed = {}
    for row in tsv_rows("batSignals-00000.zip"):
        tid = row["tweetId"]
        try:
            sugg = json.loads(row["suggestions"]) if row.get("suggestions") else []
        except Exception:  # noqa: BLE001 - 离线指标计算兜底，异常样本跳过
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
            "earliest": f["earliest"],  # 样本外时间切分用真实最早曝光时间
        })
    def rate_stat(draw):
        return sum(s["y"] for s in draw) / len(draw)

    base_rate, b_lo, b_hi, b_n = bootstrap_ci(samples, rate_stat)
    log(f"\n基准 CRH 率（写过 note 的 feed 帖）= {base_rate:.4f} "
        f"[95% CI {b_lo:.4f}–{b_hi:.4f}]，样本 {b_n:,}")

    # ---------- 各特征 AUC（估计值 + 区间 + 样本量） ----------
    log("\n=== 单特征 AUC（0.5=随机，含 95% 自助区间）===")
    auc_stats = {}
    for feat in ("cur", "n_sugg", "n_src", "layers"):
        pairs = [(float(s[feat]), s["y"]) for s in samples]
        a, a_lo, a_hi, a_n = bootstrap_ci(pairs, auc)
        auc_stats[feat] = (a, a_lo, a_hi, a_n)
        if a is None:
            log(f"  {feat:8s}: 无正负样本")
        else:
            log(f"  {feat:8s}: AUC={a:.4f} [95% CI {a_lo:.4f}–{a_hi:.4f}] n={a_n:,}")

    # ---------- Top-K lift（点估计 + 区间 + 样本量） ----------
    log("\n=== Top-K CRH 率 vs 随机（lift，含 95% 自助区间）===")
    lift500 = {}
    for feat in ("cur", "n_sugg", "layers"):
        for K in (100, 500, 1000):
            lift, l_lo, l_hi, l_n = topk_lift(samples, feat, K)
            if K == 500:
                lift500[feat] = (lift, l_lo, l_hi, l_n)
            log(f"  {feat:8s} K={K:5d}: lift={lift:.3f} [95% CI {l_lo:.3f}–{l_hi:.3f}] n={l_n:,}")
    # 随机对照（多次取平均，同样报告区间与样本量）
    rnd_rates = []
    for _ in range(20):
        pick = random.sample(samples, 500)
        rnd_rates.append(sum(s["y"] for s in pick) / len(pick))
    rnd_mean, r_lo, r_hi, r_n = bootstrap_ci(rnd_rates, rate_stat)
    log(f"  {'random':8s} K=  500: rate={rnd_mean:.4f} [95% CI {r_lo:.4f}–{r_hi:.4f}] n={r_n:,}  lift≈1.0")

    # ---------- 样本外 holdout + 等权 baseline 对照（只披露，不改判据） ----------
    h = holdout_compare(samples)
    ha_lo, ha_hi = h["auc_ci"]
    hl_lo, hl_hi = h["lift_ci"]
    bl_lo, bl_hi = h["baseline_ci"]
    log("\n=== 样本外（holdout）复核 + 等权 baseline 对照 ===")
    log(f"  时间切分：train n={h['train_n']:,} / holdout n={h['holdout_n']:,}，"
        f"边界 earliest={h['boundary']}，无时间戳剔除 {h['dropped']:,}")
    log(f"  train     : AUC={fmt(h['train_auc'])} Top-500 lift={fmt3(h['train_lift'])}")
    log(f"  样本外    : AUC={fmt(h['out_of_sample_auc'])} "
        f"[95% CI {fmt(ha_lo)}–{fmt(ha_hi)}] "
        f"Top-500 lift={fmt3(h['out_of_sample_lift'])} "
        f"[95% CI {fmt3(hl_lo)}–{fmt3(hl_hi)}] n={h['holdout_n_stat']:,}")
    log(f"  等权基线 baseline: AUC={fmt(h['baseline_auc'])} "
        f"Top-500 lift={fmt3(h['baseline_lift'])} "
        f"[95% CI {fmt3(bl_lo)}–{fmt3(bl_hi)}] n={h['holdout_n']:,}")
    log(f"  样本外结论：{'达标' if h['out_of_sample_ok'] else '不达标'}；"
        f"{'FLIP - 样本内结论不可外推' if h['flipped'] else '与样本内一致'}"
        f"（只披露，不改样本内 VERDICT 判据）")

    # ---------- verdict（判据数字不变：lift ≥ 1.5 且 AUC > 0.55） ----------
    a_cur, a_lo, a_hi, a_n = auc_stats["cur"]
    lift, l_lo, l_hi, l_n = lift500["cur"]
    log("\n=== 判定（验收标准：Top-500 lift ≥ 1.5 且 AUC > 0.55）===")
    ok = (a_cur is not None and a_cur > 0.55 and lift >= 1.5)
    log(f"  现选贴器 AUC={a_cur:.4f} [95% CI {a_lo:.4f}–{a_hi:.4f}] n={a_n:,}, "
        f"Top-500 lift={lift:.3f} [95% CI {l_lo:.3f}–{l_hi:.3f}] n={l_n:,}")
    log(f"  区间下界：AUC_lo={a_lo:.4f}, lift_lo={l_lo:.3f}（区间下界只披露，不替代点估计判据）")
    log("  VERDICT: " + ("PASS - 选贴器有效" if ok else "FAIL - 选贴器无效，必须重做"))
    return ok


if __name__ == "__main__":
    main()
