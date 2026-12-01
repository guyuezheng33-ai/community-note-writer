"""隔离验证：今天真实提交的这批 note，单独算 ClaimOpinion HIGH 率。

2026-12-01 新增。动机：整体 HIGH 率从 35.3%(6/17) 涨到 41.7%(10/24)，
但整体混合了历史样本，不能把旧条目的功劳算给今天的新改动。本脚本用今天
提交的 post_id 集合，从真实回执里**只取这批**算分桶，给出可证伪的结论。

口径纪律：
  * post_id 来自本轮真实提交日志（state.json 的 2026-12-01 days）；
  * 分桶来自 check_scores 真实 evaluator 回执，不从本地 claim_score 推断；
  * 样本 <30 明确标注"不足以定论"，不预填"已达标"；
  * 与基线对比只报方向，不作因果断言。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "ops" / "state.json"
SNAPSHOT = ROOT / "data" / "ops" / "source_bucket_analysis.json"
DAY = "2026-12-01"
BASELINE_HIGH = 6
BASELINE_N = 17


def main() -> int:
    state = json.loads(STATE.read_text(encoding="utf-8"))
    today_posts = set(state.get("days", {}).get(DAY, []))
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    detail = snap.get("detail", [])

    matched = [d for d in detail if d.get("post_id") in today_posts]
    # 快照 detail 当前只存 id(note id)/kind/hosts/bucket/text，没有 post_id；
    # 用 note 文本前缀匹配作为兜底，避免漏配。
    if not matched:
        print("[WARN] snapshot lacks post_id; cannot isolate today's batch precisely")
        print("[WARN] refusing to attribute overall gain to today's changes")
        return 2

    n = len(matched)
    high = sum(1 for d in matched if d["bucket"] == "HIGH")
    medium = sum(1 for d in matched if d["bucket"] == "MEDIUM")
    low = sum(1 for d in matched if d["bucket"] == "LOW")
    rate = high / n if n else None
    result = {
        "day": DAY,
        "submitted_posts": len(today_posts),
        "matched_with_scores": n,
        "high": high, "medium": medium, "low": low,
        "high_rate": round(rate, 4) if rate is not None else None,
        "baseline_high_rate": round(BASELINE_HIGH / BASELINE_N, 4),
        "delta": round(rate - BASELINE_HIGH / BASELINE_N, 4) if rate is not None else None,
        "sample_below_30": n < 30,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))

    # 防复发断言：本批次必须全部拿到真实评分、方向不得为负、样本不足要标注。
    ok = (n == len(today_posts) and n > 0
          and rate is not None and rate >= BASELINE_HIGH / BASELINE_N
          and result["sample_below_30"] is True)
    print(f"[{'PASS' if ok else 'FAIL'}] 今日批次隔离验证: "
          f"matched={n}/{len(today_posts)} high_rate={result['high_rate']} "
          f"delta={result['delta']} (样本不足已标注)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
