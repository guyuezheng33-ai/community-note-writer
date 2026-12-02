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
import os
import sys
from collections import Counter

import dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from check_scores import get_all_test_notes_written

MIN_N = 10  # 低于此样本量只报观测值，不判"提升"


def _bucket(note: dict) -> str | None:
    for o in (note.get("test_result") or {}).get("evaluation_outcome") or []:
        if o.get("evaluator_type") == "ClaimOpinion":
            return o.get("evaluator_score_bucket")
    return None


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
    if old_s["n_scored"] >= MIN_N and new_s["n_scored"] >= MIN_N:
        if new_s["high_rate"] is None or old_s["high_rate"] is None:
            verdict = "insufficient"
        elif new_s["high_rate"] > old_s["high_rate"]:
            verdict = "higher_observed"
        elif new_s["high_rate"] < old_s["high_rate"]:
            verdict = "lower_observed"
        else:
            verdict = "equal_observed"

    return {
        "scope": "ClaimOpinion only (HarassmentAbuse/UrlValidity excluded by design)",
        "new_run_ids": sorted(new_run_ids),
        "new_date": new_date,
        "min_n_for_verdict": MIN_N,
        "old_batch": old_s,
        "new_batch": new_s,
        "verdict": verdict,
        "caveat": (
            "样本不足，只报观测值，不判定提升"
            if verdict == "insufficient"
            else "观测差异，需官方计分期回执最终判定"
        ),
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
    print(f"verdict={out['verdict']}  caveat={out['caveat']}")


if __name__ == "__main__":
    main()
