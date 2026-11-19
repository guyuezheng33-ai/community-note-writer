"""L0 数据层补充：从 ratings 派生「评分分布」信号。

设计修正记录（2026-11-19，见 _design/evidence/s5_redesign.md）：
  原计划用 agree/disagree 重建「跨立场共识」，经本轮数据核实为错误设计：
  1. 被标为 CRH 的早期注记，agree/disagree 评分全为 0（字段未被使用）；
  2. ratingSourceBucketed 全是 DEFAULT，数据里没有立场代理；
  3. 用 2026 年终局状态标注 2021 年评分存在时间错配。
  改为不依赖终局标签、不依赖立场字段、且直接服务写作/闸门的信号。

合规：只做统计聚合，不训练任何模型。

输入：D:/桌面/Writing Agents for Community Notes/ratings-*.zip
输出：data/rating_signals.json

字段来自本轮核实的真实表头（35 列）。
"""
import csv
import io
import json
import os
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone

csv.field_size_limit(10**7)

BASE = "D:/桌面/Writing Agents for Community Notes/"
OUT = os.path.join(os.path.dirname(__file__), "..", "..", "data", "rating_signals.json")
SHARDS = int(os.environ.get("RATING_SHARDS", "9"))

HELPFUL_REASON_COLS = [
    "helpfulUnbiasedLanguage", "helpfulAddressesClaim", "helpfulGoodSources",
    "helpfulInformative", "helpfulClear", "helpfulImportantContext",
    "helpfulEmpathetic", "helpfulUniqueContext", "helpfulOther",
]
NH_COLS = [
    "notHelpfulOther", "notHelpfulIncorrect",
    "notHelpfulSourcesMissingOrUnreliable", "notHelpfulOpinionSpeculationOrBias",
    "notHelpfulMissingKeyPoints", "notHelpfulOutdated", "notHelpfulHardToUnderstand",
    "notHelpfulArgumentativeOrBiased", "notHelpfulOffTopic",
    "notHelpfulSpamHarassmentOrAbuse", "notHelpfulIrrelevantSources",
    "notHelpfulOpinionSpeculation", "notHelpfulNoteNotNeeded",
]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def iter_tsv(zname):
    with zipfile.ZipFile(BASE + zname) as zf:
        name = zf.namelist()[0]
        with zf.open(name) as fh:
            reader = csv.reader(
                io.TextIOWrapper(fh, encoding="utf-8", errors="replace"), delimiter="\t"
            )
            header = next(reader)
            for row in reader:
                yield header, row


def describe(vals):
    s = sorted(vals)
    if not s:
        return {"n": 0}
    return {
        "n": len(s),
        "mean": round(sum(s) / len(s), 4),
        "p25": s[len(s) // 4],
        "median": s[len(s) // 2],
        "p75": s[3 * len(s) // 4],
    }


def main():
    # 每条注记的评分明细：[HELPFUL数, SOMEWHAT数, NOT_HELPFUL数, 总评分, helpful理由命中...]
    slot_per_reason = 4
    n_slots = 4 + len(HELPFUL_REASON_COLS)
    stats = defaultdict(lambda: [0] * n_slots)
    nh_combos = Counter()
    nh_total = 0
    level_counts = Counter()
    bucket_counts = Counter()

    for shard in range(SHARDS):
        log(f"扫描 ratings-{shard:05d}.zip（{shard + 1}/{SHARDS}）...")
        n_rows = 0
        for header, row in iter_tsv(f"ratings-{shard:05d}.zip"):
            n_rows += 1
            try:
                nid = row[header.index("noteId")]
            except (ValueError, IndexError):
                continue
            level = row[header.index("helpfulnessLevel")]
            if not level:
                continue  # version 1 老格式，没有 level，不用于校准
            level_counts[level] += 1
            bucket_counts[row[header.index("ratingSourceBucketed")]] += 1
            s = stats[nid]
            s[3] += 1
            if level == "HELPFUL":
                s[0] += 1
                for i, col in enumerate(HELPFUL_REASON_COLS):
                    if row[header.index(col)] == "1":
                        s[slot_per_reason + i] += 1
            elif level == "SOMEWHAT_HELPFUL":
                s[1] += 1
            elif level == "NOT_HELPFUL":
                s[2] += 1
                nh_total += 1
                combo = tuple(sorted(c for c in NH_COLS if row[header.index(c)] == "1"))
                if combo:
                    nh_combos[combo] += 1
        log(f"  本片 {n_rows:,} 行；累计覆盖 {len(stats):,} 条注记")

    # S5 评分分布校准：helpful 率与评分数量
    # 用途：① evaluate_note 阈值校准参考；② 提交后闸门（前几条评分低于历史 p25 则考虑重写）
    helpful_rates = []
    ratings_per_note = []
    for s in stats.values():
        decided = s[0] + s[1] + s[2]
        if decided == 0:
            continue
        # SOMEWHAT 半权；与评分器「SOMEWHAT 不进净支持」不同，这里只做分布描述
        helpful_rates.append((s[0] + 0.5 * s[1]) / decided)
        ratings_per_note.append(s[3])
    s5 = {
        "helpful_rate": describe(helpful_rates),
        "ratings_per_note": describe(ratings_per_note),
        "level_counts": dict(level_counts),
        "rating_source_buckets": dict(bucket_counts.most_common(10)),
        "interpretation": (
            "helpful_rate 是历史注记收到的 helpful 比例分布（SOMEWHAT 半权）。"
            "可用来校准 evaluate_note 阈值，以及提交后判断早期评分是否异常低。"
            "注意：这是历史分布，不是 CRH 标签，也不含立场信息。"
        ),
    }

    # S6 NotHelpful 组合指纹：生成后逐条规避高频组合（不依赖终局标签，样本充足）
    s6 = [{"tags": list(c), "count": n} for c, n in nh_combos.most_common(30)]

    # S7 helpful 理由：在 HELPFUL 评分里的命中率（不分组，避免时间错配）
    reason_rates = {}
    helpful_total = level_counts.get("HELPFUL", 0)
    if helpful_total:
        for i, col in enumerate(HELPFUL_REASON_COLS):
            hits = sum(s[slot_per_reason + i] for s in stats.values())
            reason_rates[col] = round(hits / helpful_total, 4)
    s7 = {
        "hit_rate_among_helpful": reason_rates,
        "interpretation": (
            "各 helpful 理由在 HELPFUL 评分中的命中率。命中率高的要素（如 unbiased language、"
            "addresses claim）是历史评分者认可注记的主要原因，writing 层应优先满足。"
        ),
    }

    result = {
        "meta": {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "shards_scanned": SHARDS,
            "notes_with_ratings": len(stats),
            "helpful_ratings": helpful_total,
            "not_helpful_ratings": nh_total,
            "compliance": "statistical aggregation only; no model training",
            "redesign_note": "S5 changed from agree/disagree consensus to rating-distribution calibration; see evidence/s5_redesign.md",
        },
        "S5_rating_calibration": s5,
        "S6_nothelpful_combos": s6,
        "S7_helpful_reasons": s7,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    log(f"写出 {OUT}")
    hr = s5["helpful_rate"]
    log(f"  S5 helpful率 median={hr.get('median')} p25={hr.get('p25')} p75={hr.get('p75')}")
    log(f"  S6 高频 NH 组合 {len(s6)} 个；S7 理由标签 {len(reason_rates)} 个")


if __name__ == "__main__":
    main()
