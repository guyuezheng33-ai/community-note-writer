"""Measure the marginal value of best-of-N depth on real gate candidates.

Read-only diagnostic. Answers one question with LIVE data, not inference:

    Does adding the 2nd / 3rd / ... candidate actually raise the per-post
    best claim_score, or has the marginal gain already hit zero?

Two views are reported so a small sample cannot flip the verdict:

* fixed subset  - only posts that have ALL k candidates scored, so the
                  max(first_k) curve is computed on the SAME posts at each k.
* marginal hits - how often candidate i beats the best of all earlier ones.

The verdict is deliberately conservative: "more depth helps" is only
returned when the fixed-subset curve is still rising AND candidate 3 improves
the best of candidates 1-2 in a majority of groups. Otherwise the script
prints "no evidence to raise N" -- it never argues from a single subset.

Usage:
    .venv/Scripts/python.exe src/offline/best_of_n_marginal.py
    .venv/Scripts/python.exe src/offline/best_of_n_marginal.py --events path.jsonl
"""
import argparse
import collections
import json
import os
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from note_writer.gate import claim_hard_floor

MAJORITY = 0.5


def load_candidates(path: str, model: str | None) -> dict[tuple, dict]:
    """Return {(run_id, post_id): {candidate_idx: claim_score}} for passed notes."""
    groups: dict[tuple, dict] = collections.defaultdict(dict)
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            event = json.loads(line)
            if model and event.get("model") != model:
                continue
            if event.get("stage") != "gate":
                continue
            if not str(event.get("decision", "")).startswith("passed"):
                continue
            score = event.get("claim_score")
            if not isinstance(score, (int, float)):
                continue
            groups[(event["run_id"], event["post_id"])][event.get("candidate")] = score
    return groups


def analyze(groups: dict[tuple, dict]) -> dict:
    floor = claim_hard_floor()
    max_depth = max((len(v) for v in groups.values()), default=0)
    if max_depth == 0:
        return {"verdict": "no_data", "groups": 0}

    # fixed subset: posts that have candidates 0..k-1 all scored.
    curve = []
    for k in range(1, max_depth + 1):
        subset = [v for v in groups.values() if all(i in v for i in range(k))]
        if not subset:
            continue
        bests = [max(v[i] for i in range(k)) for v in subset]
        curve.append({
            "k": k,
            "n_posts": len(subset),
            "mean_best": round(statistics.mean(bests), 4),
            "median_best": round(statistics.median(bests), 4),
            "above_zero": sum(1 for s in bests if s >= 0),
            "above_floor": sum(1 for s in bests if s >= floor),
            "share_above_zero": round(sum(1 for s in bests if s >= 0) / len(bests), 4),
        })

    # marginal hits: candidate i beats best of all earlier candidates.
    marginal = []
    for i in range(1, max_depth):
        eligible = [v for v in groups.values() if all(j in v for j in range(i + 1))]
        if not eligible:
            continue
        hits = sum(1 for v in eligible if v[i] > max(v[j] for j in range(i)))
        marginal.append({
            "candidate": i,
            "n_posts": len(eligible),
            "improves_best": hits,
            "share": round(hits / len(eligible), 4),
        })

    rising = (
        len(curve) >= 2
        and all(curve[j]["mean_best"] > curve[j - 1]["mean_best"] for j in range(1, len(curve)))
    )
    third = next((m for m in marginal if m["candidate"] == 2), None)
    third_helps = bool(third and third["share"] >= MAJORITY)
    if rising and third_helps:
        verdict = "more_depth_warrants_controlled_test"
    else:
        verdict = "no_evidence_to_raise_N"

    return {
        "verdict": verdict,
        "groups": len(groups),
        "hard_floor": floor,
        "curve": curve,
        "marginal": marginal,
        "note": (
            "Correlation on LIVE gate candidates, not CRH. A positive verdict "
            "only justifies a controlled experiment, never an unconditional N change."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", default=os.path.join(ROOT, "data", "ops", "events.jsonl"))
    parser.add_argument("--model", default="qwen3.8-27b",
                        help="Filter to one model; empty string means all models.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    groups = load_candidates(args.events, args.model or None)
    result = analyze(groups)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print(f"posts with >=1 passed candidate: {result['groups']}  hard_floor={result['hard_floor']}")
    print("fixed-subset max(first k) curve:")
    for row in result["curve"]:
        print(
            f"  k={row['k']} n={row['n_posts']:3d} mean={row['mean_best']:+.3f} "
            f"median={row['median_best']:+.3f} >=0 {row['above_zero']}/{row['n_posts']} "
            f"({row['share_above_zero']:.0%})"
        )
    print("marginal hits (candidate i beats best of all earlier):")
    for row in result["marginal"]:
        print(f"  cand#{row['candidate'] + 1}: {row['improves_best']}/{row['n_posts']} ({row['share']:.0%})")
    print(f"VERDICT: {result['verdict']}")
    print(result["note"])


if __name__ == "__main__":
    main()
