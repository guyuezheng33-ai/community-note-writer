"""Independent acceptance suite for the ops layer and the reinforced gate.

Every assertion is decidable by a program. Explicit negative cases (things that
MUST be rejected) are marked 反例 and must fail the run if they stop being
rejected.

Run: PYTHONPATH=src python src/offline/verify_ops.py
"""
import os
import sys
import tempfile
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from note_writer import gate as gate_mod
from ops import admission, quota, telemetry, withdraw

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def note(co="high", uv="high", ha="high"):
    def outcome(et, b):
        return {"evaluator_type": et, "evaluator_score_bucket": b}
    return {"test_result": {"evaluation_outcome": [
        outcome("ClaimOpinion", co), outcome("UrlValidity", uv),
        outcome("HarassmentAbuse", ha),
    ]}}


def main():
    tmp = tempfile.mkdtemp(prefix="verify_ops_")

    # ---------------- admission: exact boundaries ----------------
    print("=== 准入窗口（官方四条硬指标） ===")
    check("50 条全 high 达标", admission.compute([note() for _ in range(50)]).passed)
    check("反例：14/50 claim high=28% 被拒",
          not admission.compute([note("high") for _ in range(14)] +
                               [note("medium") for _ in range(36)]).passed)
    check("边界：15/50 claim high=30% 通过",
          admission.compute([note("high") for _ in range(15)] +
                           [note("medium") for _ in range(35)]).passed)
    check("反例：16/50 claim low=32% 被拒",
          not admission.compute([note("low") for _ in range(16)] +
                               [note("medium") for _ in range(34)]).passed)
    check("反例：47/50 url high=94% 被拒",
          not admission.compute([note() for _ in range(47)] +
                               [note("medium", "low", "high") for _ in range(3)]).passed)
    check("反例：48/50 harassment high=96% 被拒",
          not admission.compute([note() for _ in range(48)] +
                               [note("medium", "high", "low") for _ in range(2)]).passed)
    check("边界：49/50 harassment high=98% 通过",
          admission.compute([note() for _ in range(49)] +
                           [note("medium", "high", "low")]).passed)

    ten_high = [note() for _ in range(10)]
    r_obs = admission.compute(ten_high, denominator_mode="observed")
    r_full = admission.compute(ten_high, denominator_mode="full_window")
    check("不足 50 条时 observed 分母=实际条数", r_obs.checks[0].denominator == 10 and r_obs.passed)
    check("反例：full_window 保守口径下 10 条全 high 仍不达标",
          r_full.checks[0].denominator == 50 and not r_full.passed,
          f"claim_high={r_full.checks[0].actual}%")
    try:
        admission.compute([], denominator_mode="bogus")
        check("反例：非法分母口径被拒", False)
    except ValueError:
        check("反例：非法分母口径被拒", True)

    all_low = admission.compute([note("low", "low", "low") for _ in range(50)])
    k = admission.high_shortfall(all_low)
    check("全 low 窗口需 49 条全 high 才达标（窗口滚动数学）", k == 49, f"got={k}")
    sim48 = admission.simulate_append(all_low, [admission.NoteVector.all_high()] * 48)
    sim49 = admission.simulate_append(all_low, [admission.NoteVector.all_high()] * 49)
    check("反例：追加 48 条仍不达标", not sim48.passed)
    check("追加 49 条达标", sim49.passed)
    budget = admission.submission_budget(all_low)
    check("预算报告含保守口径与随机抽取说明",
          "conservative" in budget and "after_one_all_high" in budget
          and "random admission" in budget["note"])
    check("evaluator 类型别名兼容",
          admission.note_vector({"test_result": {"evaluation_outcome": [
              {"evaluator_type": "claim_opinion", "evaluator_score_bucket": "high"}]}}).claim == "high")
    pending = admission.compute([{"test_result": {}} for _ in range(3)])
    check("无 evaluator 结果的 note 计入 pending 且不达标",
          pending.pending == 3 and not pending.passed)

    # ---------------- quota ----------------
    print("\n=== 配额与幂等 ===")
    check("竞赛硬上限 65 不可被配置绕过", quota.effective_cap(999) == 65)
    check("新 writer 阶段可下调到 10", quota.effective_cap(10) == 10)
    s = quota.QuotaState()
    day1 = datetime(2026, 11, 20, tzinfo=UTC)
    day2 = datetime(2026, 11, 21, tzinfo=UTC)
    for i in range(65):
        quota.record(s, f"p{i}", now=day1)
    ok, why = quota.can_submit(s, "p66", now=day1)
    check("反例：第 66 条被 65/day 硬上限拒绝", not ok and "daily_cap" in why, why)
    ok, why = quota.can_submit(s, "p1", now=day2)
    check("反例：已写过的 post 跨天仍被拒", not ok and why == "duplicate_post", why)
    check("跨天配额重置", quota.can_submit(s, "p66", now=day2)[0])
    check("UTC 日界计算正确", quota.utc_day(day1) == "2026-11-20")
    check("周计数可用于领奖门槛检查", quota.weekly_counts(s).get("2026-W47") == 65)
    check("merge_seen 只新增未知 id", quota.merge_seen(s, ["p1", "new-x"]) == 1)
    s2 = quota.QuotaState()
    check("reserve 占住名额", quota.reserve(s2, "q1", now=day1)[0])
    check("反例：同一 post 并发二次 reserve 被拒",
          not quota.reserve(s2, "q1", now=day1)[0])
    quota.release(s2, "q1")
    check("release 后可重新 reserve", quota.reserve(s2, "q1", now=day1)[0])
    quota.commit(s2, "q1", now=day1)
    check("commit 后该 post 永久去重",
          not quota.can_submit(s2, "q1", now=day1)[0] and "q1" not in s2.reserved)
    sp = os.path.join(tmp, "state.json")
    quota.save(s2, sp)
    loaded = quota.load(sp)
    check("状态文件往返一致", loaded.to_dict() == s2.to_dict())
    quota.prune(loaded, today="2026-11-20", keep_days=1)
    check("prune 不清除 seen（幂等性不丢失）", "q1" in loaded.seen)

    # ---------------- telemetry ----------------
    print("\n=== 成本审计（write-up 硬要求） ===")
    lp = os.path.join(tmp, "events.jsonl")
    base = {"run_id": "r1", "stage": "gate", "post_id": "p1", "provider": "xai", "model": "grok-4.3"}
    telemetry.log_event(lp, **base, decision="gated", input_tokens=100, output_tokens=20)
    telemetry.log_event(lp, **{**base, "stage": "llm"}, decision="note",
                        input_tokens=900, output_tokens=80)
    stats = telemetry.summarize(telemetry.read_events(lp))
    check("审计日志聚合 token 数正确",
          stats["input_tokens"] == 1000 and stats["output_tokens"] == 100)
    check("未配单价时不编造美元金额",
          stats["estimated_cost_usd"] is None and not stats["unit_prices_configured"])
    os.environ["NOTE_USD_PER_1K_INPUT"] = "0.001"
    os.environ["NOTE_USD_PER_1K_OUTPUT"] = "0.002"
    check("配置单价后金额可计算",
          abs(telemetry.usd_cost(1000, 1000) - 0.003) < 1e-9)
    del os.environ["NOTE_USD_PER_1K_INPUT"], os.environ["NOTE_USD_PER_1K_OUTPUT"]
    # 2026-11-26：机制从"整条拒写"改为"脱敏后写入"——整条拒写会让审计链在
    # 帖子谈到 API key 时出现空洞（best-of-N 的候选事件静默消失）。
    secret_event = telemetry.log_event(lp, run_id="r1", stage="gate", post_id="p1",
                                       provider="x", model="m",
                                       api_key="sk-TEST-DUMMY-NOT-A-REAL-KEY-000000")
    with open(lp, encoding="utf-8") as fh:
        raw_log = fh.read()
    check("疑似密钥被脱敏，而不是整条丢弃",
          secret_event.get("_redacted") is True and "sk-TEST" not in str(secret_event))
    check("反例：落盘文件不得出现密钥原文", "sk-TEST" not in raw_log)
    try:
        telemetry.log_event(lp, stage="gate", post_id="p")
        check("反例：缺必填字段被拒", False)
    except ValueError:
        check("反例：缺必填字段被拒", True)

    # ---------------- gate ----------------
    print("\n=== 闸门强化 ===")
    # 2026-11-28 起 grounding fail-closed：gate 调用必须带 context_text。
    check("无 URL 拒绝", gate_mod.gate("A" * 50, "123", context_text="A" * 50).url_valid is False)
    check("反例：明确辱骂措辞被 tone gate 拒绝",
          not gate_mod.screen_tone("The author is an idiot. https://example.com").ok)
    neutral = gate_mod.screen_tone("According to the archive, the photo dates to 2019. https://example.com")
    check("中性 note 不被 tone gate 误杀", neutral.ok, f"warnings={neutral.warnings}")
    check("大写喊叫仅告警不拦截",
          gate_mod.screen_tone("NASA REPORT SHOWS DATA HERE https://example.com").ok)

    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=0.9):
        g = gate_mod.gate("A factual correction. https://example.com", "123",
                          min_claim_score=0.5, context_text="A factual correction.")
    check("URL 200 + 高分 note 通过闸门", g.passed, g.reason)
    check("闸门记录 URL 明细与评估可用性",
          len(g.url_detail) == 1 and g.evaluation_available is True)

    with mock.patch.object(gate_mod, "_probe", return_value=404), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=0.9):
        g = gate_mod.gate("A factual correction. https://example.com", "123",
                          context_text="A factual correction.")
    check("反例：非 200 URL 被拒且不会走到 evaluate_note",
          not g.passed and g.url_valid is False)

    # ---- coverage-first：软目标 + 硬底线（2026-11-28） ----
    ctx_text = "The archive shows the photo dates to 2019."
    note_txt = "The photo dates to 2019. https://example.com"
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=-2.0):
        g = gate_mod.gate(note_txt, "123", min_claim_score=-1.5, context_text=ctx_text)
    check("低于软目标(-1.5)高于硬底线(-2.5)不再跳过，标记 below_target",
          g.passed and g.below_target is True, g.reason)
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=-3.5):
        g = gate_mod.gate(note_txt, "123", min_claim_score=-1.5, context_text=ctx_text)
    check("反例：低于硬底线(-2.5)的明确差 note 仍被拒", not g.passed and "hard floor" in g.reason)
    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=0.9):
        g = gate_mod.gate(note_txt, "123", min_claim_score=-1.5, context_text=ctx_text)
    check("高于软目标的 note 正常通过且 below_target=False",
          g.passed and g.below_target is False)
    g = gate_mod.gate(note_txt, "123", context_text=None)
    check("反例：无上下文 grounding fail-closed 拒绝",
          not g.passed and "fail-closed" in g.reason)

    # ---- admission URL 口径：只认 200 ----
    with mock.patch.object(gate_mod, "_probe", return_value=405):
        ok_adm, _ = gate_mod.verify_urls("see https://example.com/a", mode="admission")
        ok_live, _ = gate_mod.verify_urls("see https://example.com/a", mode="live")
    check("反例：405 拒 bot 页面在 admission 口径被拒", not ok_adm)
    check("live 口径仍容忍拒 bot 页面（不丢真实来源）", ok_live)
    with mock.patch.object(gate_mod, "_probe", return_value=200):
        ok_adm2, _ = gate_mod.verify_urls("see https://example.com/a", mode="admission")
    check("admission 口径 200 通过", ok_adm2)

    with mock.patch.object(gate_mod, "_probe", return_value=200), \
         mock.patch.object(gate_mod, "run_xurl", side_effect=RuntimeError("api down")):
        score = gate_mod.evaluate_claim_opinion("text", "123")
        err = gate_mod.LAST_EVALUATION_ERROR
    check("evaluate_note 故障不阻断但被记录（不伪装成通过）",
          score is None and err is not None and "api down" in err, f"err={err}")

    with mock.patch.object(gate_mod, "_probe", return_value=200) as probe, \
         mock.patch.object(gate_mod, "evaluate_claim_opinion", return_value=0.9):
        a = gate_mod.check_urls("see https://example.com/a")
        _ok, detail = gate_mod.verify_urls("see https://example.com/a")
    check("check_urls 与 verify_urls 走同一份判据",
          a is True and detail[0][1] == 200 and probe.call_count >= 1)

    # ---------------- withdraw ----------------
    print("\n=== 撤回端点（默认不触发） ===")
    with mock.patch.object(withdraw, "run_xurl") as rx:
        out = withdraw.delete_note("n1")
    check("默认 dry-run，不调用 X API", out["dry_run"] and not rx.called)

    # ---------------- main wiring ----------------
    print("\n=== 主流程接线 ===")
    import main as m
    threshold = m.min_claim_score()
    check("MIN_CLAIM_SCORE 在 .env 加载后生效（修复静默配置失效）",
          isinstance(threshold, float), f"value={threshold}")
    # 2026-11-25 实测校准（POST /2/notes/evaluate 真实返回）：
    #   好事实 note：-0.89 / +1.02 ；差 note（观点/无关/空洞/无来源）：-5.80..-3.07
    # 阈值必须高于最好差 note 且低于最差好 note，否则会误杀好 note 或放进差 note。
    check("反例：阈值不得高到误杀实测好 note（-0.89）", threshold < -0.89,
          f"threshold={threshold}")
    check("反例：阈值不得低到放进实测差 note（-3.07）", threshold > -3.07,
          f"threshold={threshold}")

    cands = [SimpleNamespace(note_text="candidate A https://example.com"),
             SimpleNamespace(note_text="candidate B https://example.com")]
    scores = iter([0.42, 0.88])

    def fake_gate(text, post_id, min_claim_score=0.5, context_text=None, mode=None):
        return gate_mod.GateResult(True, "passed", claim_opinion_score=next(scores),
                                  url_valid=True, char_count=20)

    ctx = {"run_id": "r-test", "log_path": os.path.join(tmp, "main.jsonl")}
    with mock.patch.object(m, "gate", side_effect=fake_gate):
        best, best_g = m._best_gated_candidate(cands, "p1", ctx)
    check("best-of-N 选出 evaluate_note 最高分候选",
          best is cands[1] and abs(best_g.claim_opinion_score - 0.88) < 1e-9)

    st = quota.QuotaState()
    crash_state = quota.QuotaState()
    crash_state.reserved.append("z1")
    crash_path = os.path.join(tmp, "crash_state.json")
    quota.save(crash_state, crash_path)
    check("反例：in-flight 预留不持久化（重启后不会永久阻塞 post）",
          "z1" not in quota.load(crash_path).reserved)
    wctx = {"run_id": "r-test", "log_path": os.path.join(tmp, "w.jsonl"),
            "state": st, "lock": __import__("threading").Lock(),
            "candidates": 1, "allow_submit": True}
    fake_note = SimpleNamespace(note_text="x", post_id="p1")
    with mock.patch.object(m, "_draft_candidates", return_value=([fake_note], None)), \
         mock.patch.object(m, "_best_gated_candidate",
                           return_value=(fake_note, gate_mod.GateResult(True, "passed"))), \
         mock.patch.object(m, "submit_note", side_effect=RuntimeError("boom")):
        outcome = m._worker(SimpleNamespace(post=SimpleNamespace(post_id="p1")),
                            dry_run=False, test_mode=True, ctx=wctx)
    # 2026-12-05 改造三：提交失败的 outcome 由 "error" 改为 "rejected"（带 kind/status 记账），
    # 本检查的语义不变：失败不记成功、预留被释放、拒绝被记账。
    check("提交失败时释放配额预留（不吞掉名额）",
          outcome[0] == "rejected" and "p1" not in st.reserved and "p1" not in st.seen
          and len(st.rejections.get(quota.utc_day(), [])) == 1,
          f"outcome={outcome} reserved={st.reserved}")

    # attempted: refused/gated posts excluded from future feeds without
    # contaminating the submitted-only idempotency set.
    at = quota.QuotaState()
    check("mark_attempted 新增拒答 post", quota.mark_attempted(at, "refused-1") is True)
    check("mark_attempted 幂等（重复不新增）", quota.mark_attempted(at, "refused-1") is False)
    check("attempted 不污染 seen（拒答≠已提交）", "refused-1" not in at.seen)
    check("attempted 后仍可提交该 post（幂等语义不变）",
          quota.can_submit(at, "refused-1")[0] is True)
    quota.mark_attempted(at, "refused-2")
    apath = os.path.join(tmp, "attempted_state.json")
    quota.save(at, apath)
    check("attempted 状态往返一致", "refused-1" in quota.load(apath).attempted)
    quota.prune(quota.load(apath), today="2026-12-01", keep_days=1)
    check("prune 不清除 attempted（难帖不回流 Top-K）",
          "refused-1" in quota.load(apath).attempted)

    # malformed model JSON must degrade to error, not crash the run.
    from datetime import datetime as _dt

    from data_models import Post as _Post
    from data_models import PostWithContext as _PWC
    from note_writer import write_note as _wn
    _wp = _PWC(post=_Post(post_id="j1", author_id="a",
                          created_at=_dt.now(UTC), text="t", media=[]))
    for _payload, _label in (({}, "missing decision"),
                             ({"decision": "WRITE NOTE", "misleading_tags": []}, "no tags"),
                             ({"decision": "WRITE NOTE",
                               "misleading_tags": ["factual_error"]}, "no note_text")):
        with mock.patch.object(_wn, "get_grok_search_json_response", return_value=_payload):
            _r = _wn.research_post_and_write_note(_wp)
        check(f"畸形 JSON 降级为 error：{_label}",
              bool(_r.error) and _r.note is None and _r.refusal is None)

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
