"""Read-only scan of the eff-axis penalty coefficients (2026-12-07 round 2).

No network, no writes to evidence, no production code change.
Question: does the current DOMAIN_LOW_PENALTY (effective factor 1.0 baked into the
recorded domain_penalty) actually help or hurt High-first ranking? We rescale the
recorded penalty by candidate factors and replay with a PRE-DECLARED gate:

  SHIP only if a factor, on ALL FOUR snapshots:
    (a) same-band High-first wins >= current baseline (16/16 or 10/10), AND
    (b) cross-band all-pairs High-first wins > current baseline, AND
    (c) zero reversals of every pair the current baseline ranks correctly.

Otherwise the honest conclusion is: keep the current factor, no code change.

Proxy limitation: events record the penalty of the SUBMITTED (selected) candidate,
so this tests the ranking key's discrimination on submitted High/Medium notes;
it cannot measure how a different factor would change which of the N drafts is
selected. This is the same proxy used by replay_rank_signals.py.
"""
from __future__ import annotations

import glob
import json
import math
import os
import sys
from collections import Counter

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
ORDER = ("weak", "corr", "broad", "multi")
BAND = 0.1
TARGET = 0.0
FACTORS = (0.0, 0.5, 1.0, 2.0)  # 1.0 == current production behaviour


def load_rows(snap: str, penalty_by_post: dict[str, float]) -> list[dict]:
    with open(os.path.join(ROOT, snap), encoding="utf-8") as fh:
        notes = {n["post_id"]: n for n in json.load(fh)}
    rows = []
    for pid, note in notes.items():
        if note.get("bucket") not in ("High", "Medium"):
            continue
        if pid not in penalty_by_post:
            continue
        text = note.get("text") or ""
        rows.append({
            "pid": pid,
            "b": note["bucket"],
            "raw": penalty_by_post[pid]["raw"],
            "dpen": penalty_by_post[pid]["dpen"],
            "text": text,
            "weak": int(weak_unindependent_sources(text)),
            "corr": correction_signal(text),
            "broad": broad_correction_signal(text),
            "multi": int(multi_external_sources(text)),
        })
    return rows


def load_penalties() -> dict[str, dict]:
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
    by_post_submit: dict[str, dict] = {}
    for e in events:
        if e.get("stage") == "submit" and e.get("decision") == "submitted" and e.get("claim_score") is not None:
            by_post_submit[e["post_id"]] = e
    by_post_gate: dict[str, dict] = {}
    for e in events:
        if e.get("stage") == "gate" and e.get("decision") == "passed" and e.get("claim_score") is not None:
            by_post_gate.setdefault(e["post_id"], e)
    out = {}
    for pid, sub in by_post_submit.items():
        sc = float(sub["claim_score"])
        gate = by_post_gate.get(pid, {})
        if abs(float(gate.get("claim_score", sc)) - sc) > 1e-9:
            gate = {}
        out[pid] = {"raw": sc, "dpen": float(gate.get("domain_penalty") or 0.0)}
    return out


def rank(row: dict, factor: float) -> tuple:
    eff = row["raw"] - row["dpen"] * factor
    sig = {"weak": -row["weak"], "corr": row["corr"],
           "broad": row["broad"], "multi": row["multi"]}
    return (eff >= TARGET, math.floor(eff / BAND)) + tuple(sig[n] for n in ORDER) + (0, 0.0, eff)


def evaluate(rows: list[dict], factor: float) -> dict:
    scored = rows
    same = [(h, m) for h in scored if h["b"] == "High" for m in scored
            if m["b"] == "Medium" and math.floor(h["raw"] / BAND) == math.floor(m["raw"] / BAND)]
    allp = [(h, m) for h in scored if h["b"] == "High" for m in scored if m["b"] == "Medium"]
    return {
        "same": sum(rank(h, factor) > rank(m, factor) for h, m in same),
        "same_n": len(same),
        "all": sum(rank(h, factor) > rank(m, factor) for h, m in allp),
        "all_n": len(allp),
        "pairs": [(h, m) for h, m in allp],
        "factor": factor,
    }


def main() -> int:
    pen = load_penalties()
    data = {name: load_rows(snap, pen) for name, snap in SNAPS.items()}
    print("penalty-join rows per snapshot:", {k: dict(Counter(r["b"] for r in v)) for k, v in data.items()})
    nonzero = {k: sum(1 for r in v if r["dpen"] != 0.0) for k, v in data.items()}
    print("rows with nonzero domain_penalty:", nonzero)

    verdict = {}
    for name, rows in data.items():
        base = evaluate(rows, 1.0)
        print(f"\n--- {name}: baseline factor=1.0 same={base['same']}/{base['same_n']} "
              f"all={base['all']}/{base['all_n']} ---")
        verdict[name] = {}
        for f in FACTORS:
            r = evaluate(rows, f)
            rev = sum(rank(h, 1.0) > rank(m, 1.0) and not rank(h, f) > rank(m, f)
                      for h, m in base["pairs"])
            verdict[name][f] = (r["same"], r["all"], rev)
            print(f"  factor={f}: same={r['same']}/{r['same_n']} all={r['all']}/{r['all_n']} "
                  f"delta_all={r['all'] - base['all']:+d} reversals_vs_base={rev}")

    print("\n=== PRE-DECLARED SHIP TEST ===")
    shippable = []
    for f in FACTORS:
        if f == 1.0:
            continue
        ok = True
        for name in SNAPS:
            b_same, b_all, _ = verdict[name][1.0]
            s_same, s_all, rev = verdict[name][f]
            if not (s_same >= b_same and s_all > b_all and rev == 0):
                ok = False
                break
        print(f"  factor={f}: {'PASS -> candidate' if ok else 'REJECT'}")
        if ok:
            shippable.append(f)
    if shippable:
        print("  SHIPPABLE factors:", shippable)
    else:
        print("  NO factor beats current=1.0 under the pre-declared gate -> keep code unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
