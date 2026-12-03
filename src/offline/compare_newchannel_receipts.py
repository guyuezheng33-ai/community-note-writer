"""
按 run_id 切分新旧批次，用官方 evaluator 回执判定 ClaimOpinion High 占比。

严格口径：
- 只统计 ClaimOpinion 一个 evaluator；HarassmentAbuse / UrlValidity 恒 High，不混入。
- 新批次 = 指定 run_id（或指定日期之后提交的 note）；旧批次 = 其余。
- 样本不足（n < MIN_N）时必须显式标注 insufficient，不宣称提升。

用法：
    .venv/Scripts/python.exe src/offline/compare_newchannel_receipts.py \
        --new-run-id 20261202T060107Z-c4285e22 --json > receipts.json
    .venv/Scripts/python.exe src/offline/compare_newchannel_receipts.py --new-date 2026-12-02
"""

import argparse
import json
import math
import os
import sys
from collections import Counter

import dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from check_scores import get_all_test_notes_written

MIN_N = 10  # 低于此样本量只报观测值，不判"提升"
ALPHA = 0.05  # 双尾 Fisher 显著性阈值，预先写死，不得为凑结论放宽


def _bucket(note: dict) -> str | None:
    for o in (note.get("test_result") or {}).get("evaluation_outcome") or []:
        if o.get("evaluator_type") == "ClaimOpinion":
            return o.get("evaluator_score_bucket")
    return None


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Double-sided Fisher exact test via the hypergeometric distribution.

    Table layout (rows = batch, cols = High / not-High)::

                High   not-High
        new      a       b
        old      c       d

    Pure standard library (:func:`math.comb`); no scipy dependency. Returns the
    two-sided p-value = sum of probabilities of all tables whose probability is
    <= the observed table's probability (the standard "small p" definition).
    """
    n = a + b + c + d
    row_new = a + b
    col_high = a + c
    if n == 0 or row_new == 0 or row_new == n or col_high == 0 or col_high == n:
        return 1.0  # degenerate table: no evidence of association

    def pmf(x: int) -> float:
        # x = new-batch High count; margins fixed under the null.
        return (
            math.comb(col_high, x)
            * math.comb(n - col_high, row_new - x)
            / math.comb(n, row_new)
        )

    lo = max(0, row_new - (n - col_high))
    hi = min(col_high, row_new)
    observed = pmf(a)
    # tolerance keeps the observed table itself in the sum despite float error
    return min(1.0, sum(pmf(x) for x in range(lo, hi + 1) if pmf(x) <= observed + 1e-12))


def compare(notes: list[dict], new_run_ids: set[str], new_date: str | None) -> dict:
    old, new = [], []
    for n in notes:
        info = n.get("info") or {}
        # 用 note id 反查 run_id：events 里提交事件记录了 note_id -> run_id
        nid = str(n.get("id") or "")
        rid = NOTE_TO_RUN.get(nid)
        created = str(info.get("created_at") or "")[:10]
        is_new = (rid in new_run_ids) if new_run_ids else (created >= new_date if new_date else False)
        (new if is_new else old).append(n)

    def summarize(group: list[dict]) -> dict:
        buckets = Counter()
        for n in group:
            b = _bucket(n)
            if b:
                buckets[b] += 1
        scored = sum(buckets.values())
        high = buckets.get("High", 0)
        return {
            "n_total": len(group),
            "n_scored": scored,
            "n_unscored": len(group) - scored,
            "high": high,
            "medium": buckets.get("Medium", 0),
            "low": buckets.get("Low", 0),
            "high_rate": round(high / scored, 4) if scored else None,
        }

    old_s, new_s = summarize(old), summarize(new)
    verdict = "insufficient"
    p_value: float | None = None
    significant = False
    if old_s["n_scored"] >= MIN_N and new_s["n_scored"] >= MIN_N:
        if new_s["high_rate"] is None or old_s["high_rate"] is None:
            verdict = "insufficient"
        else:
            # High vs not-High, 2x2 table: statistical test must use COUNTS,
            # not rates (rates discard n and would call 80%(n=5) "significant").
            a = new_s["high"]
            b = new_s["n_scored"] - a
            c = old_s["high"]
            d = old_s["n_scored"] - c
            p_value = fisher_exact_two_sided(a, b, c, d)
            significant = p_value < ALPHA
            if not significant:
                # n may clear MIN_N yet the observed gap be pure noise.
                verdict = "not_significant"
            elif new_s["high_rate"] > old_s["high_rate"]:
                verdict = "higher_significant"
            elif new_s["high_rate"] < old_s["high_rate"]:
                verdict = "lower_significant"
            else:
                verdict = "equal_significant"  # pragma: no cover - p<alpha & equal rate is impossible

    if verdict == "insufficient":
        caveat = "样本不足，只报观测值，不判定提升"
    elif verdict == "not_significant":
        caveat = (
            f"样本量虽达 MIN_N，但差异不显著 (Fisher p={p_value:.4f} >= {ALPHA})，"
            "观测差异不能作为质量提升结论"
        )
    else:
        caveat = (
            f"差异显著 (Fisher p={p_value:.4f} < {ALPHA})，"
            "仍需官方计分期 live 回执最终判定"
        )

    return {
        "scope": "ClaimOpinion only (HarassmentAbuse/UrlValidity excluded by design)",
        "new_run_ids": sorted(new_run_ids),
        "new_date": new_date,
        "min_n_for_verdict": MIN_N,
        "alpha": ALPHA,
        "old_batch": old_s,
        "new_batch": new_s,
        "fisher_p_two_sided": round(p_value, 6) if p_value is not None else None,
        "significant": significant,
        "verdict": verdict,
        "caveat": caveat,
    }


NOTE_TO_RUN: dict[str, str] = {}


def load_note_run_map() -> None:
    import os

    path = os.path.join("data", "ops", "events.jsonl")
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("decision") == "submitted" and e.get("note_id"):
                NOTE_TO_RUN[str(e["note_id"])] = e.get("run_id", "")


def main() -> None:
    dotenv.load_dotenv()
    p = argparse.ArgumentParser(description="Compare ClaimOpinion High rate by batch.")
    p.add_argument("--new-run-id", action="append", default=[], help="run_id(s) of the new batch")
    p.add_argument("--new-date", default=None, help="YYYY-MM-DD; notes created on/after this date are new")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    load_note_run_map()
    notes = get_all_test_notes_written()
    out = compare(notes, set(args.new_run_id), args.new_date)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    print(f"口径: {out['scope']}")
    for name in ("old_batch", "new_batch"):
        s = out[name]
        rate = f"{s['high_rate']:.1%}" if s["high_rate"] is not None else "n/a"
        print(
            f"{name}: n_total={s['n_total']} n_scored={s['n_scored']} "
            f"High={s['high']} Medium={s['medium']} Low={s['low']} High_rate={rate}"
        )
    p = out["fisher_p_two_sided"]
    print(f"Fisher two-sided p={p if p is not None else 'n/a'}  significant={out['significant']} (alpha={ALPHA})")
    print(f"verdict={out['verdict']}  caveat={out['caveat']}")


if __name__ == "__main__":
    main()
