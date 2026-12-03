"""Attribute ClaimOpinion High to observable, actionable note features.

Uses LIVE evaluator receipts (not a static snapshot): joins note text from
``notes_written`` with submission events (claim_score, engagement), derives
objective features, and tests each feature against the High bucket with a
two-sided Fisher exact test (same implementation as the receipt comparator).

Reports correlations only - NOT causation. Every group prints n so a small
sample can never be mistaken for a proven lever. The significance column is
the gate: a lever is only actionable if p < 0.05 AND the effect direction is
favourable AND both groups have adequate n.

Usage:
    .venv/Scripts/python.exe src/offline/attribute_high_features.py
    .venv/Scripts/python.exe src/offline/attribute_high_features.py --json > attr.json
"""
import argparse
import json
import os
import re
import sys
from collections import Counter
from urllib.parse import urlparse

import dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from check_scores import get_all_test_notes_written
from note_writer.research import _AUTHORITATIVE_HOSTS, _FACTCHECK_HOSTS
from note_writer.text_features import correction_features
from offline.compare_newchannel_receipts import fisher_exact_two_sided

ALPHA = 0.05
URL_RE = re.compile(r"https?://[^\s，。；）]+", re.IGNORECASE)


def _bucket(note: dict) -> str | None:
    for o in (note.get("test_result") or {}).get("evaluation_outcome") or []:
        if o.get("evaluator_type") == "ClaimOpinion":
            return o.get("evaluator_score_bucket")
    return None


def _hosts(text: str) -> list[str]:
    out = []
    for m in URL_RE.findall(text or ""):
        h = urlparse(m).netloc.lower().replace("www.", "")
        if h:
            out.append(h)
    return out


def _authority_hit(hosts: list[str]) -> bool:
    return any(
        any(x in h for x in _FACTCHECK_HOSTS) or any(x in h for x in _AUTHORITATIVE_HOSTS)
        for h in hosts
    )


def _load_events() -> dict[str, dict]:
    path = os.path.join(ROOT, "data", "ops", "events.jsonl")
    by_note: dict[str, dict] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("decision") == "submitted" and e.get("note_id"):
                by_note[str(e["note_id"])] = e
    return by_note


def featurize(notes: list[dict]) -> list[dict]:
    ev = _load_events()
    rows = []
    for n in notes:
        b = _bucket(n)
        if not b:
            continue
        info = n.get("info") or {}
        text = info.get("text") or ""
        hosts = _hosts(text)
        cf = correction_features(text)
        e = ev.get(str(n.get("id")), {})
        eng = e.get("engagement") or {}
        tags = info.get("misleading_tags") or []
        rows.append({
            "note_id": str(n.get("id")),
            "bucket": b,
            "is_high": b == "High",
            "n_sources": len(set(hosts)),
            "explicit_correction": cf["explicit_correction"],
            "vague_negation": cf["vague_negation"],
            "authority_hit": _authority_hit(hosts),
            "n_chars": len(text),
            "claim_score": e.get("claim_score"),
            "impression_count": eng.get("impression_count"),
            "like_count": eng.get("like_count"),
            "tag_factual_error": "factual_error" in tags,
            "tag_missing_context": "missing_important_context" in tags,
        })
    return rows


def _test(rows: list[dict], key: str, transform=None) -> dict:
    """2x2: feature-present vs absent, High vs not-High. Fisher two-sided."""
    def val(r):
        v = r.get(key)
        return transform(v) if transform is not None else bool(v)

    yes = [r for r in rows if val(r) is True]
    no = [r for r in rows if val(r) is False]
    if not yes or not no:
        return {"feature": key, "yes": len(yes), "no": len(no), "p": None, "note": "one group empty"}
    a = sum(1 for r in yes if r["is_high"])
    b = len(yes) - a
    c = sum(1 for r in no if r["is_high"])
    d = len(no) - c
    p = fisher_exact_two_sided(a, b, c, d)
    rate_yes = a / len(yes)
    rate_no = c / len(no)
    return {
        "feature": key,
        "yes_n": len(yes), "yes_high": a, "yes_rate": round(rate_yes, 4),
        "no_n": len(no), "no_high": c, "no_rate": round(rate_no, 4),
        "delta": round(rate_yes - rate_no, 4),
        "p": round(p, 6),
        "significant": p < ALPHA,
    }


def _stratified_check(rows: list[dict], key: str, transform=None) -> dict | None:
    """Check whether a feature still separates High inside claim_score bands.

    A feature that looks significant overall but dies inside both score bands is
    CONFOUNDED by claim_score, not an independent lever (12/3 finding: authority
    hit 75% vs 26% overall, but p=1.0 in both score>=0 and score<0 strata).
    """
    def val(r):
        v = r.get(key)
        return transform(v) if transform is not None else bool(v)

    parts = []
    for label, grp in (
        ("score>=0", [r for r in rows if (r.get("claim_score") or -99) >= 0]),
        ("score<0", [r for r in rows if (r.get("claim_score") or -99) < 0]),
    ):
        yes = [r for r in grp if val(r)]
        no = [r for r in grp if not val(r)]
        if not yes or not no:
            parts.append({"stratum": label, "p": None, "note": "one group empty"})
            continue
        a = sum(r["is_high"] for r in yes)
        b = len(yes) - a
        c = sum(r["is_high"] for r in no)
        d = len(no) - c
        parts.append({
            "stratum": label,
            "p": round(fisher_exact_two_sided(a, b, c, d), 6),
            "yes_n": len(yes), "no_n": len(no),
        })
    ps = [p["p"] for p in parts if p["p"] is not None]
    independent = bool(ps) and all(p < ALPHA for p in ps)
    return {"feature": key, "strata": parts, "independent_of_claim_score": independent}


def analyze(rows: list[dict]) -> dict:
    bool_feats = [
        "explicit_correction", "vague_negation", "authority_hit",
        "tag_factual_error", "tag_missing_context",
    ]
    tests = [_test(rows, f) for f in bool_feats]
    tests.append(_test(rows, "n_sources", lambda v: (v or 0) >= 2))
    tests.append(_test(rows, "n_sources", lambda v: (v or 0) >= 3))
    # claim_score is continuous; split at the gate's soft target -1.5 and 0.
    tests.append(_test(rows, "claim_score", lambda v: v is not None and v >= -1.5))
    tests.append(_test(rows, "claim_score", lambda v: v is not None and v >= 0))
    # engagement: above/below median among rows that have it.
    for key in ("impression_count", "like_count"):
        vals = sorted(r[key] for r in rows if isinstance(r.get(key), (int, float)))
        if vals:
            med = vals[len(vals) // 2]
            tests.append(_test(rows, key, lambda v, m=med: v is not None and v > m))

    # Only features significant in the marginal test get a stratified check.
    stratified = [
        _stratified_check(rows, t["feature"])
        for t in tests
        if t.get("significant") and t["feature"] in bool_feats
    ]
    for t in tests:
        if t["feature"] == "claim_score" and t.get("significant"):
            # claim_score is the stratifying variable itself; it cannot be
            # confounded by itself. It is the one actionable ranking signal.
            t["independent_of_claim_score"] = True
            t["confounded_note"] = None
    for s in stratified:
        for t in tests:
            if t["feature"] == s["feature"]:
                t["independent_of_claim_score"] = s["independent_of_claim_score"]
                t["confounded_note"] = (
                    None if s["independent_of_claim_score"]
                    else "significant only marginally; dies inside claim_score strata -> confounded"
                )

    buckets = Counter(r["bucket"] for r in rows)
    return {
        "scope": "LIVE ClaimOpinion receipts; correlation only, not causation",
        "n": len(rows),
        "buckets": dict(buckets),
        "overall_high_rate": round(sum(r["is_high"] for r in rows) / len(rows), 4) if rows else None,
        "alpha": ALPHA,
        "tests": tests,
        "stratified": stratified,
    }


def main() -> None:
    dotenv.load_dotenv()
    p = argparse.ArgumentParser(description="Feature attribution on live receipts.")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    rows = featurize(get_all_test_notes_written())
    out = analyze(rows)
    if args.json:
        print(json.dumps({"summary": out, "rows": rows}, ensure_ascii=False, indent=2))
        return
    print(f"LIVE receipts: n={out['n']} buckets={out['buckets']} overall High={out['overall_high_rate']:.1%}")
    print(f"{'feature':24s} {'Y n/hi/rate':>18s} {'N n/hi/rate':>18s} {'delta':>8s} {'p':>9s} sig")
    for t in out["tests"]:
        if "yes_n" not in t:
            print(f"{t['feature']:24s}  {t['note']}")
            continue
        y = f"{t['yes_n']}/{t['yes_high']}/{t['yes_rate']:.0%}"
        n = f"{t['no_n']}/{t['no_high']}/{t['no_rate']:.0%}"
        pstr = f"{t['p']:.4f}" if t["p"] is not None else "n/a"
        print(f"{t['feature']:24s} {y:>18s} {n:>18s} {t['delta']:>+8.1%} {pstr:>9s} {'YES' if t['significant'] else '-'}")


if __name__ == "__main__":
    main()
