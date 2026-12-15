"""
List every test-mode note this writer has submitted and the evaluator scores for each.

uv run src/check_scores.py
uv run src/check_scores.py --json > scores.json

Pages through GET /2/notes/search/notes_written (test_mode=true) until there are no more
results, prints one block per note, then a count of score buckets per evaluator.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict

import dotenv

from cnapi.xurl_util import run_xurl
from ops import quota_ramp


def get_all_test_notes_written(test_mode: bool = True) -> list[dict]:
    """test_mode=False 查 live（计分期）note；默认行为不变。"""
    notes: list[dict] = []
    pagination_token = None
    while True:
        path = (
            "/2/notes/search/notes_written"
            f"?test_mode={'true' if test_mode else 'false'}"
            "&max_results=100"
            "&note.fields=id,info,status,test_result"
        )
        if pagination_token:
            path += f"&pagination_token={pagination_token}"
        resp = run_xurl(["xurl", path])
        notes.extend(resp.get("data", []))
        pagination_token = (resp.get("meta") or {}).get("next_token")
        if not pagination_token:
            return notes


def _evaluation_outcomes(note: dict) -> list[dict]:
    return (note.get("test_result") or {}).get("evaluation_outcome") or []


def summarize(notes: list[dict]) -> str:
    """一行可执行汇总：CRH / CRNH / 待评 + 命中率 + 官方 base 档位与 cap 关系。

    命中率口径与赛方一致：HR = (CRH - CRNH) / 总提交数。base 只做近似（最近 5/10 条
    CRNH 熔断门无法从 status 精确判定），用于判断「上限是被 DN 压住还是被 HR 压住」。
    """
    counts = Counter((n.get("status") or "unknown") for n in notes)
    total = len(notes)
    crh = counts.get("currently_rated_helpful", 0)
    crnh = counts.get("currently_rated_not_helpful", 0)
    pending = counts.get("needs_more_ratings", 0)
    other = total - crh - crnh - pending
    hr = (crh - crnh) / total if total else 0.0
    decided = crh + crnh
    # 一条都没判定时，官方 HR 没有分母 —— 传 None 而不是 0.0，否则 base 会被算成
    # round(300×0)=0，每天巡检都会报「base 0/day、35/周不可能」，与事实相反。
    base = quota_ramp.base_for(hr if decided else None, total)
    # 双口径：保守口径用 /total（上面 hr）；官方 14d HR 会剔除"评分<10 且未定性"的
    # 年轻 pending，故其值介于保守口径与"仅已定性"之间。这里给出"仅已定性"上界
    # (CRH-CRNH)/(CRH+CRNH)，明确标注为上界而非官方精确值（精确值需逐条评分数，
    # notes_written 端点不返回）。用于判断"离解锁还有多远"的乐观参照。
    hr_decided = (crh - crnh) / decided if decided else 0.0
    parts = [
        f"{total} notes | CRH {crh} · CRNH {crnh} · pending {pending}"
        + (f" · other {other}" if other else ""),
        f"hit rate {hr:+.1%} = (CRH-CRNH)/total",
        f"decided-only HR {hr_decided:+.1%} (official-style upper bound, excludes pending)"
        if decided else "decided-only HR n/a (no decided notes)",
        (
            f"implied base {base}/day (T<20 tier)" if total < 20
            else f"implied base {base}/day (HR tier"
                 + ("" if decided else ", HR undefined: 0 decided -> server floor 5")
                 + ")"
        ),
    ]
    if base < quota_ramp.WEEKLY_TARGET_PER_DAY:
        # 2026-12-11 起官方周线 100 -> 35（=5/天），文案必须跟着走，
        # 否则每天的巡检报告会拿 100 当目标去吓自己（曾经就是这样）。
        parts.append(f"WARNING base {base} < {quota_ramp.WEEKLY_TARGET_PER_DAY}/day: "
                     f"{quota_ramp.WEEKLY_TARGET_PER_DAY * 7}/week is out of reach "
                     "until hit rate improves")
    return "  ".join(parts)


def print_report(notes: list[dict], live: bool = False) -> None:
    scope = "live (scoring-period)" if live else "test-mode"
    print(f"{len(notes)} {scope} notes written\n")
    buckets: dict[str, Counter] = defaultdict(Counter)
    for note in notes:
        info = note.get("info") or {}
        print(f"Note {note.get('id')}  post {info.get('post_id')}  status {note.get('status')}")
        print(f"  {info.get('text', '')}")
        outcomes = _evaluation_outcomes(note)
        if not outcomes:
            print("  (no evaluator results yet)")
        for outcome in outcomes:
            print(f"  {outcome['evaluator_type']}: {outcome['evaluator_score_bucket']}")
            buckets[outcome["evaluator_type"]][outcome["evaluator_score_bucket"]] += 1
        print()

    if buckets:
        print("Summary")
        for evaluator, counts in sorted(buckets.items()):
            print(f"  {evaluator}: " + ", ".join(f"{b}={n}" for b, n in counts.most_common()))
    pending = sum(1 for note in notes if not _evaluation_outcomes(note))
    if pending:
        print(f"  {pending} notes have no evaluator results yet")


if __name__ == "__main__":
    dotenv.load_dotenv()
    parser = argparse.ArgumentParser(description="Show evaluator scores for test-mode notes.")
    parser.add_argument("--json", action="store_true", help="Print the raw notes as JSON")
    parser.add_argument("--live", action="store_true",
                        help="Query live (scoring-period) notes: test_mode=false. Default: test-mode notes.")
    parser.add_argument("--out", default=None,
                        help="With --json: write to this file as UTF-8 instead of stdout")
    parser.add_argument("--summary", action="store_true",
                        help="Print one-line scoreboard (CRH/CRNH/HR/implied base) instead of per-note blocks")
    args = parser.parse_args()
    from cnapi.xurl_util import resolve_xurl
    xurl_bin = resolve_xurl()
    if shutil.which(xurl_bin) is None and not os.path.isfile(xurl_bin):
        sys.exit("xurl is not installed, or its folder is not on your PATH. See step A.1 of the README.")
    try:
        notes = get_all_test_notes_written(test_mode=not args.live)
    except subprocess.CalledProcessError as e:
        sys.exit(
            "Could not fetch your notes. The X API said:\n"
            + ((e.stdout or "") + (e.stderr or "")).strip()
            + "\n\nCheck that xurl is logged in (`xurl auth status`, README step A.1) and that your account is "
            "enrolled as an AI Note Writer (README step 2.2)."
        )
    if args.json and args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(notes, fh, ensure_ascii=False, indent=2)
        print(f"wrote {len(notes)} notes to {args.out}")
    elif args.json:
        print(json.dumps(notes, indent=2))
    elif args.summary:
        print(summarize(notes))
    else:
        print_report(notes, live=args.live)
