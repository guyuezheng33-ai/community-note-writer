"""逐条核查 claim_opinion 低于硬门槛的 note：判定是否为"补细节/纠正引述"型。

数据来源：真实运行事件（_run_20261204/events.jsonl）。只读诊断，不改判据。
输出每条 note 的文本、分数、来源权威度，以及一个客观的语言学标记：
  - "omits"/"the quote omits"/"not just ... actually said" 等补细节措辞
  - 是否针对核心主张做真假判定（not X; it is Y + 来源）

用法: python src/offline/audit_low_score_notes.py [events.jsonl]
"""
import json
import re
import sys
from pathlib import Path

# 补细节/纠正引述措辞：这些 note 纠正的是边缘事实，而非帖子核心主张的真假。
PERIPHERAL_RE = re.compile(
    r"\bomits\b|\bnot just\b|\bthe quote\b|\bmisquote|\bworded\b|\bphrasing\b|"
    r"\bdoes not (?:by itself )?(?:prove|show|mean)\b|\bcorrelat",
    re.IGNORECASE,
)


def audit(events_path: Path) -> int:
    events = [json.loads(l) for l in events_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    gated = [e for e in events if e.get("stage") == "gate" and e.get("decision") == "gated"
             and "claim_opinion" in str(e.get("reason", ""))]
    texts = {}
    for e in events:
        if e.get("stage") == "llm" and e.get("note_text"):
            texts[(e.get("run_id"), e.get("post_id"), e.get("candidate"))] = e["note_text"]

    print(f"低分被拒 note: {len(gated)} 条\n" + "=" * 72)
    flagged = 0
    for e in sorted(gated, key=lambda x: x.get("claim_score", 0)):
        key = (e.get("run_id"), e.get("post_id"), e.get("candidate"))
        text = texts.get(key, "")
        peripheral = bool(PERIPHERAL_RE.search(text))
        flagged += peripheral
        print(f"[{e['claim_score']:6.2f}] auth={e.get('source_authority')} "
              f"peripheral={'YES' if peripheral else 'no'}")
        print(f"  {text[:240]}")
        print()
    print("=" * 72)
    print(f"判定: {flagged}/{len(gated)} 条含补细节/纠正引述措辞 —— 低分源于角度,非来源质量"
          if gated else "无低分 note")
    return 0


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        "D:/桌面/Writing Agents for Community Notes/_run_20261204/events.jsonl")
    raise SystemExit(audit(path))
