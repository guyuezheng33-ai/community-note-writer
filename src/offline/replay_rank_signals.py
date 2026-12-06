"""Replay the 2026-12-05 tie-break refinement on real scored submissions.

Inputs (read-only, no network):
  * ../_analysis_official_notes.json — 89 official test-mode notes with
    ClaimOpinion bucket and verbatim note text. Set NOTES_JSON to replay a
    different read-only snapshot without altering the default evidence path.
  * ../_run_*/data/ops/events.jsonl and data/ops/events.jsonl — claim_score
    returned by POST /2/evaluate_note at submission time.

Acceptance (pre-declared, no post-hoc relaxation):
  1. joined High+Medium submissions >= 60
  2. same-claim-band High/Medium pairs >= 8
  3. broad-correction AUC >= base-correction AUC on the join
  4. new tie-break wins >= original wins, with ZERO reversals of pairs the
     original key already ranked correctly

This replay tests tie-break signals only. It does not touch gate, quota,
claim_score, provider, or submission counts, and it never writes files.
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


def _load() -> list[dict]:
    notes_path = os.environ.get("NOTES_JSON") or os.path.join(ROOT, "_analysis_official_notes.json")
    with open(notes_path, encoding="utf-8") as fh:
        notes = {r["post_id"]: r for r in json.load(fh)}

    events: list[dict] = []
    patterns = [
        os.path.join(ROOT, "_run_*", "data", "ops", "events.jsonl"),
        os.path.join(ROOT, "note-writer", "data", "ops", "events.jsonl"),
    ]
    for pattern in patterns:
        for path in glob.glob(pattern):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        events.append(json.loads(line))

    by_post: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for event in events:
        by_post[event.get("post_id")][event.get("stage")].append(event)

    rows = []
    for post_id, stages in by_post.items():
        if post_id not in notes:
            continue
        submitted = [e for e in stages["submit"] if e.get("decision") == "submitted"]
        if not submitted or submitted[-1].get("claim_score") is None:
            continue
        note = notes[post_id]
        text = note["text"]
        rows.append({
            "post_id": post_id,
            "bucket": note["bucket"],
            "text": text,
            "score": float(submitted[-1]["claim_score"]),
            "base": correction_signal(text),
            "broad": broad_correction_signal(text),
            "multi": int(multi_external_sources(text)),
            "weak": int(weak_unindependent_sources(text)),
        })
    return rows


def _auc(rows: list[dict], key: str) -> float:
    hi = [r[key] for r in rows if r["bucket"] == "High"]
    me = [r[key] for r in rows if r["bucket"] == "Medium"]
    if not hi or not me:
        return float("nan")
    return sum((x > y) + 0.5 * (x == y) for x in hi for y in me) / (len(hi) * len(me))


def _key(row: dict, refined: bool) -> tuple:
    return orchestrator.candidate_rank_key(
        score=row["score"], target=0.0, band=0.1,
        corr=row["base"], authority=0, domain_prior=0.0, domain_penalty=0.0,
        broad_corr=row["broad"] if refined else 0,
        multi_external=row["multi"] if refined else 0,
        weak_source=row["weak"] if refined else 0,
    )


def main() -> int:
    rows = _load()
    scored = [r for r in rows if r["bucket"] in ("High", "Medium")]
    pairs = [
        (h, m) for h in scored if h["bucket"] == "High"
        for m in scored if m["bucket"] == "Medium"
        and math.floor(h["score"] / 0.1) == math.floor(m["score"] / 0.1)
    ]
    old_wins = sum(_key(h, False) > _key(m, False) for h, m in pairs)
    new_wins = sum(_key(h, True) > _key(m, True) for h, m in pairs)
    reversals = sum(
        _key(h, False) > _key(m, False) and not _key(h, True) > _key(m, True)
        for h, m in pairs
    )
    base_auc, broad_auc = _auc(scored, "base"), _auc(scored, "broad")
    print(f"joined scored submissions: {len(scored)} "
          f"({dict(Counter(r['bucket'] for r in rows))})")
    print(f"same-band High/Medium pairs: {len(pairs)}")
    print(f"correction AUC: base={base_auc:.3f} broad={broad_auc:.3f}")
    print(f"High-first within band: original={old_wins}/{len(pairs)} "
          f"refined={new_wins}/{len(pairs)} reversals={reversals}")
    checks = [
        ("joined >= 60", len(scored) >= 60),
        ("pairs >= 8", len(pairs) >= 8),
        ("broad AUC >= base AUC", broad_auc >= base_auc),
        ("refined wins >= original wins", new_wins >= old_wins),
        ("zero reversals", reversals == 0),
    ]
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    verdict = "PASS" if all(ok for _, ok in checks) else "FAIL"
    print(f"VERDICT: {verdict}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
