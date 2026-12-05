"""拿奖冲刺改动验收（2026-11-30，①-⑥）：全部离线/mock，不消耗配额。

可程序拒绝的反例：
  ① 核查站召回只增不减；source_quality_counts 正确；弱来源判定成立；
  ② 来源质量/域先验只作 tie-break，绝不压过更高 claim 分档的候选；
  ③ 弱来源只进诊断字段，不改 gate 判据；
  ④ feed 上限保护生效；eligibility 的剩余周提示出现；
  ⑤ 飞轮回执闭环 n<30 给 KEEP，且永不自动改 cap；
  ⑥ bonus 声明 27B 双档合规（见 verify_bonus_declaration.py）。
"""
import os
import sys
from pathlib import Path
from unittest import mock

import dotenv

ROOT = Path(__file__).resolve().parents[2]
dotenv.load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "src"))

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def main() -> int:
    print("=== ① 来源二次攻坚 ===")
    from note_writer.research import (
        ResearchResult,
        SourceItem,
        site_probe_query,
        source_quality_counts,
    )

    srcs = [
        SourceItem(url="https://www.snopes.com/fact-check/x"),
        SourceItem(url="https://www.the-independent.com/news/x"),
        SourceItem(url="https://en.wikipedia.org/wiki/X"),
        SourceItem(url="https://randomblog.example.com/x"),
    ]
    fc, auth, weak = source_quality_counts(srcs)
    check("核查站命中=1", fc == 1, str(fc))
    check("权威媒体命中=1", auth == 1, str(auth))
    check("有权威源则非弱来源", weak is False)
    fc2, auth2, weak2 = source_quality_counts(srcs[2:])
    check("全弱源被正确标记", weak2 is True and fc2 == 0 and auth2 == 0)
    check("空来源不算弱（无来源由 gate 处理）",
          source_quality_counts([])[2] is False)
    r = ResearchResult(urls=[s.url for s in srcs], sources=srcs,
                       factcheck_hits=fc, authoritative_hits=auth)
    check("authority_score 可计算（核查站2+权威1）", r.authority_score == 3, str(r.authority_score))
    check("site query 含限定符", "site:snopes.com" in site_probe_query("hello world"))
    check("site query 含原 query", "hello world" in site_probe_query("hello world"))

    # site 增量只增不减（mock 检索）
    from note_writer.research import research_urls

    calls = []

    def fake_fetch(_url, params, _headers, _timeout):
        q = params.get("q", "")
        calls.append(q)
        if "site:snopes.com" in q:
            # 夹具 URL/title 必须与实际 post 查询相关，否则会被
            # RELEVANCE_FILTER_INCREMENTAL 正确挡掉（该过滤不因测试放宽）。
            return ('<div class="web-result"><a class="result__a" '
                    'href="/l/?uddg=https%3A%2F%2Fwww.snopes.com%2Ffact-check%2F'
                    'el-sayed-hijab-report">Snopes on El-Sayed hijab report</a></div>')
        if q.endswith(" fact check"):
            return ""
        return ('<div class="web-result"><a class="result__a" '
                'href="/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FY">W</a></div>')

    res = research_urls("Abdul El-Sayed ordered hijabs report", web_fetch=fake_fetch,
                        url_probe=lambda _u: True, run_xurl=lambda _c: {})
    urls = [s.url for s in res.sources]
    check("主 query 来源保留", any("wikipedia.org" in u for u in urls), str(urls))
    check("site 增补核查站", any("snopes.com" in u for u in urls), str(urls))
    check("site query 被记入", any("site:snopes.com" in q for q in res.queries))
    check("统计反映增补", res.factcheck_hits == 1 and res.authoritative_hits == 0,
          f"fc={res.factcheck_hits} auth={res.authoritative_hits}")

    print("\n=== ② 来源质量只作 tie-break ===")
    import main as main_mod
    from data_models import ProposedMisleadingNote

    def note(text: str, authority: int, prior: float = -1.0):
        n = ProposedMisleadingNote(post_id="p1", note_text=text, misleading_tags=[])
        n.source_authority = authority
        # domain prior 由 _note_domain_prior 从 URL 算，这里用 mock 控制
        return n

    ctx = {"run_id": "r", "log_path": str(ROOT / "note-writer" / "data" / "ops" / "events.jsonl"),
           "url_gate_mode": "admission", "candidates": 2}

    def fake_gate(text, post_id, **kwargs):
        from note_writer.gate import GateResult
        scores = {"LOW_AUTHORITY_HIGH_SCORE": 0.9, "HIGH_AUTHORITY_LOW_SCORE": 0.8}
        return GateResult(True, "passed", claim_opinion_score=scores[text])

    notes = [note("LOW_AUTHORITY_HIGH_SCORE", 0), note("HIGH_AUTHORITY_LOW_SCORE", 6)]
    with mock.patch.object(main_mod, "gate", side_effect=fake_gate), \
         mock.patch.object(main_mod, "_note_domain_prior", return_value=-1.0), \
         mock.patch.object(main_mod, "_log"):
        best, _ = main_mod._best_gated_candidate(notes, "p1", ctx)
    check("高分候选不被高权威低分候选压过",
          best.note_text == "LOW_AUTHORITY_HIGH_SCORE", best.note_text)

    # 同分档内：来源质量胜出
    def fake_gate2(text, post_id, **kwargs):
        from note_writer.gate import GateResult
        scores = {"WEAK": 0.80, "STRONG": 0.81}
        return GateResult(True, "passed", claim_opinion_score=scores[text])

    notes2 = [note("WEAK", 0), note("STRONG", 6)]
    with mock.patch.object(main_mod, "gate", side_effect=fake_gate2), \
         mock.patch.object(main_mod, "_note_domain_prior", return_value=-1.0), \
         mock.patch.object(main_mod, "_log"):
        best2, _ = main_mod._best_gated_candidate(notes2, "p1", ctx)
    check("同分档内来源质量胜出", best2.note_text == "STRONG", best2.note_text)

    # 2026-12-01 纠错结构 tie-break（真实回执：明确纠错 83.3% vs 空泛否定 0%）
    from note_writer.text_features import correction_signal

    check("明确纠错信号=1", correction_signal("X is not Y; according to A, it is Z") == 1)
    check("空泛否定信号=-1", correction_signal("The claim is not supported") == -1)
    check("中性信号=0", correction_signal("A neutral paraphrase") == 0)

    def fake_gate3(text, post_id, **kwargs):
        from note_writer.gate import GateResult
        scores = {"The claim is not supported": 0.80,
                  "X is not Y; according to A, it is Z": 0.81}
        return GateResult(True, "passed", claim_opinion_score=scores[text])

    notes3 = [note("The claim is not supported", 0),
              note("X is not Y; according to A, it is Z", 0)]
    with mock.patch.object(main_mod, "gate", side_effect=fake_gate3), \
         mock.patch.object(main_mod, "_note_domain_prior", return_value=-1.0), \
         mock.patch.object(main_mod, "_log"):
        best3, _ = main_mod._best_gated_candidate(notes3, "p1", ctx)
    check("同分档内明确纠错胜出", "not Y" in best3.note_text, best3.note_text)

    # 高分候选不能被"纠错信号"压过（信号只在同 0.1 分档内生效）
    def fake_gate4(text, post_id, **kwargs):
        from note_writer.gate import GateResult
        scores = {"VAGUE_BUT_MUCH_HIGHER": 0.95,
                  "X is not Y; according to A, it is Z": 0.80}
        return GateResult(True, "passed", claim_opinion_score=scores[text])

    notes4 = [note("VAGUE_BUT_MUCH_HIGHER", 0),
              note("X is not Y; according to A, it is Z", 0)]
    with mock.patch.object(main_mod, "gate", side_effect=fake_gate4), \
         mock.patch.object(main_mod, "_note_domain_prior", return_value=-1.0), \
         mock.patch.object(main_mod, "_log"):
        best4, _ = main_mod._best_gated_candidate(notes4, "p1", ctx)
    check("高分候选不被纠错信号压过",
          best4.note_text == "VAGUE_BUT_MUCH_HIGHER", best4.note_text)

    check("无 URL 域先验为 -1", main_mod._note_domain_prior("no url here") == -1.0)

    print("\n=== ③ 弱来源诊断不改判据 ===")
    from data_models import NoteResult
    nr = NoteResult(weak_sources_only=True, source_authority=0)
    check("NoteResult 默认其他 provider 不受影响",
          NoteResult().source_authority == 0 and NoteResult().weak_sources_only is False)
    check("弱来源字段可携带", nr.weak_sources_only is True)
    pn = ProposedMisleadingNote(post_id="p", note_text="t", misleading_tags=[],
                                source_authority=6, weak_sources_only=True)
    check("best-of-N 实际携带来源字段的候选对象字段存在",
          pn.source_authority == 6 and pn.weak_sources_only is True)

    print("\n=== ④ feed 上限与节奏提示 ===")
    check("feed 上限保护", main_mod.feed_target(15, 0.1) <= int(os.getenv("MAX_FEED_POSTS", "200")))
    from datetime import date

    from ops import eligibility, quota
    st = quota.QuotaState()
    line = eligibility.format_line(st, date(2026, 12, 14), cap=15)
    check("计分期周节奏提示出现", "week 1/8" in line and "weeks_left=" in line,
          line[:160])
    line_pre = eligibility.format_line(st, date(2026, 11, 30), cap=15)
    check("计分期外提示开始时间", "starts 2026-12-12" in line_pre)

    print("\n=== ⑤ 飞轮回执闭环 ===")
    from ops.refresh_flywheel import advise_from_fetched

    notes = [{"test_result": {"evaluation_outcome": [{"evaluator_score_bucket": "HIGH"}]}}]
    d = advise_from_fetched(notes, current_cap=15)
    check("样本不足 KEEP", d["action"] == "KEEP", d["action"])
    check("不自动改 cap", d["requires_human_confirmation"] is True)
    check("标注代理非 CRH", d["proxy"] is True and "PROXY" in d["note"])

    # 真实口径缺陷防复发（2026-11-30）：恒 HIGH 的合规维度不得抬高 cap 决策。
    from ops.flywheel import quality_from_notes, quality_note_only

    mixed_notes = [{"test_result": {"evaluation_outcome": [
        {"evaluator_type": "ClaimOpinion", "evaluator_score_bucket": "MEDIUM"},
        {"evaluator_type": "HarassmentAbuse", "evaluator_score_bucket": "HIGH"},
        {"evaluator_type": "UrlValidity", "evaluator_score_bucket": "HIGH"},
    ]}}]
    q_note, n_note = quality_note_only(mixed_notes)
    q_all, n_all = quality_from_notes(mixed_notes)
    check("决策口径只看 ClaimOpinion", q_note == 0.5 and n_note == 1,
          f"q={q_note} n={n_note}")
    check("混合口径仅作对照", abs(q_all - 0.8333) < 0.001 and n_all == 3,
          f"q={q_all} n={n_all}")
    d2 = advise_from_fetched(mixed_notes, current_cap=15)
    check("gap 被显式报告", d2["metric_gap"] is not None
          and d2["metric_gap"] > 0.3, str(d2.get("metric_gap")))
    check("决策口径字段写明", "ClaimOpinion" in d2["decision_metric"])
    check("样本不足不因合规维度虚高而 RAISE",
          d2["action"] in ("KEEP", "LOWER") and "n=1" in d2["basis"],
          f"{d2['action']}: {d2['basis']}")

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
