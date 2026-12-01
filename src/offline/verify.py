"""独立验证脚本：对 L0/L3/L4 组件做可判定的验收测试。

纪律：每条测试有明确的通过/失败条件，程序可拒绝。不复用之前的结果。
运行：PYTHONPATH=src python src/offline/verify.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from note_writer.gate import count_chars, gate
from note_writer.signals import get_signals

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"[{'PASS' if condition else 'FAIL'}] {name}  {detail}")


def main():
    print("=== L0 信号验收 ===")
    s = get_signals()
    check("signals.json 可加载", bool(s), f"keys={list(s.keys())[:4]}")
    dom = s.get("S1_domain_whitelist", {})
    check("S1 域名白名单非空", len(dom) > 0, f"count={len(dom)}")
    check("S1 域名带样本量", all("n" in v and "smoothed_rate" in v for v in list(dom.values())[:10]))
    topics = s.get("S2_topic_priors", {})
    check("S2 话题先验非空", len(topics) > 0, f"count={len(topics)}")
    shots = s.get("S4_fewshot", {})
    check("S4 few-shot 分桶非空", len(shots) > 0, f"buckets={len(shots)}")
    check("S4 样例含 URL", all(
        any(u.startswith("http") for u in item.get("urls", []))
        for bucket in shots.values() for item in bucket[:3]
    ))

    print("\n=== L3 字数校验（URL 不计） ===")
    sample = "This video is from a 2019 protest, not today's event. https://example.com/a?b=1"
    n = count_chars(sample)
    check("字数排除 URL", n < 60, f"count={n} (raw len={len(sample)})")
    long_text = "A" * 281
    check("超长文本被识别", count_chars(long_text) == 281, f"count={count_chars(long_text)}")

    print("\n=== L4 闸门验收 ===")
    g_empty = gate("", "123")
    check("空文本被拒绝", not g_empty.passed, g_empty.reason)
    g_no_url = gate("A" * 100, "123", context_text="A" * 100)
    check("无 URL 被拒绝", not g_no_url.passed and g_no_url.url_valid is False, g_no_url.reason)
    g_long = gate("A" * 300 + " https://example.com", "123")
    check("超 280 字符被拒绝", not g_long.passed, g_long.reason)
    # URL 校验：不可达域名应被拒绝（真实网络请求）
    g_bad = gate("Claim here. https://this-domain-does-not-exist-xyzzy12345.invalid/x", "123",
                 context_text="Claim here.")
    check("死链被拒绝", not g_bad.passed, g_bad.reason)

    print("\n=== L0-ratings 信号验收（本轮新增） ===")
    s5 = s.get("S5_rating_calibration", {})
    check("S5 ratings 信号已构建", bool(s5), f"keys={list(s5.keys())[:4]}")
    hr = s5.get("helpful_rate", {})
    check("S5 helpful 率分布有区分力",
          hr.get("n", 0) > 1000 and 0 < hr.get("p25", 0) < hr.get("median", 0) < hr.get("p75", 1) <= 1,
          f"p25={hr.get('p25')} med={hr.get('median')} p75={hr.get('p75')}")
    rpn = s5.get("ratings_per_note", {})
    check("S5 每注记评分量足够（过 5 评分门槛）", rpn.get("p75", 0) >= 5, f"p75={rpn.get('p75')}")
    s6 = s.get("S6_nothelpful_combos", [])
    check("S6 NotHelpful 组合指纹非空", len(s6) > 0, f"combos={len(s6)}")
    check("S6 组合标签合法", all(
        isinstance(c.get("tags"), list) and len(c["tags"]) > 0 and c.get("count", 0) > 0
        for c in s6[:10]
    ))
    s7 = s.get("S7_helpful_reasons", {}).get("hit_rate_among_helpful", {})
    check("S7 helpful 理由命中率有效",
          len(s7) > 0 and any(0 < v <= 1 for v in s7.values()),
          f"unbiased={s7.get('helpfulUnbiasedLanguage')} addresses={s7.get('helpfulAddressesClaim')}")

    print("\n=== L3 ratings 约束注入 ===")
    from note_writer.write_note import _get_prompt_for_note_writing, _rating_constraints
    rules = _rating_constraints()
    check("写作提示含 ratings 派生的可执行约束", len(rules) > 50 and "neutral" in rules.lower(),
          f"rules_chars={len(rules)}")
    prompt = _get_prompt_for_note_writing("test post text", "")
    check("提示词含官方 quality bar（双保险）",
          "OFFICIAL QUALITY BAR" in prompt and "high-quality sources" in prompt
          and "unbiased" in prompt and "unhelpful trait" in prompt,
          f"prompt_chars={len(prompt)}")

    print("\n=== L0 信号质量（本轮数据） ===")
    meta = s.get("meta", {})
    check("数据来源标注合规", "no foundation model training" in meta.get("compliance", "").lower())
    check("记录了真实表头修正", "REAL tsv headers" in meta.get("header_note", ""))
    crh = meta.get("crh_m_count", 0)
    check("CRH 标签数量合理", 300000 < crh < 400000, f"crh_m_count={crh}")

    print("\n=== 总结 ===")
    print(f"PASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
