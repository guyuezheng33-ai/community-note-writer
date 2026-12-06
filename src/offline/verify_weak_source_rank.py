"""Independent verification of the 2026-12-07 weak-source tie-break.

Read-only. No network, no submissions, no writes. Run from note-writer/:

    uv run python src/offline/verify_weak_source_rank.py

Pre-declared acceptance (no post-hoc relaxation):
  * On each of the four real snapshots (89/103/104/109), inserting
    ``-weak_source`` after the claim-score band must strictly increase
    same-band High-first wins, must not reduce all-pairs wins, and must
    produce ZERO reversals on both.
  * A weak-source term before the band must be rejected (cross-band damage).

Evidence: WEAK_SOURCE_RANK_DECISION_20261207.md
"""
from __future__ import annotations

import glob
import json
import math
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as orchestrator
from note_writer.text_features import (
    broad_correction_signal,
    correction_signal,
    multi_external_sources,
    weak_unindependent_sources,
)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SNAPSHOTS = [
    ("89", "_analysis_official_notes.json"),
    ("103", "_analysis_official_notes_20261205_103.json"),
    ("104", "_analysis_official_notes_20261206_104.json"),
    ("109", "_analysis_official_notes_20261207_109_normalized.json"),
]


def _events() -> list[dict]:
    out: list[dict] = []
    patterns = [
        os.path.join(ROOT, "_run_*", "data", "ops", "events.jsonl"),
        os.path.join(ROOT, "note-writer", "data", "ops", "events.jsonl"),
    ]
    for pattern in patterns:
        for path in glob.glob(pattern):
            with open(path, encoding="utf-8") as fh:
                out.extend(json.loads(line) for line in fh if line.strip())
    return out


def _rows(snapshot: str, events: list[dict]) -> list[dict]:
    with open(os.path.join(ROOT, snapshot), encoding="utf-8") as fh:
        notes = {n["post_id"]: n for n in json.load(fh)}
    by_post: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        by_post[event.get("post_id")].append(event)

    rows = []
    for post_id, stages in by_post.items():
        if post_id not in notes or notes[post_id]["bucket"] not in ("High", "Medium"):
            continue
        submitted = [e for e in stages if e.get("stage") == "submit"
                     and e.get("decision") == "submitted"
                     and e.get("claim_score") is not None]
        if not submitted:
            continue
        score = float(submitted[-1]["claim_score"])
        text = notes[post_id]["text"]
        gates = [e for e in stages if e.get("stage") == "gate"
                 and e.get("decision") == "passed"
                 and e.get("claim_score") is not None
                 and abs(float(e["claim_score"]) - score) < 1e-9]
        if not gates:
            continue
        gate = gates[-1]
        rows.append({
            "bucket": notes[post_id]["bucket"], "score": score, "text": text,
            "authority": gate.get("source_authority") or 0,
            "domain_prior": gate.get("domain_prior") or 0.0,
            "domain_penalty": gate.get("domain_penalty") or 0.0,
            "internal_penalty": gate.get("internal_only_penalty") or 0.0,
            "corr": correction_signal(text),
            "broad": broad_correction_signal(text),
            "multi": int(multi_external_sources(text)),
            "weak": int(weak_unindependent_sources(text)),
        })
    return rows


def _key(row: dict, position: int | None) -> tuple:
    base = orchestrator.candidate_rank_key(
        score=row["score"], target=0.0, band=0.1, corr=row["corr"],
        authority=row["authority"], domain_prior=row["domain_prior"],
        domain_penalty=row["domain_penalty"],
        internal_only_penalty=row["internal_penalty"],
        broad_corr=row["broad"], multi_external=row["multi"],
    )
    if position is None:
        return base
    variant = list(base)
    variant.insert(position, -row["weak"])
    return tuple(variant)


def _score(rows: list[dict], pairs: list[tuple], position: int | None) -> int:
    return sum(_key(h, position) > _key(m, position) for h, m in pairs)


def main() -> int:
    events = _events()
    ok = True
    print(f"{'snapshot':<10} {'join':>10} {'same-band':>11} {'base':>6} "
          f"{'band+3':>8} {'damage':>8} {'all base':>9} {'all +3':>7} "
          f"{'all damage':>11}")
    for label, snapshot in SNAPSHOTS:
        rows = _rows(snapshot, events)
        same = [(h, m) for h in rows if h["bucket"] == "High"
                for m in rows if m["bucket"] == "Medium"
                and math.floor(h["score"] / 0.1) == math.floor(m["score"] / 0.1)]
        all_pairs = [(h, m) for h in rows if h["bucket"] == "High"
                     for m in rows if m["bucket"] == "Medium"]
        base = _score(rows, same, None)
        band = _score(rows, same, 2)
        band_damage = sum(_key(h, None) > _key(m, None)
                          and not _key(h, 2) > _key(m, 2) for h, m in same)
        all_base = _score(rows, all_pairs, None)
        all_new = _score(rows, all_pairs, 2)
        all_damage = sum(_key(h, None) > _key(m, None)
                         and not _key(h, 2) > _key(m, 2) for h, m in all_pairs)
        before_band = _score(rows, all_pairs, 0)
        passed = (band > base and band_damage == 0
                  and all_new >= all_base and all_damage == 0
                  and before_band < all_base)
        ok = ok and passed
        print(f"{label:<10} {len(rows):>4} {dict(Counter(r['bucket'] for r in rows))!s:<5} "
              f"{len(same):>11} {base:>6} {band:>8} {band_damage:>8} "
              f"{all_base:>9} {all_new:>7} {all_damage:>11}"
              f"  {'PASS' if passed else 'FAIL'} (pre-band={before_band})")
    print(f"VERDICT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
