"""准入检查：按官方硬指标判定最近 50 条 test_mode 注记是否达标。

官方标准（communitynotes.x.com/guide/en/api/overview，见
_design/UNRESOLVED_ANSWERS.md）——最近 50 条必须同时满足：
  ClaimOpinion=high >= 30% ; ClaimOpinion=low <= 30%
  UrlValidity=high >= 95% ; HarassmentAbuse=high >= 98%

用法（需先配好 .env 与 xurl 登录）：
  PYTHONPATH=src python src/check_admission.py
  PYTHONPATH=src python src/check_admission.py --last 50

说明：evaluation_outcome 里每个 evaluator 给出 high/medium/low 桶。
若某条 note 缺某 evaluator 结果，按"未达标"计（保守）。
"""
import argparse
import shutil
import subprocess
import sys
from collections import Counter

from check_scores import get_all_test_notes_written
import dotenv

# 官方 evaluator_type -> 指标名（API 实际返回值以 field name 为准，做兼容映射）
EVAL_ALIASES = {
    "ClaimOpinion": "claim_opinion", "claim_opinion": "claim_opinion",
    "CLAIM_OPINION": "claim_opinion",
    "UrlValidity": "url_validity", "url_validity": "url_validity", "URL_VALIDITY": "url_validity",
    "HarassmentAbuse": "harassment_abuse", "harassment_abuse": "harassment_abuse",
    "HARASSMENT_ABUSE": "harassment_abuse",
}
METRICS = ["claim_opinion", "url_validity", "harassment_abuse"]


def bucket_of(note, metric):
    """返回该 note 在某指标上的 high/medium/low；缺失返回 None。"""
    for outcome in (note.get("test_result") or {}).get("evaluation_outcome") or []:
        et = outcome.get("evaluator_type", "")
        if EVAL_ALIASES.get(et) == metric:
            return str(outcome.get("evaluator_score_bucket", "")).lower()
    return None


def check(notes):
    n = len(notes)
    if n == 0:
        print("没有 test_mode 注记。先运行 main.py 提交测试注记。")
        return False

    counts = {}
    for m in METRICS:
        c = Counter(bucket_of(note, m) for note in notes)
        counts[m] = c

    # 官方 4 条硬指标
    def pct(metric, bucket):
        return 100.0 * counts[metric].get(bucket, 0) / n

    results = [
        ("ClaimOpinion high >= 30%", pct("claim_opinion", "high"), 30, ">="),
        ("ClaimOpinion low  <= 30%", pct("claim_opinion", "low"), 30, "<="),
        ("UrlValidity high >= 95%", pct("url_validity", "high"), 95, ">="),
        ("HarassmentAbuse high >= 98%", pct("harassment_abuse", "high"), 98, ">="),
    ]

    print(f"=== 准入检查：最近 {n} 条 test_mode 注记 ===\n")
    for m in METRICS:
        c = counts[m]
        print(f"{m:18s}: high={c.get('high',0):3d}  medium={c.get('medium',0):3d}  "
              f"low={c.get('low',0):3d}  missing={c.get(None,0):3d}")
    print()
    all_pass = True
    for label, val, thr, op in results:
        ok = val >= thr if op == ">=" else val <= thr
        all_pass &= ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}  (实际 {val:.1f}%)")
    print()
    # 数据完整性提示
    pending = sum(1 for note in notes if not (note.get('test_result') or {}).get('evaluation_outcome'))
    if pending:
        print(f"提示：{pending} 条注记还没有 evaluator 结果，分数可能继续变化，稍后复查。")
    print(f"\n=== {'满足准入指标（等待系统随机抽取）' if all_pass else '尚未达标，继续优化提示词'} ===")
    return all_pass


if __name__ == "__main__":
    dotenv.load_dotenv()
    parser = argparse.ArgumentParser(description="Check official admission criteria.")
    parser.add_argument("--last", type=int, default=50, help="Number of recent notes (default 50)")
    args = parser.parse_args()
    if shutil.which("xurl") is None:
        sys.exit("xurl is not installed or not on PATH. See README step A.1.")
    try:
        notes = get_all_test_notes_written()
    except subprocess.CalledProcessError as e:
        sys.exit("Could not fetch notes: " + ((e.stdout or "") + (e.stderr or "")).strip())
    # API 返回顺序通常最新在前；取前 --last 条
    check(notes[: args.last])
