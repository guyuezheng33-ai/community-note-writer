"""Report the quality structure of submitted notes from LIVE receipts.

Answers the operationally useful question that overall High-rate hides:
what fraction of our submitted notes sit in the "high-value" claim-score band
(>=0, historically 100% High) vs the "dead zone" (< -1.0, historically 0% High)?

Read-only. No gates, thresholds or pipeline behaviour change. Use it after a
batch to see whether the mix is improving, independent of volume.

Usage:
    .venv/Scripts/python.exe src/offline/quality_structure_report.py
    .venv/Scripts/python.exe src/offline/quality_structure_report.py --json
"""
import argparse
import json
import os
import sys

import dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "src", "offline"))

from attribute_high_features import analyze, featurize

from check_scores import get_all_test_notes_written

# Bands derived from 43 LIVE receipts (see attribute_high_features.py):
# score >= 0 -> 15/15 High; score < -1.0 -> 0/29 High. These are OBSERVED
# bands, not gates. Changing them here never changes submission behaviour.
HIGH_VALUE = 0.0
DEAD_ZONE = -1.0


def build(rows: list[dict]) -> dict:
    with_score = [r for r in rows if isinstance(r.get("claim_score"), (int, float))]
    hi = [r for r in with_score if r["claim_score"] >= HIGH_VALUE]
    mid = [r for r in with_score if DEAD_ZONE <= r["claim_score"] < HIGH_VALUE]
    dead = [r for r in with_score if r["claim_score"] < DEAD_ZONE]
    attr = analyze(rows)
    return {
        "scope": "LIVE ClaimOpinion receipts; read-only quality-structure monitor",
        "n_scored_notes": len(rows),
        "overall_high_rate": attr["overall_high_rate"],
        "bands": {
            f">={HIGH_VALUE:+g} (high-value)": {
                "n": len(hi),
                "high": sum(r["is_high"] for r in hi),
                "share": round(len(hi) / len(with_score), 4) if with_score else None,
            },
            f"[{DEAD_ZONE:+g},{HIGH_VALUE:+g}) (grey)": {
                "n": len(mid),
                "high": sum(r["is_high"] for r in mid),
                "share": round(len(mid) / len(with_score), 4) if with_score else None,
            },
            f"<{DEAD_ZONE:+g} (dead-zone)": {
                "n": len(dead),
                "high": sum(r["is_high"] for r in dead),
                "share": round(len(dead) / len(with_score), 4) if with_score else None,
            },
        },
        "significant_features": [
            {"feature": t["feature"], "p": t["p"], "delta": t["delta"]}
            for t in attr["tests"]
            if t.get("significant")
        ],
        "independent_levers": [
            {"feature": t["feature"], "p": t["p"], "delta": t["delta"]}
            for t in attr["tests"]
            if t.get("significant") and t.get("independent_of_claim_score")
        ],
        "confounded_features": [
            t["feature"] for t in attr["tests"]
            if t.get("significant") and t.get("independent_of_claim_score") is False
        ],
        "note": (
            f"Bands are observed correlations on n={len(rows)}, not gates. "
            "Dead-zone notes contributed 0 High historically; skipping them would "
            "raise rate but cost volume - a decision for the operator, not automation."
        ),
    }


def main() -> None:
    dotenv.load_dotenv()
    p = argparse.ArgumentParser(description="Quality structure of submitted notes.")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    rows = featurize(get_all_test_notes_written())
    out = build(rows)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    print(f"LIVE scored notes: {out['n_scored_notes']}  overall High={out['overall_high_rate']:.1%}")
    for name, b in out["bands"].items():
        print(f"  {name:28s} n={b['n']:2d} High={b['high']:2d} share={b['share']:.1%}")
    print("significant marginal features:", out["significant_features"])
    print("independent of claim_score:", out["independent_levers"])
    print("confounded (do NOT act on):", out["confounded_features"])
    print(out["note"])


if __name__ == "__main__":
    main()
