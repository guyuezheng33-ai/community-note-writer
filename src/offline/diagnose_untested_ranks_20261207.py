"""Read-only diagnosis of ranking dimensions not yet systematically tested (2026-12-07 round 2).

No network, no writes, no code changes beyond this diagnostic tool.
Dimensions:
  A. claim_score primary-axis AUC (High vs Medium, High vs Low, Medium vs Low)
  B. AUC of each tie-break signal (weak / corr / broad / multi)
  C. exhaustive permutation of the four tie-break signals' priority order (4! = 24),
     judged by same-band High-first wins with ZERO reversals across all snapshots
  D. band width sweep (0.05 / 0.1 / 0.15 / 0.2) on the 109 snapshot
  E. the 4 Low notes' feature profile (read-only, no gate change)

The baseline key mirrors production candidate_rank_key with auth/domain terms = 0,
which is exactly how replay_rank_signals.py evaluates tie-break signals.
"""
from __future__ import annotations

import glob
import itertools
import json
import math
import os
import sys
from collections import Counter, defaultdict

ROOT = "D:/桌面/Writing Agents for Community Notes"
sys.path.insert(0, os.path.join(ROOT, "note-writer", "src"))
from note_writer.text_features import (
    broad_correction_signal,
    correction_signal,
    multi_external_sources,
    weak_unindependent_sources,
)

SNAPS = {
    "89": "_analysis_official_notes.json",
    "103": "_analysis_official_notes_20261205_103.json",
    "104": "_analysis_official_notes_20261206_104.json",
    "109": "_analysis_official_notes_20261207_109_normalized.json",
}
CURRENT = ("weak", "corr", "broad", "multi")


def load_events() -> dict[str, list]:
    events = []
    pats = [
        os.path.join(ROOT, "_run_*", "data", "ops", "events.jsonl"),
        os.path.join(ROOT, "note-writer", "data", "ops", "events.jsonl"),
    ]
    for pat in pats:
        for path in glob.glob(pat):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        events.append(json.loads(line))
    by = defaultdict(list)
    for e in events:
        by[e.get("post_id")].append(e)
    return by


def load_rows(snap: str, by: dict[str, list]) -> list[dict]:
    with open(os.path.join(ROOT, snap), encoding="utf-8") as fh:
        notes = {n["post_id"]: n for n in json.load(fh)}
    rows = []
    for pid, es in by.items():
        if pid not in notes:
            continue
        b = notes[pid].get("bucket")
        if b not in ("High", "Medium", "Low"):
            continue
        sub = [e for e in es if e.get("stage") == "submit"
               and e.get("decision") == "submitted" and e.get("claim_score") is not None]
        if not sub:
            continue
        text = notes[pid].get("text") or ""
        rows.append({
            "pid": pid,
            "b": b,
            "score": float(sub[-1]["claim_score"]),
            "text": text,
            "weak": int(weak_unindependent_sources(text)),
            "corr": correction_signal(text),
            "broad": broad_correction_signal(text),
            "multi": int(multi_external_sources(text)),
        })
    return rows


def auc(rows: list[dict], key: str, a: str = "High", b: str = "Medium") -> float:
    hi = [r[key] for r in rows if r["b"] == a]
    lo = [r[key] for r in rows if r["b"] == b]
    if not hi or not lo:
        return float("nan")
    return sum((x > y) + 0.5 * (x == y) for x in hi for y in lo) / (len(hi) * len(lo))


def key_of(row: dict, order: tuple[str, ...], band: float = 0.1) -> tuple:
    eff = row["score"]
    sig = {"weak": -row["weak"], "corr": row["corr"],
           "broad": row["broad"], "multi": row["multi"]}
    return (eff >= 0.0, math.floor(eff / band)) + tuple(sig[n] for n in order) + (0, 0.0, eff)


def pairs_of(rows: list[dict], band: float = 0.1) -> list[tuple]:
    scored = [r for r in rows if r["b"] in ("High", "Medium")]
    return [(h, m) for h in scored if h["b"] == "High" for m in scored
            if m["b"] == "Medium" and math.floor(h["score"] / band) == math.floor(m["score"] / band)]


def main() -> int:
    by = load_events()
    data = {name: load_rows(snap, by) for name, snap in SNAPS.items()}
    rows109 = data["109"]

    print("=== A. claim_score primary-axis AUC (109) ===")
    print("  joined:", dict(Counter(r["b"] for r in rows109)))
    print("  score AUC High>Medium:", round(auc(rows109, "score"), 3))
    print("  score AUC High>Low:", round(auc(rows109, "score", "High", "Low"), 3))
    print("  score AUC Medium>Low:", round(auc(rows109, "score", "Medium", "Low"), 3))

    print("\n=== B. tie-break signal AUC (109, High>Medium) ===")
    for k in ("corr", "broad", "multi", "weak"):
        print(f"  {k}: {auc(rows109, k):.3f}")

    print("\n=== E. Low notes feature profile (109) ===")
    lows = [r for r in rows109 if r["b"] == "Low"]
    print("  count:", len(lows))
    for r in lows:
        print(f"  {r['pid']} score={r['score']} weak={r['weak']} corr={r['corr']} "
              f"broad={r['broad']} multi={r['multi']} | {r['text'][:90]}")

    print("\n=== C. tie-break order exhaustive permutations (band=0.1) ===")
    baseline = {}
    for name, rows in data.items():
        prs = pairs_of(rows)
        baseline[name] = sum(key_of(h, CURRENT) > key_of(m, CURRENT) for h, m in prs)
        print(f"  baseline {name}: {baseline[name]}/{len(prs)} pairs")

    winners = []
    for order in itertools.permutations(["weak", "corr", "broad", "multi"]):
        detail = {}
        all_ok = True
        for name, rows in data.items():
            prs = pairs_of(rows)
            w = sum(key_of(h, order) > key_of(m, order) for h, m in prs)
            rev = sum(key_of(h, CURRENT) > key_of(m, CURRENT)
                      and not key_of(h, order) > key_of(m, order) for h, m in prs)
            detail[name] = (w, rev, len(prs))
            if w < baseline[name] or rev > 0:
                all_ok = False
        if all_ok:
            winners.append((order, detail))
    if winners:
        print("  orders with non-decreasing wins + zero reversal on ALL snapshots:")
        for order, detail in winners:
            print("   ", order, detail)
    else:
        print("  NO order beats the current one across all snapshots with zero reversals.")

    print("\n=== D. band width sweep (109) ===")
    for band in (0.05, 0.1, 0.15, 0.2):
        prs = pairs_of(rows109, band)
        w = sum(key_of(h, CURRENT, band) > key_of(m, CURRENT, band) for h, m in prs)
        print(f"  band={band}: pairs={len(prs)} wins={w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
