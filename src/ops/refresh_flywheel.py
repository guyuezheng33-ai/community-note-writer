"""飞轮真实回执闭环：从 check_scores 拉回执 → 分桶 → 建议 → 落盘。

2026-11-30 新增（用户要求"继续攒回执确认 High 占比"）。判据：
  * 只读真实回执（GET /2/notes/search/notes_written），不读本地猜测；
  * 复用 ops.flywheel 的同一套阈值，不在本脚本另立标准；
  * 永不自动改 DAILY_NOTE_CAP（可应用性恒 False）；
  * n<30 时明确 KEEP，不预填"已达标"；
  * 输出 JSON 落 data/ops/flywheel_latest.json，供 write-up 引用。
"""
import json
import os
import sys
from pathlib import Path

import dotenv

ROOT = Path(__file__).resolve().parents[2]
dotenv.load_dotenv(ROOT / ".env")
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ops import flywheel
from ops import quota as quota_mod

DEFAULT_OUT = ROOT / "data" / "ops" / "flywheel_latest.json"
STATE_PATH = ROOT / "data" / "ops" / "state.json"


def advise_from_fetched(notes: list[dict], current_cap: int | None = None) -> dict:
    """从真实 notes_written 回执算建议；cap 只记录不改。"""
    if current_cap is None:
        raw = os.getenv("DAILY_NOTE_CAP", "").strip()
        current_cap = int(raw) if raw else flywheel.ADMISSION_CAP
    # 服务端硬顶：最近一次 X 403 收紧的 day_caps（跨日保守提示）。
    try:
        qstate = quota_mod.load(str(STATE_PATH)) if STATE_PATH.exists() else quota_mod.QuotaState()
    except Exception:  # noqa: BLE001 - 状态损坏不阻断只读建议
        qstate = quota_mod.QuotaState()
    server_cap, server_day = flywheel.latest_server_cap(qstate)
    # 决策口径：只看 ClaimOpinion，绝不用恒 HIGH 的合规维度抬高 note 质量。
    q, n = flywheel.quality_note_only(notes)
    advice = flywheel.advise(q, n, current_cap=current_cap,
                             server_cap=server_cap, server_cap_day=server_day)
    d = advice.to_dict()
    q_mixed, n_mixed = flywheel.quality_from_notes(notes)
    d["decision_metric"] = "ClaimOpinion only (note helpfulness)"
    d["mixed_metric_for_reference"] = {"quality_rate": q_mixed, "n": n_mixed}
    d["metric_gap"] = (round(q_mixed - q, 4)
                       if q_mixed is not None and q is not None else None)
    d["current_cap_from_env"] = current_cap
    d["source"] = "GET /2/notes/search/notes_written (real evaluator receipts)"
    d["note"] = ("PROXY quality from evaluator buckets, not official CRH rate. "
                 "Advisory only: human must confirm before changing DAILY_NOTE_CAP. "
                 "Decision uses ClaimOpinion only; mixed metric is reference, "
                 "because HarassmentAbuse/UrlValidity are structurally HIGH after gate.")
    return d


def fetch_real_notes(check_scores_module=None) -> list[dict]:
    """真实回执；导入失败/API 失败抛错，绝不静默返回空。"""
    if check_scores_module is None:
        from check_scores import get_all_test_notes_written as fn
    else:
        fn = check_scores_module.get_all_test_notes_written
    return fn() or []


def main() -> int:
    out = Path(os.getenv("FLYWHEEL_OUT", str(DEFAULT_OUT)))
    try:
        notes = fetch_real_notes()
    except Exception as exc:  # noqa: BLE001 - 回执拉取失败必须显式报错
        print(f"[FAIL] could not fetch real receipts: {type(exc).__name__}: {exc}")
        return 1
    d = advise_from_fetched(notes)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(d, ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
