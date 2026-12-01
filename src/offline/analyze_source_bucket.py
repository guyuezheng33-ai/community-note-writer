"""用真实 evaluator 回执验证「来源质量 -> ClaimOpinion High」假设。

2026-11-30 新增。动机：①来源二次攻坚的收益完全建立在「权威/核查来源更容易
拿到官方 High」这一假设上。该假设此前只有 17 条样本和作者判断支撑；本脚本
用 check_scores 的真实回执（GET，零提交配额）做证伪/证实，不预填结论。

口径纪律：
  * 只读真实回执；拉取失败显式报错，不静默用旧数据；
  * 分桶按 evaluator_type 分开统计（只看 ClaimOpinion，不混 UrlValidity）；
  * 来源分类用 research.py 的同一份 host 名单，不在本脚本另立标准；
  * 输出的是相关性，不是因果；样本量小则明确标注，不外推成 CRH 转化率。
"""
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse

import dotenv

ROOT = Path(__file__).resolve().parents[2]
dotenv.load_dotenv(ROOT / ".env")
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from note_writer.research import _AUTHORITATIVE_HOSTS, _FACTCHECK_HOSTS

URL_RE = re.compile(r"https?://[^\s)\]}>]+", re.IGNORECASE)
WEAK_HOSTS = ("wikipedia.org", "x.com", "twitter.com", "t.co")


def classify_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if any(h in url.lower() for h in _FACTCHECK_HOSTS) or any(h in host for h in _FACTCHECK_HOSTS):
        return "factcheck"
    if any(h in host for h in WEAK_HOSTS):
        return "weak"
    if any(h in host for h in _AUTHORITATIVE_HOSTS):
        return "authority"
    return "other"


def classify_note(text: str) -> tuple[str, list[str]]:
    urls = URL_RE.findall(text or "")
    hosts = [(urlparse(u).hostname or "").lower() for u in urls]
    if not hosts:
        return "none", []
    kinds = {classify_url(u) for u in urls}
    # 一条 note 可含多源：按「最强信号」归类，factcheck > authority > other > weak
    for k in ("factcheck", "authority", "other", "weak"):
        if k in kinds:
            return k, hosts
    return "other", hosts


def bucket_of(note: dict, evaluator: str = "ClaimOpinion") -> str | None:
    for o in ((note.get("test_result") or {}).get("evaluation_outcome") or []):
        if (o.get("evaluator_type") or "").strip().lower() == evaluator.lower():
            return (o.get("evaluator_score_bucket") or "").strip().upper() or None
    return None


def _bucket_value(bucket: str) -> float | None:
    from ops.flywheel import _bucket_value as fv
    return fv(bucket)


def analyze(notes: list[dict]) -> dict:
    by_kind: dict[str, Counter] = defaultdict(Counter)
    by_evaluator: dict[str, Counter] = defaultdict(Counter)
    detail: list[dict] = []
    for n in notes:
        outcomes = (n.get("test_result") or {}).get("evaluation_outcome") or []
        for o in outcomes:
            ev = (o.get("evaluator_type") or "").strip()
            b = (o.get("evaluator_score_bucket") or "").strip().upper()
            if ev and b:
                by_evaluator[ev][b] += 1
        b = bucket_of(n)
        if not b:
            continue
        kind, hosts = classify_note((n.get("info") or {}).get("text", ""))
        by_kind[kind][b] += 1
        detail.append({"id": n.get("id"), "post_id": (n.get("info") or {}).get("post_id"),
                       "kind": kind, "hosts": hosts,
                       "bucket": b, "text": ((n.get("info") or {}).get("text", ""))[:240]})
    table: dict[str, dict] = {}
    for kind, c in by_kind.items():
        total = sum(c.values())
        table[kind] = {"n": total, "high": c["HIGH"], "medium": c["MEDIUM"],
                       "low": c["LOW"], "high_rate": round(c["HIGH"] / total, 4) if total else None}
    # 飞轮口径审计：混合 evaluator vs 只看 ClaimOpinion（note 质量本身）
    ev_table: dict[str, dict] = {}
    for ev, c in by_evaluator.items():
        total = sum(c.values())
        weighted = sum(_bucket_value(b) * cnt for b, cnt in c.items()
                       if _bucket_value(b) is not None)
        valid = sum(cnt for b, cnt in c.items() if _bucket_value(b) is not None)
        ev_table[ev] = {"n": total, "high": c["HIGH"], "medium": c["MEDIUM"],
                        "low": c["LOW"],
                        "quality_rate": round(weighted / valid, 4) if valid else None}
    mixed = Counter()
    for c in by_evaluator.values():
        mixed.update(c)
    mixed_weighted = sum(_bucket_value(b) * cnt for b, cnt in mixed.items()
                         if _bucket_value(b) is not None)
    mixed_valid = sum(cnt for b, cnt in mixed.items() if _bucket_value(b) is not None)
    co = ev_table.get("ClaimOpinion", {})
    return {
        "n_evaluated": len(detail), "table": table,
        "evaluator_table": ev_table,
        "metric_audit": {
            "mixed_quality_rate": round(mixed_weighted / mixed_valid, 4) if mixed_valid else None,
            "mixed_n": mixed_valid,
            "claim_opinion_quality_rate": co.get("quality_rate"),
            "claim_opinion_n": co.get("n", 0),
            "gap": (round(mixed_weighted / mixed_valid - co["quality_rate"], 4)
                    if mixed_valid and co.get("quality_rate") is not None else None),
            "claim_opinion_below_min_samples": co.get("n", 0) < 30,
        },
        "detail": detail,
    }


def main() -> int:
    from check_scores import get_all_test_notes_written
    try:
        notes = get_all_test_notes_written()
    except Exception as exc:  # noqa: BLE001 - 拉取失败必须显式报错
        print(f"[FAIL] cannot fetch real receipts: {type(exc).__name__}: {exc}")
        return 1
    if not notes:
        print("[FAIL] no real receipts returned; refusing to conclude")
        return 1
    result = analyze(notes)
    out = ROOT / "data" / "ops" / "source_bucket_analysis.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"n_evaluated": result["n_evaluated"], "table": result["table"],
                      "evaluator_table": result["evaluator_table"],
                      "metric_audit": result["metric_audit"]},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
