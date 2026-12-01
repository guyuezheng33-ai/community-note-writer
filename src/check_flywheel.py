"""Admission 小流量飞轮控制台：拉真实 evaluator 回执 -> 给 DAILY_NOTE_CAP 建议。

用法（从 note-writer/ 执行，shipped venv）：
  .venv/Scripts/python.exe src/check_flywheel.py
  .venv/Scripts/python.exe src/check_flywheel.py --json > flywheel.json

输出是**建议**，永不自动改 .env / cap。真实回执来自 check_scores.py 的
notes_written(test_mode=true)。样本不足或质量低时明确 HOLD / LOWER，
不凭 absence of data 上调。所有数值来自真实 evaluator 分桶，未填的不编造。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys

import dotenv

from check_scores import get_all_test_notes_written
from ops.flywheel import advise, quality_from_notes


def main() -> int:
    dotenv.load_dotenv()
    parser = argparse.ArgumentParser(description="Admission quota flywheel (advisory only).")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--cap", type=int, default=None,
                        help="current DAILY_NOTE_CAP override (default: read .env)")
    args = parser.parse_args()

    if shutil.which("xurl") is None and not os.getenv("XURL_BIN"):
        sys.exit("xurl not available; cannot read real evaluator receipts.")

    try:
        notes = get_all_test_notes_written()
    except subprocess.CalledProcessError as e:
        sys.exit("Could not fetch notes_written receipts:\n" + ((e.stdout or "") + (e.stderr or "")).strip())

    quality, n = quality_from_notes(notes)
    current_cap = args.cap
    if current_cap is None:
        raw = os.getenv("DAILY_NOTE_CAP", "").strip()
        current_cap = int(raw) if raw else 65

    advice = advise(quality, n, current_cap=current_cap)
    out = advice.to_dict()
    out["notes_fetched"] = len(notes)
    out["current_cap_from_env"] = current_cap
    out["source"] = "GET /2/notes/search/notes_written?test_mode=true (real evaluator receipts)"
    out["note"] = ("PROXY quality from evaluator buckets, not official CRH rate. "
                   "Advisory only: human must confirm before changing DAILY_NOTE_CAP.")

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        q = "n/a" if quality is None else f"{quality:.3f}"
        print(f"test-mode notes fetched: {len(notes)}")
        print(f"evaluator buckets: n={n}  proxy_quality={q}")
        print(f"current cap: {current_cap}/day  ->  advice: {advice.action}")
        print(f"  suggested cap: {advice.suggested_cap if advice.suggested_cap is not None else 'n/a'}")
        print(f"  basis: {advice.basis}")
        print("  [PROXY] evaluator buckets, not official CRH rate; advisory only.")
        print("  [HUMAN] confirm before editing DAILY_NOTE_CAP in .env.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
