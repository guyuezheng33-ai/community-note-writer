"""离线：按 note 话题统计 CRH / CRNH 结局（官方公开数据，2026-12-16）。

问题：计分期我方 note 约一半落在体育 / 娱乐 / 游戏帖上，榜上 median intercept 0.0154
（61 队里只有 1 队更低）。这些话题是不是本来就难拿 CRH、更容易 CRNH？

口径：
  * 输入 notes-0000[0-4].zip（summary / classification / createdAtMillis）+
    noteStatusHistory-00000.zip（mostRecentNonNMRStatus）。只统计 M 类 note。
  * 时间窗：createdAtMillis >= --since（默认 2025-01-01，贴近当前评分人群）。
  * 话题 = note 正文关键词（词边界、小写）。note 正文描述的就是帖子主题，可作帖子话题代理。
    一条 note 可命中多个话题；未命中记 other。关键词表写死在 TOPICS，可复核。
  * 结局：CRH = mostRecentNonNMRStatus == CURRENTLY_RATED_HELPFUL；
          CRNH = == CURRENTLY_RATED_NOT_HELPFUL；decided = 两者之一。
纯统计聚合，不训练模型，不联网。输出 data/tables/topic_outcomes.json。

运行：.venv\\Scripts\\python.exe src\\offline\\topic_outcomes.py
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from offline.ingest import iter_tsv

csv.field_size_limit(10**7)

M = "MISINFORMED_OR_POTENTIALLY_MISLEADING"
CRH = "CURRENTLY_RATED_HELPFUL"
CRNH = "CURRENTLY_RATED_NOT_HELPFUL"
PROJECT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_ROOT = os.path.normpath(os.path.join(PROJECT, ".."))
OUT = os.path.join(PROJECT, "data", "tables", "topic_outcomes.json")

TOPICS: dict[str, tuple[str, ...]] = {
    "sports": (
        r"nfl", r"nba", r"mlb", r"nhl", r"fifa", r"uefa", r"premier league", r"champions league",
        r"la liga", r"serie a", r"bundesliga", r"super bowl", r"touchdowns?", r"quarterbacks?",
        r"playoffs?", r"world cup", r"olympics?", r"goalkeepers?", r"strikers?", r"midfielders?",
        r"referees?", r"ufc", r"boxing", r"boxers?", r"heavyweight", r"formula 1", r"grand prix",
        r"cricket", r"ipl", r"wimbledon", r"grand slam", r"nascar", r"wwe",
    ),
    "entertainment": (
        r"movies?", r"films?", r"box office", r"netflix", r"hbo", r"disney", r"marvel",
        r"actors?", r"actress(?:es)?", r"singers?", r"rappers?", r"albums?", r"music videos?",
        r"grammys?", r"oscars?", r"emmys?", r"celebrit(?:y|ies)", r"hollywood", r"k-?pop", r"anime",
        r"tv (?:series|show)s?", r"season finale", r"trailers?", r"box-office",
    ),
    "gaming": (
        r"video ?games?", r"gta", r"playstation", r"ps5", r"xbox", r"nintendo", r"switch 2",
        r"fortnite", r"minecraft", r"game awards", r"steam",
    ),
    "politics": (
        r"elections?", r"senators?", r"congress(?:man|woman)?", r"parliament", r"prime minister",
        r"democrats?", r"republicans?", r"trump", r"biden", r"harris", r"campaign", r"ballots?",
        r"governor", r"white house", r"legislation", r"supreme court",
    ),
    "health": (
        r"vaccines?", r"covid", r"cancer", r"fda", r"cdc", r"diseases?", r"medical", r"doctors?",
        r"drugs?", r"health", r"measles", r"autism", r"ivermectin",
    ),
    "conflict": (
        r"ukraine", r"russia", r"israel", r"gaza", r"hamas", r"iran", r"missiles?", r"military",
        r"troops", r"war",
    ),
    "scam_finance": (
        r"scams?", r"crypto(?:currency)?", r"bitcoin", r"giveaways?", r"phishing", r"fraud",
        r"investment", r"stocks?",
    ),
}
_COMPILED = {k: re.compile(r"\b(?:" + "|".join(v) + r")\b", re.IGNORECASE) for k, v in TOPICS.items()}
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def topics_of(text: str) -> list[str]:
    clean = URL_RE.sub(" ", text or "")
    hits = [k for k, rx in _COMPILED.items() if rx.search(clean)]
    return hits or ["other"]


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(data_root: str, since_ms: int) -> dict:
    nsh_zip = os.path.join(data_root, "noteStatusHistory-00000.zip")
    note_zips = sorted(os.path.join(data_root, f) for f in os.listdir(data_root)
                       if re.fullmatch(r"notes-\d{5}\.zip", f))
    log("pass 1/2 statuses")
    status: dict[str, str] = {}
    idx = None
    for header, row in iter_tsv(nsh_zip):
        if idx is None:
            idx = (header.index("noteId"), header.index("mostRecentNonNMRStatus"))
        try:
            status[row[idx[0]]] = row[idx[1]]
        except IndexError:
            continue
    acc = defaultdict(lambda: {"n": 0, "crh": 0, "crnh": 0})
    for z in note_zips:
        log(f"pass 2/2 {os.path.basename(z)}")
        idx = None
        for header, row in iter_tsv(z):
            if idx is None:
                idx = (header.index("noteId"), header.index("classification"), header.index("summary"),
                       header.index("createdAtMillis"))
            try:
                nid, cls, summary, created = row[idx[0]], row[idx[1]], row[idx[2]], int(row[idx[3]])
            except (IndexError, ValueError):
                continue
            if cls != M or created < since_ms or nid not in status:
                continue
            st = status[nid]
            for t in topics_of(summary):
                a = acc[t]
                a["n"] += 1
                a["crh"] += int(st == CRH)
                a["crnh"] += int(st == CRNH)
    out = {}
    for t, a in sorted(acc.items(), key=lambda kv: -kv[1]["n"]):
        dec = a["crh"] + a["crnh"]
        out[t] = {**a, "decided": dec,
                  "crh_rate": round(a["crh"] / a["n"], 4) if a["n"] else None,
                  "crnh_rate": round(a["crnh"] / a["n"], 4) if a["n"] else None,
                  "crh_given_decided": round(a["crh"] / dec, 4) if dec else None}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default=DATA_ROOT)
    ap.add_argument("--since", default="2025-01-01")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()
    since_ms = int(datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000)
    res = run(args.data_root, since_ms)
    payload = {"generated_by": "src/offline/topic_outcomes.py", "since": args.since,
               "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "definition": "M-class notes; topic from note-text keywords; status=mostRecentNonNMRStatus",
               "topics": res, "keywords": {k: list(v) for k, v in TOPICS.items()}}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    for t, a in res.items():
        print(f"{t:<14} n={a['n']:>8} CRH {a['crh_rate']:.4f}  CRNH {a['crnh_rate']:.4f}  "
              f"CRH|decided {a['crh_given_decided']}")
    log(f"wrote {args.out}")


if __name__ == "__main__":
    main()
