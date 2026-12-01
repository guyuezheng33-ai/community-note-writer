"""Admission check against the official four gates over the 50 most recent test notes.

Official text (communitynotes.x.com/guide/en/api/overview):
  ClaimOpinion high >= 30% ; ClaimOpinion low <= 30%
  UrlValidity high >= 95% ; HarassmentAbuse high >= 98%
Passing makes a writer ELIGIBLE for the random admission draw; X then emails
the operator. It does not by itself grant publishing rights.

The criteria live in ops/admission.py so there is exactly one source of truth
for both this CLI and the automated pipeline.

Usage:
  PYTHONPATH=src python src/check_admission.py
  PYTHONPATH=src python src/check_admission.py --last 50 --budget
  PYTHONPATH=src python src/check_admission.py --denominator full_window
"""
import argparse
import os
import shutil
import subprocess
import sys

import dotenv

from check_scores import get_all_test_notes_written
from ops.admission import compute, format_report, submission_budget

dotenv.load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))


def check(notes) -> bool:
    """Backward-compatible wrapper for the offline acceptance suite.

    The four thresholds themselves are NOT duplicated here: this only formats
    the Report produced by ops.admission.compute().
    """
    if not notes:
        print("没有 test_mode 注记。先运行 main.py 提交测试注记。")
        return False
    report = compute(list(notes)[:50], window=50, denominator_mode="observed")
    print(format_report(report))
    if report.pending:
        print(f"提示：{report.pending} 条注记还没有 evaluator 结果，分数可能继续变化，稍后复查。")
    print(f"\n=== {'满足准入指标（等待系统随机抽取）' if report.passed else '尚未达标，继续优化提示词'} ===")
    return report.passed


def main() -> int:
    parser = argparse.ArgumentParser(description="Check official admission criteria.")
    parser.add_argument("--last", type=int, default=50, help="Number of recent notes (default 50)")
    parser.add_argument("--budget", action="store_true", help="Show the gap and marginal gain of one more note")
    parser.add_argument("--denominator", choices=("observed", "full_window"), default="observed")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    from cnapi.xurl_util import resolve_xurl
    xurl_bin = resolve_xurl()
    if not shutil.which(xurl_bin) and not os.path.isfile(xurl_bin):
        sys.exit("xurl is not installed or not on PATH. See README step A.1.")
    try:
        notes = get_all_test_notes_written()
    except subprocess.CalledProcessError as exc:
        sys.exit("Could not fetch notes: " + ((exc.stdout or "") + (exc.stderr or "")).strip())

    # notes_written is newest-first; note.fields does not include a timestamp.
    report = compute(notes[: args.last], window=50,
                     denominator_mode=args.denominator)
    if args.json:
        import json
        print(json.dumps(submission_budget(report) if args.budget else report.as_dict(), indent=2))
    else:
        print(format_report(report))
        if args.budget:
            import json
            print("\n=== PLANNING (not a guarantee) ===")
            print(json.dumps(submission_budget(report), indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
