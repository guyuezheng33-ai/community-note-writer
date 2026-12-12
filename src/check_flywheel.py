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
from pathlib import Path

import dotenv

from check_scores import get_all_test_notes_written
from ops import quota as quota_mod
from ops.flywheel import (
    advise,
    latest_server_cap,
    quality_from_notes,
    quality_note_only,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = REPO_ROOT / "data" / "ops" / "state.json"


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

    # 决策口径只用 ClaimOpinion（note 是否有帮助）；混合口径含结构性恒 HIGH 的
    # 合规维度，仅作对照，绝不参与 cap 建议（见 ops/flywheel.py 模块说明）。
    quality, n = quality_note_only(notes)
    q_mixed, n_mixed = quality_from_notes(notes)
    current_cap = args.cap
    if current_cap is None:
        raw = os.getenv("DAILY_NOTE_CAP", "").strip()
        current_cap = int(raw) if raw else 65

    # 服务端硬顶：读 data/ops/state.json 里最近一次 403 收紧的 day_caps。
    try:
        qstate = quota_mod.load(str(STATE_PATH)) if STATE_PATH.exists() else quota_mod.QuotaState()
    except Exception as exc:  # noqa: BLE001 - 状态损坏不应阻断只读建议
        print(f"[warn] could not read quota state ({type(exc).__name__}: {exc}); "
              f"server cap unknown")
        qstate = quota_mod.QuotaState()
    server_cap, server_day = latest_server_cap(qstate)

    advice = advise(quality, n, current_cap=current_cap,
                    server_cap=server_cap, server_cap_day=server_day)
    out = advice.to_dict()
    out["notes_fetched"] = len(notes)
    out["current_cap_from_env"] = current_cap
    out["mixed_metric_reference"] = {"quality_rate": q_mixed, "n": n_mixed}
    out["source"] = "GET /2/notes/search/notes_written?test_mode=true (real evaluator receipts)"
    out["note"] = ("PROXY quality from ClaimOpinion evaluator buckets, not official CRH rate. "
                   "Advisory only: human must confirm before changing DAILY_NOTE_CAP. "
                   "Server day_caps from X 403 are the binding ceiling.")

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        q = "n/a" if quality is None else f"{quality:.3f}"
        qm = "n/a" if q_mixed is None else f"{q_mixed:.3f}"
        print(f"test-mode notes fetched: {len(notes)}")
        print(f"ClaimOpinion buckets: n={n}  proxy_quality={q}   "
              f"(mixed reference n={n_mixed} q={qm})")
        print(f"configured cap: {current_cap}/day"
              + (f"   last server cap: {server_cap}/day ({server_day})" if server_cap is not None else ""))
        print(f"advice: {advice.action}")
        print(f"  suggested cap: {advice.suggested_cap if advice.suggested_cap is not None else 'n/a'}")
        print(f"  basis: {advice.basis}")
        if advice.action == "BLOCKED_BY_SERVER":
            print("  [SERVER-BINDING] X API already rejected a 6th write today; do NOT raise "
                  "DAILY_NOTE_CAP until the server allows more (ask organizer/X).")
        print("  [PROXY] ClaimOpinion buckets, not official CRH rate; advisory only.")
        print("  [HUMAN] confirm before editing DAILY_NOTE_CAP in .env.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
