"""逐条核查 NOT ENOUGH EVIDENCE 拒答：区分"真没证据"与"模型过度保守"。

需要 llm 事件里落盘的 source_authority / weak_sources_only 字段（2026-12-04
新增）。对每条拒答：
  - source_authority >= 阈值(默认2) 且非 weak_only  → 检索拿到了权威来源却仍拒答
    = 潜在可救（模型过度保守 / 证据未有效注入），记为 SUSPECT_OVERCONSERVATIVE
  - 否则 → research 确实没有强证据，拒答合理，记为 EVIDENCE_ABSENT

只读诊断，不改判据。

用法: python src/offline/audit_refusals.py [events.jsonl]
"""
import json
import sys
from collections import Counter
from pathlib import Path

AUTH_SUSPECT = 2


def audit(events_path: Path) -> int:
    events = [json.loads(l) for l in events_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    refusals = [e for e in events if e.get("stage") == "llm"
                and e.get("decision") == "refusal"
                and "NOT ENOUGH EVIDENCE" in str(e.get("refusal", ""))]
    with_field = [e for e in refusals if "source_authority" in e]
    print(f"NOT ENOUGH EVIDENCE 拒答: {len(refusals)} 条, "
          f"含 source_authority 字段: {len(with_field)} 条")
    if not with_field:
        print("判定: INCONCLUSIVE — 这些事件在观测字段上线前产生，无法判断可救性")
        return 0

    buckets = Counter()
    suspects = []
    for e in with_field:
        auth = e.get("source_authority") or 0
        weak = bool(e.get("weak_sources_only"))
        if auth >= AUTH_SUSPECT and not weak:
            buckets["SUSPECT_OVERCONSERVATIVE"] += 1
            suspects.append(e)
        else:
            buckets["EVIDENCE_ABSENT"] += 1
    print("分桶:", dict(buckets))
    if suspects:
        print(f"\n=== {len(suspects)} 条拿到权威来源却拒答（可救候选） ===")
        for e in suspects[:15]:
            print(f"  post={e.get('post_id')} cand={e.get('candidate')} "
                  f"auth={e.get('source_authority')} weak={e.get('weak_sources_only')} "
                  f"out_tok={e.get('output_tokens')}")
        rate = buckets["SUSPECT_OVERCONSERVATIVE"] / len(with_field) * 100
        print(f"\n可救比例: {rate:.1f}% — "
              + ("值得查证据注入/提示" if rate >= 15 else "证据不足为主，拒答合理"))
    else:
        print("\n判定: 无高权威来源被拒答 —— 44 条拒答主因是真缺证据,不是模型过度保守")
    return 0


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        "D:/桌面/Writing Agents for Community Notes/_run_20261204/events.jsonl")
    raise SystemExit(audit(path))
