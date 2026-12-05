"""离线构建全量来源域先验表（改造一，2026-12-05）。

输入（官方公开数据，项目根目录）：
  notes-00000.zip ... notes-00004.zip   noteId / classification / summary
  noteStatusHistory-00000.zip           noteId / currentStatus / mostRecentNonNMRStatus

口径：
  * 只统计 M 类（MISINFORMED_OR_POTENTIALLY_MISLEADING）且在 noteStatusHistory 里有状态的 note
    —— 只有 M 类能 CRH，NM 类混进来会把所有域的 CRH 率一起拉低。
  * CRH 标签 = mostRecentNonNMRStatus == CURRENTLY_RATED_HELPFUL（与 build_signals.py 同口径）。
  * 一条 note 内同一域只计一次。
  * 平滑：(crh + 2) / (n + 4)，与旧 S1 一致；只保留 n >= MIN_N（默认 20）的域，**不截前 200**。
  * meta：global_rate（有 URL 的 M 类 note 整体 CRH 率）作为默认低先验阈值，
    p10 作为未收录域的默认先验。两者都可在运行期用 env 覆盖。

输出：
  data/tables/domain_prior_full.csv        domain,n,crh,smoothed_rate（按 n 降序）
  data/tables/domain_prior_full.meta.json  输入指纹、计数、阈值

纯统计聚合，不训练模型，不联网。运行：
  .venv\\Scripts\\python.exe src\\offline\\build_domain_prior.py
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from note_writer.domain_prior import normalize_domain
from offline.ingest import iter_tsv

csv.field_size_limit(10**7)

M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
CRH = "CURRENTLY_RATED_HELPFUL"
URL_RE = re.compile(r"https?://[^\s\]\)>\"']+", re.IGNORECASE)

PROJECT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_ROOT = os.path.normpath(os.path.join(PROJECT, ".."))
OUT_CSV = os.path.join(PROJECT, "data", "tables", "domain_prior_full.csv")
OUT_META = os.path.join(PROJECT, "data", "tables", "domain_prior_full.meta.json")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _col(header: list, name: str) -> int:
    return header.index(name)


def build(data_root: str, min_n: int = 20) -> tuple[list[dict], dict]:
    nsh_zip = os.path.join(data_root, "noteStatusHistory-00000.zip")
    note_zips = sorted(
        os.path.join(data_root, f) for f in os.listdir(data_root)
        if re.fullmatch(r"notes-\d{5}\.zip", f)
    )
    if not os.path.isfile(nsh_zip) or not note_zips:
        raise SystemExit(f"missing input zips under {data_root}")

    log(f"pass 1/2 {os.path.basename(nsh_zip)}")
    status: dict[str, bool] = {}
    idx_id = idx_st = None
    for header, row in iter_tsv(nsh_zip):
        if idx_id is None:
            idx_id, idx_st = _col(header, "noteId"), _col(header, "mostRecentNonNMRStatus")
        try:
            status[row[idx_id]] = row[idx_st] == CRH
        except IndexError:
            continue
    log(f"  statuses: {len(status):,}")

    dom_all: Counter = Counter()
    dom_crh: Counter = Counter()
    m_with_url = m_with_url_crh = m_total = 0
    for z in note_zips:
        log(f"pass 2/2 {os.path.basename(z)}")
        idx = None
        for header, row in iter_tsv(z):
            if idx is None:
                idx = (_col(header, "noteId"), _col(header, "classification"), _col(header, "summary"))
            try:
                nid, cls, summary = row[idx[0]], row[idx[1]], row[idx[2]]
            except IndexError:
                continue
            if cls != M or nid not in status:
                continue
            m_total += 1
            doms = {d for d in (normalize_domain(u) for u in URL_RE.findall(summary)) if d}
            if not doms:
                continue
            is_crh = status[nid]
            m_with_url += 1
            m_with_url_crh += int(is_crh)
            for d in doms:
                dom_all[d] += 1
                if is_crh:
                    dom_crh[d] += 1

    rows = []
    for d, n in dom_all.items():
        if n < min_n:
            continue
        c = dom_crh[d]
        rows.append({"domain": d, "n": n, "crh": c, "smoothed_rate": round((c + 2) / (n + 4), 4)})
    rows.sort(key=lambda r: (-r["n"], r["domain"]))
    rates = sorted(r["smoothed_rate"] for r in rows)

    def q(p: float) -> float:
        return rates[int(p * (len(rates) - 1))] if rates else 0.0

    global_rate = m_with_url_crh / m_with_url if m_with_url else 0.0
    meta = {
        "generated_by": "src/offline/build_domain_prior.py",
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "inputs": [os.path.basename(nsh_zip)] + [os.path.basename(z) for z in note_zips],
        "min_n": min_n,
        "m_notes_with_status": m_total,
        "m_notes_with_url": m_with_url,
        "m_notes_with_url_crh": m_with_url_crh,
        "global_rate": round(global_rate, 4),
        "domains_total_seen": len(dom_all),
        "domains_kept": len(rows),
        "p10": round(q(0.10), 4),
        "p25": round(q(0.25), 4),
        "p50": round(q(0.50), 4),
        "p75": round(q(0.75), 4),
        "p90": round(q(0.90), 4),
        # 默认低先验阈值 = 0（按 CRH 率判"低"默认关闭）。2026-12-05 首次全量构建的证据：
        # n>=2000 的大域里 CRH 率最低的是 pewresearch / merriam-webster / pbs / un.org /
        # state.gov / congress.gov（0.07~0.10），而 gov.uk 0.125、apnews 0.130、bbc 0.140
        # 也低于全局 0.149 —— 域 CRH 率主要反映"这个域常被用在什么话题上"（政治话题 CRH 难），
        # 不是来源质量。用它判"低域"会误伤权威来源。真正可区分的是"是否被 CN 社区作为来源
        # 用过 >=MIN_N 次"：未收录域（12-04 的 trustamai / antigravityban / diplomacyandlaw）
        # 由 domain_prior.py 按 UNKNOWN 处理。运营方如需按率降权，用 DOMAIN_LOW_THRESHOLD 显式打开。
        "low_threshold": 0.0,
        "low_threshold_rationale": "per-domain CRH rate is topic-confounded; see lowest_large_n",
        "lowest_large_n": [
            {"domain": r["domain"], "n": r["n"], "smoothed_rate": r["smoothed_rate"]}
            for r in sorted((r for r in rows if r["n"] >= 2000), key=lambda r: r["smoothed_rate"])[:15]
        ],
        "note": "historical public-data aggregate; NOT a measurement of this writer's CRH",
    }
    return rows, meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default=DATA_ROOT)
    ap.add_argument("--min-n", type=int, default=20)
    ap.add_argument("--out-csv", default=OUT_CSV)
    ap.add_argument("--out-meta", default=OUT_META)
    args = ap.parse_args()
    rows, meta = build(args.data_root, args.min_n)
    os.makedirs(os.path.dirname(args.out_csv), exist_ok=True)
    with open(args.out_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["domain", "n", "crh", "smoothed_rate"])
        w.writeheader()
        w.writerows(rows)
    with open(args.out_meta, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    log(f"wrote {args.out_csv} ({len(rows)} domains) and {args.out_meta}")
    log(json.dumps({k: meta[k] for k in ("global_rate", "p10", "p50", "p90", "domains_kept")}))


if __name__ == "__main__":
    main()
