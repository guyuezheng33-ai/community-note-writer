"""离线回放：改造一（域先验进入排序）前后 best-of-N 的选择差异。

只读历史 events.jsonl（llm 事件里的 note_text + gate 事件里的 claim_score / 通过与否），
用"旧排序键"与"新排序键"分别在同一组已通过闸门的候选里选一条，对比差异。
不调用任何 API、不重新跑闸门、不提交。

旧键（2026-12-04 HEAD）：
  (score>=target, floor(score/band), correction, authority, S1_domain_prior, score)
  S1_domain_prior = signals.S1_domain_whitelist（前 200 个高 CRH 域）均值，未收录 = -1
新键（main.candidate_rank_key）：
  eff = score - domain_penalty；(eff>=target, floor(eff/band), correction, authority, full_prior, eff)
  domain_penalty = 低先验 URL 占比 × DOMAIN_LOW_PENALTY（默认 1.0），低先验 = 未收录于全量域表 /
  闭环降权域 /（显式打开时）率低于 DOMAIN_LOW_THRESHOLD

自检：旧键的选择必须复现历史上真实提交（submit 事件的 claim_score）的那条候选，
否则回放口径不可信，脚本会打印 reproduce 比例。

运行：
  .venv\\Scripts\\python.exe src\\offline\\replay_domain_prior.py
输出：
  data/tables/replay_domain_prior.json
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import main as main_mod
from note_writer import domain_prior as dprior
from note_writer.gate import URL_RE
from note_writer.signals import domain_rate
from note_writer.text_features import correction_signal

PROJECT = os.path.normpath(os.path.join(HERE, "..", ".."))
ROOT = os.path.normpath(os.path.join(PROJECT, ".."))
OUT = os.path.join(PROJECT, "data", "tables", "replay_domain_prior.json")


def default_event_files() -> list[str]:
    pats = [os.path.join(PROJECT, "data", "ops", "events.jsonl"),
            os.path.join(ROOT, "_run_*", "**", "*.jsonl"),
            os.path.join(ROOT, "_acceptance_*", "**", "*.jsonl")]
    out = []
    for p in pats:
        out.extend(glob.glob(p, recursive=True))
    return sorted({os.path.normpath(p) for p in out})


def old_domain_prior(text: str) -> float:
    rates = [r for r in (domain_rate(u) for u in URL_RE.findall(text or "")) if r is not None]
    return sum(rates) / len(rates) if rates else -1.0


def old_key(score, target, band, corr, authority, prior):
    s = score if score is not None else -1.0
    return (s >= target, math.floor(s / band) if band > 0 else s, corr, authority, prior, s)


def load_groups(paths: list[str]) -> dict:
    groups: dict = defaultdict(lambda: {"llm": [], "gate": {}, "submit": None, "file": None})
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = (e.get("run_id"), e.get("post_id"))
                g = groups[key]
                g["file"] = g["file"] or os.path.relpath(p, ROOT)
                st = e.get("stage")
                if st == "llm" and e.get("decision") == "note" and e.get("note_text"):
                    g["llm"].append((e.get("ts", 0), e["note_text"], e.get("source_authority") or 0))
                elif st == "gate":
                    g["gate"][int(e.get("candidate") or 0)] = e
                elif st == "submit" and e.get("decision") in ("submitted", "dry"):
                    g["submit"] = e
    return groups


def replay(paths: list[str], target: float = -1.5, band: float = 0.1) -> dict:
    cfg = dprior.config()
    groups = load_groups(paths)
    rows, changed, reproduced, checkable = [], [], 0, 0
    unknown_old = unknown_new = 0
    for (run_id, post_id), g in groups.items():
        notes = [t for _, t, _ in sorted(g["llm"], key=lambda x: x[0])]
        cands = []
        for i, text in enumerate(notes):
            ge = g["gate"].get(i)
            if not ge or ge.get("decision") != "passed":
                continue
            score = ge.get("claim_score")
            auth = ge.get("source_authority") or 0
            corr = correction_signal(text)
            ds = dprior.score_note(text, cfg=cfg, tilted=set())
            cands.append({
                "i": i, "text": text, "score": score,
                "old": old_key(score, target, band, corr, auth, old_domain_prior(text)),
                "new": main_mod.candidate_rank_key(score, target, band, corr, auth,
                                                   ds.mean_prior, ds.penalty),
                "low_share": ds.low_share,
                "domains": [f"{u.domain}({u.source})" for u in ds.urls],
            })
        if not cands:
            continue
        o = max(cands, key=lambda c: c["old"])
        n = max(cands, key=lambda c: c["new"])
        sub = g["submit"]
        if sub and sub.get("claim_score") is not None:
            checkable += 1
            if o["score"] is not None and abs(o["score"] - sub["claim_score"]) < 1e-9:
                reproduced += 1
        unknown_old += int(o["low_share"] > 0)
        unknown_new += int(n["low_share"] > 0)
        row = {"run_id": run_id, "post_id": post_id, "file": g["file"], "passed": len(cands),
               "old_i": o["i"], "new_i": n["i"], "changed": o["i"] != n["i"]}
        rows.append(row)
        if row["changed"]:
            changed.append({**row,
                            "old": {"claim": o["score"], "low_share": o["low_share"],
                                    "domains": o["domains"], "text": o["text"][:200]},
                            "new": {"claim": n["score"], "low_share": n["low_share"],
                                    "domains": n["domains"], "text": n["text"][:200]}})
    multi = [r for r in rows if r["passed"] >= 2]
    return {
        "generated_by": "src/offline/replay_domain_prior.py",
        "event_files": [os.path.relpath(p, ROOT) for p in paths],
        "config": {"target": target, "band": band, "low_threshold": cfg.low_threshold,
                   "unknown_prior": cfg.unknown_prior, "low_penalty": cfg.low_penalty,
                   "table_loaded": cfg.table_loaded},
        "posts_with_passed_candidate": len(rows),
        "posts_with_2plus_passed": len(multi),
        "selection_changed": len(changed),
        "old_key_reproduces_history": {"checkable": checkable, "reproduced": reproduced},
        "selected_with_low_domain": {"old": unknown_old, "new": unknown_new},
        "changed": changed,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", nargs="*", default=None)
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()
    paths = args.events or default_event_files()
    res = replay(paths)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=2)
    print(f"event files: {len(paths)}")
    print(f"posts with >=1 passed candidate: {res['posts_with_passed_candidate']} | "
          f">=2 passed: {res['posts_with_2plus_passed']} | selection changed: {res['selection_changed']}")
    r = res["old_key_reproduces_history"]
    print(f"old key reproduces historical submit choice: {r['reproduced']}/{r['checkable']}")
    s = res["selected_with_low_domain"]
    print(f"selected note cites >=1 low-prior (unknown/tilted) domain: old {s['old']} -> new {s['new']}")
    for c in res["changed"]:
        print(f"- {c['post_id']} ({c['file']}): cand {c['old_i']} -> {c['new_i']}")
        print(f"    old claim={c['old']['claim']:.3f} low_share={c['old']['low_share']:.2f} {c['old']['domains']}")
        print(f"    new claim={c['new']['claim']:.3f} low_share={c['new']['low_share']:.2f} {c['new']['domains']}")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
