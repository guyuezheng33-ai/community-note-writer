"""Print the lowest/highest claim_score notes from LIVE receipts (diagnostic only).

Purpose: make the quality ceiling concrete and inspectable. Shows that high
scores come from fact-check/authoritative sources with a clear true/false
verdict on the post's CENTRAL claim, while low scores are nitpicks of edge
details from fringe sources -- not a sorting or gate problem.

Read-only: joins llm note_text -> gate claim_score -> submit event, using the
same (run_id, post_id) key. No gate/threshold/ranking behaviour is changed.

Usage:
    .venv/Scripts/python.exe src/offline/score_extremes.py [--n 12] [--model qwen3.8-27b]
"""
import argparse
import collections
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))


def load(path: str, model: str | None) -> list[tuple[float, str]]:
    events = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                events.append(json.loads(line))
    if model:
        events = [e for e in events if e.get("model") == model]

    texts: dict[tuple, str] = {}
    for e in events:
        if e.get("stage") == "llm" and e.get("decision") == "note":
            texts[(e["run_id"], e["post_id"], e.get("candidate"))] = e.get("note_text", "")

    submitted: dict[tuple, float] = {}
    for e in events:
        if (e.get("stage") == "submit" and e.get("decision") == "submitted"
                and isinstance(e.get("claim_score"), (int, float))):
            submitted[(e["run_id"], e["post_id"])] = e["claim_score"]

    gate_by_post: dict[tuple, list] = collections.defaultdict(list)
    for e in events:
        if (e.get("stage") == "gate" and str(e.get("decision", "")).startswith("passed")
                and isinstance(e.get("claim_score"), (int, float))):
            gate_by_post[(e["run_id"], e["post_id"])].append(e)

    rows: list[tuple[float, str]] = []
    for key, score in submitted.items():
        cands = gate_by_post.get(key, [])
        if not cands:
            continue
        match = min(cands, key=lambda c: abs(c["claim_score"] - score))
        text = texts.get((key[0], key[1], match.get("candidate")), "")
        if text:
            rows.append((score, text))
    rows.sort(key=lambda r: r[0])
    return rows


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    default_events = os.path.join(ROOT, "data", "ops", "events.jsonl")
    p.add_argument("--events", default=default_events)
    p.add_argument("--model", default="qwen3.8-27b")
    p.add_argument("--n", type=int, default=12)
    args = p.parse_args()

    rows = load(args.events, args.model or None)
    print(f"submitted notes with text+score: {len(rows)}")
    print(f"\n=== LOWEST {args.n} ===")
    for score, text in rows[:args.n]:
        print(f"[{score:+.2f}] {text[:240].replace(chr(10), ' ')}")
    print(f"\n=== HIGHEST {min(args.n, 6)} ===")
    for score, text in rows[-min(args.n, 6):]:
        print(f"[{score:+.2f}] {text[:240].replace(chr(10), ' ')}")


if __name__ == "__main__":
    main()
