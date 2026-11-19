"""L0 数据层：从公开的 Community Notes 数据派生信号。

合规说明（WSDM Cup 2027 规则）：
  允许 "generating content embeddings, in-context examples and developing or
  evaluating prompts"；禁止 "train or fine-tune any frontier or foundation model"。
  本脚本只做统计聚合，产出 tabular 统计量与 few-shot 候选，不训练神经网络。

输入：D:/桌面/Writing Agents for Community Notes/*.zip（真实表头，非文档表头）
输出：data/signals.json —— 供 L1 选贴层 / L3 写作层 / L4 决策层使用

注意：所有字段从真实 TSV 表头读取，见 _design/evidence/verified-facts.md
"""
import csv
import io
import json
import os
import re
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone

csv.field_size_limit(10**7)

BASE = "D:/桌面/Writing Agents for Community Notes/"
OUT = os.path.join(os.path.dirname(__file__), "..", "..", "data", "signals.json")

M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
NM = "NOT_MISLEADING"
CRH = "CURRENTLY_RATED_HELPFUL"

URL_RE = re.compile(r"https?://[^\s\]\)>\"']+", re.I)
DOMAIN_RE = re.compile(r"^(?:https?://)?(?:www\.)?([^/:?#]+)", re.I)

# 已确认的误导标签字段（真实表头）
MISLEADING_TAG_COLS = [
    "misleadingFactualError", "misleadingManipulatedMedia",
    "misleadingOutdatedInformation", "misleadingMissingImportantContext",
    "misleadingUnverifiedClaimAsFact", "misleadingSatire", "misleadingOther",
]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def iter_tsv(zname):
    with zipfile.ZipFile(BASE + zname) as zf:
        name = zf.namelist()[0]
        with zf.open(name) as fh:
            reader = csv.reader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"), delimiter="\t")
            header = next(reader)
            for row in reader:
                yield header, row


def domain(url):
    m = DOMAIN_RE.match(url)
    return m.group(1).lower().rstrip(".,;:!?") if m else None


def normalize_url(url):
    """规范化协议头为小写，剔除 HTML 转义尾巴。历史数据里有 'Https://' 这类写法。"""
    if not url:
        return url
    return re.sub(r"^https?://", lambda m: m.group(0).lower(), url, flags=re.I).replace("&amp;", "&")


def main():
    # ---------- Pass 1: notes -> {noteId: (text, tags, classification)} ----------
    log("Pass 1/3 读取 notes-00000.tsv（3.25M 行）...")
    note_text = {}
    note_tags = {}
    note_cls = {}
    note_time = {}
    note_media = {}
    for header, row in iter_tsv("notes-00000.zip"):
        try:
            nid = row[header.index("noteId")]
            summary = row[header.index("summary")]
        except (ValueError, IndexError):
            continue
        note_text[nid] = summary
        note_cls[nid] = row[header.index("classification")]
        tags = []
        for col in MISLEADING_TAG_COLS:
            if col in header and row[header.index(col)] == "1":
                tags.append(col)
        note_tags[nid] = tags
        note_time[nid] = row[header.index("createdAtMillis")]
        note_media[nid] = row[header.index("isMediaNote")] == "1"
    log(f"  载入 {len(note_text):,} 条注记")

    # ---------- Pass 2: nsh -> CRH 标签 ----------
    log("Pass 2/3 读取 noteStatusHistory-00000.tsv（3.54M 行）...")
    note_crh = {}
    for header, row in iter_tsv("noteStatusHistory-00000.zip"):
        try:
            nid = row[header.index("noteId")]
            st = row[header.index("mostRecentNonNMRStatus")]
        except (ValueError, IndexError):
            continue
        # 当前规则下只有 M 类注记能 CRH；用 mostRecent 状态作为标签
        note_crh[nid] = st == CRH and note_cls.get(nid) == M
    crh_count = sum(1 for v in note_crh.values() if v)
    log(f"  CRH(M类) 注记 {crh_count:,} / 有状态 {len(note_crh):,}")

    # ---------- Pass 3: 聚合信号 ----------
    log("Pass 3/3 聚合派生信号...")
    # S1 来源域名白名单：CRH vs 非CRH 的域名出现比
    dom_crh = Counter()
    dom_all = Counter()
    for nid, text in note_text.items():
        if nid not in note_crh:
            continue
        urls = URL_RE.findall(text)
        # 只统计有 URL 的注记，避免"长度/写法"混淆域名信号
        seen = set()
        for u in urls:
            d = domain(u)
            if d:
                seen.add(d)
        for d in seen:
            dom_all[d] += 1
            if note_crh[nid]:
                dom_crh[d] += 1

    # 只保留样本量足够的域名（>=20 次出现），算 CRH 率并做平滑
    domain_stats = {}
    for d, n in dom_all.items():
        if n < 20:
            continue
        c = dom_crh[d]
        # Wilson-ish 平滑：(c+2)/(n+4)
        rate = (c + 2) / (n + 4)
        domain_stats[d] = {"n": n, "crh": c, "smoothed_rate": round(rate, 4)}

    # S2 话题先验：按误导标签组合统计 CRH 率
    tag_stats = defaultdict(lambda: [0, 0])  # tagset -> [crh, total]
    for nid, tags in note_tags.items():
        if nid not in note_crh or not tags:
            continue
        key = "|".join(sorted(tags))
        tag_stats[key][1] += 1
        if note_crh[nid]:
            tag_stats[key][0] += 1

    topic_priors = {}
    for key, (c, n) in tag_stats.items():
        if n < 50:
            continue
        topic_priors[key] = {"crh": c, "total": n, "rate": round(c / n, 4)}

    # S3 写法特征：CRH vs 非CRH 的长度、URL数、hedge 词
    HEDGE = re.compile(r"\b(appears?|seems?|suggests?|may|might|could|reportedly|allegedly|according to)\b", re.I)
    style = {"crh": defaultdict(list), "non_crh": defaultdict(list)}
    for nid, text in note_text.items():
        if nid not in note_crh:
            continue
        bucket = "crh" if note_crh[nid] else "non_crh"
        urls = URL_RE.findall(text)
        clean = URL_RE.sub("", text)
        style[bucket]["len"].append(len(clean.strip()))
        style[bucket]["url_count"].append(len(urls))
        style[bucket]["hedge"].append(1 if HEDGE.search(clean) else 0)

    def describe(vals):
        if not vals:
            return {}
        s = sorted(vals)
        return {
            "n": len(s),
            "mean": round(sum(s) / len(s), 2),
            "p25": s[len(s) // 4],
            "median": s[len(s) // 2],
            "p75": s[3 * len(s) // 4],
        }

    style_stats = {k: {m: describe(v[m]) for m in v} for k, v in style.items()}

    # S4 few-shot 候选：高置信 CRH 注记，按话题分桶，供 L3 写作层检索
    fewshot = defaultdict(list)
    for nid, text in note_text.items():
        if not note_crh.get(nid) or note_cls.get(nid) != M:
            continue
        tags = note_tags[nid]
        if not tags:
            continue
        clean = URL_RE.sub("", text).strip()
        if not (60 <= len(clean) <= 260):
            continue
        if URL_RE.search(text) is None:
            continue
        key = "|".join(sorted(tags))
        if len(fewshot[key]) < 12:
            fewshot[key].append({
                "note_id": nid,
                "text": clean[:300],
                "tags": tags,
                "urls": [normalize_url(u) for u in URL_RE.findall(text)[:3]],
            })

    result = {
        "meta": {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "source": "public Community Notes dataset",
            "note_count": len(note_text),
            "crh_m_count": crh_count,
            "compliance": "statistical aggregation only; no foundation model training",
            "header_note": "uses REAL tsv headers (noteAuthorParticipantId etc.), not docx headers",
        },
        "S1_domain_whitelist": dict(sorted(domain_stats.items(), key=lambda kv: -kv[1]["smoothed_rate"])[:200]),
        "S2_topic_priors": dict(sorted(topic_priors.items(), key=lambda kv: -kv[1]["rate"])),
        "S3_style_stats": style_stats,
        "S4_fewshot": dict(fewshot),
    }

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    log(f"写出 {OUT}")
    log(f"  域名信号 {len(domain_stats)} 个；话题先验 {len(topic_priors)} 个；few-shot 桶 {len(fewshot)} 个")


if __name__ == "__main__":
    main()
