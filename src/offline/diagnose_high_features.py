"""用全部真实 evaluator 回执做 High vs Medium 的差分特征统计。

2026-12-01 新增。动机：今日 4 High / 3 Medium 初看有三个差异假设
（多源交叉 / 明确替换事实 / 权威名单不全），但 7 条样本不足以定策略。
本脚本对**全部已评分 note**（历史 17 + 今日 7 = 24）统计特征与分桶的相关性，
只报相关、不作因果；样本量显式标注。

特征定义（全部可从 note 文本客观计算，不靠主观判断）：
  * n_sources：note 中不同外部 URL 数（>=2 视为多源交叉）
  * explicit_correction：含 "not X ... it is / but / instead" 式明确替换，
    或 "not ...; according to" 结构；区别于 "not supported / no evidence" 否定式
  * vague_negation：含 "not supported / inaccurate / no cause ... revealed" 等空泛否定
  * authority_hit：来源命中 research.py 的核查站/权威名单
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from note_writer.research import _AUTHORITATIVE_HOSTS, _FACTCHECK_HOSTS
from note_writer.text_features import correction_features

SNAPSHOT = ROOT / "data" / "ops" / "source_bucket_analysis.json"


def authority_hit(hosts: list[str]) -> bool:
    for h in hosts:
        low = h.lower()
        if any(x in low for x in _FACTCHECK_HOSTS) or any(x in low for x in _AUTHORITATIVE_HOSTS):
            return True
    return False


def featurize(text: str, hosts: list[str]) -> dict:
    cf = correction_features(text)
    return {
        # 用 hosts（来自完整 note 文本）而非截断的 text，避免多源被误判为单源。
        "n_sources": len({h for h in (hosts or []) if h}),
        "explicit_correction": cf["explicit_correction"],
        "vague_negation": cf["vague_negation"],
        "authority_hit": authority_hit(hosts or []),
    }


def rate(rows: list[dict], key: str) -> str:
    hi = sum(1 for r in rows if r["bucket"] == "HIGH")
    return f"{hi}/{len(rows)}={hi / len(rows):.3f}" if rows else "n=0"


def main() -> int:
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    rows = []
    for d in snap.get("detail", []):
        f = featurize(d.get("text", ""), d.get("hosts", []))
        f["bucket"] = d["bucket"]
        f["post_id"] = d.get("post_id")
        rows.append(f)

    print(f"total scored notes: {len(rows)}")
    print(f"overall HIGH rate: {rate(rows, 'all')}\n")

    for feat in ("n_sources", "explicit_correction", "vague_negation", "authority_hit"):
        print(f"=== {feat} ===")
        if feat == "n_sources":
            groups = {"1 source": [r for r in rows if r[feat] <= 1],
                      ">=2 sources": [r for r in rows if r[feat] >= 2]}
        else:
            groups = {"YES": [r for r in rows if r[feat]],
                      "NO": [r for r in rows if not r[feat]]}
        for label, grp in groups.items():
            print(f"  {label:12s} HIGH={rate(grp, feat)}  (n={len(grp)})")
        print()

    # 交叉：多源 AND 明确纠错
    combo = [r for r in rows if r["n_sources"] >= 2 and r["explicit_correction"]]
    print("=== 多源 AND 明确纠错 ===")
    print(f"  HIGH={rate(combo, 'combo')} (n={len(combo)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
