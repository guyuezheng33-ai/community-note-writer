"""Orchestrator: fetch wide -> rank -> Top-K -> draft -> gate -> quota -> submit -> audit.

Official constraints enforced here (re-fetched from wsdmcup2027.github.io and
the AI Note Writer API overview this round):
  * PRIMARY metric: TOTAL CRH notes in the scoring period — "agents win by
    improving coverage"                             -> fetch wide, submit Top-K
  * fewer total notes is only tie-break 1           -> gates protect quota from
    clearly-bad notes (claim hard floor), not from volume; MIN_CLAIM_SCORE is
    a soft ranking target, no longer a skip threshold
  * one note per post, ever                         -> idempotency via quota.seen
  * 65 proposed notes per day, hard cap             -> quota.effective_cap()
  * 10/day for a new writer (set DAILY_NOTE_CAP=10 during admission)
  * prize eligibility: >=100 notes/week in >=6 of 8 scoring weeks
                                                    -> ops.eligibility status line
  * admission UrlValidity checks HTTP 200 per link  -> URL gate mode="admission"
    during test_mode; live mode tolerates alive-but-bot-blocked pages
  * fully automated, no per-note human input        -> every decision is in code
  * write-up must report operational costs          -> telemetry JSONL

Ranking stays on the validated selection_score (holdout Top-500 lift 2.177,
AUC 0.6379). A multiplicative expected-CRH reranker was built and REJECTED by
its pre-declared replay acceptance (K=1000 yield -1, see
src/offline/replay_coverage.py); the calibration infrastructure is kept for
live recalibration during the scoring period, not wired into ranking.

Default behaviour: N_CANDIDATES=1 and empty state => one draft per post, no
extra API calls beyond one notes_written sync. The shipped .env sets
N_CANDIDATES=3, i.e. three drafts per post scored by evaluate_note.
"""
import argparse
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import dotenv

from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from cnapi.submit_note import submit_note
from data_models import NoteResult, PostWithContext
from note_writer.gate import gate
from note_writer.write_note import research_post_and_write_note
from ops import eligibility, post_age, quota, telemetry

# load_dotenv() without an argument relies on a caller frame; give it an
# absolute path so config also works when main() is imported by a test.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
dotenv.load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def feed_target(cap: int | None = None, expected_yield: float | None = None) -> int:
    """填满当日 cap 所需的候选帖子数 = ceil(cap / yield)。

    yield 默认来自 EXPECTED_YIELD，是产品目标假设（不是实测）。真实产出率在
    RUN SUMMARY 里按本轮 dry+submitted/processed 打印，不混写成"实测 CRH"。
    这里只决定 fetch 多少帖子，不改 selection_score / _rank_posts 的任何判据。
    """
    limit = quota.effective_cap(cap)
    y = expected_yield if expected_yield is not None else float(os.getenv("EXPECTED_YIELD", "0.6"))
    y = min(max(y, 0.01), 1.0)
    target = math.ceil(limit / y)
    # ④ 上限保护：feed 拉太多只会拉回同一批已 seen/attempted 帖，徒增 API
    # 开销。官方 feed 单次实际可见量有上限，这里给一个保守产品上限。
    ceiling = _env_int("MAX_FEED_POSTS", 200)
    return min(target, ceiling)


def summarize_gated(outcomes: list[tuple]) -> Counter:
    """仅可观测：按失败原因给 gated 结果分类，不改变任何 gate 判据。

    2026-11-30 真实问题：末条配额只显示 "NO CANDIDATE PASSED GATE"，
    无法从 RUN SUMMARY 判断是 claim floor / grounding / URL / tone 中的哪一类，
    导致"0 产出"原因要翻审计日志才能定位。这里只做分类计数与原文打印。
    """
    buckets: Counter = Counter()
    for status, reason in outcomes:
        if status != "gated":
            continue
        r = str(reason or "").lower()
        if "claim_opinion" in r:
            buckets["claim_floor"] += 1
        elif "grounding" in r:
            buckets["grounding"] += 1
        elif "url check" in r:
            buckets["url"] += 1
        elif "tone gate" in r:
            buckets["tone"] += 1
        elif "char count" in r:
            buckets["char"] += 1
        else:
            buckets["other"] += 1
    return buckets


def min_claim_score() -> float:
    """SOFT target for candidate ranking (coverage-first, 2026-11-28).

    Calibrated 2026-11-25 from real POST /2/notes/evaluate responses:
      good factual notes (with source): -0.89 / +1.02
      opinion / irrelevant / no-source: -5.80 .. -3.07
    -1.5 sits above all observed bad notes with margin, below all good notes.
    Scores below this target no longer skip the post: they pass the gate with
    below_target=True and rank lower in best-of-N. Only the hard floor
    (gate.claim_hard_floor(), default -2.5) rejects clearly-bad notes.
    """
    return float(os.getenv("MIN_CLAIM_SCORE", "-1.5"))


def _state_path() -> str:
    return os.getenv("OPS_STATE_PATH", quota.DEFAULT_STATE_PATH)


def _log_path() -> str:
    return os.getenv("OPS_LOG_PATH", telemetry.DEFAULT_LOG_PATH)


# 单一配置映射表：记账模型名与启动 key 校验必须走同一份定义。
# 2026-11-30 真实 bug：openweight 是正式 bonus 路径，但这里缺分支，
# 导致 telemetry 把 qwen3.8-27b 记成 grok-4.3，且启动时错误校验 XAI_API_KEY。
# 未知 provider 仍沿用旧行为（xAI 默认），不改变既有失败语义。
_PROVIDER_SPECS = {
    "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "deepseek-flash"),
    "qwen": ("QWEN_API_KEY", "QWEN_MODEL", "qwen-plus"),
    "openweight": ("OPENWEIGHT_API_KEY", "OPENWEIGHT_MODEL", "qwen3.8-27b"),
}
_XAI_SPEC = ("XAI_API_KEY", "XAI_MODEL", "grok-4.3")


def _provider_spec(provider: str) -> tuple[str, str, str]:
    """返回 (key_env, model_env, default_model)；未知 provider 沿用 xAI 旧行为。"""
    return _PROVIDER_SPECS.get(provider, _XAI_SPEC)


def _provider_model() -> tuple:
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    _, model_var, default_model = _provider_spec(provider)
    return provider, os.getenv(model_var, default_model)


def _xurl_error_details(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        return ((exc.stdout or "") + (exc.stderr or "")).strip() or str(exc)
    return str(exc)


def _check_setup() -> None:
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    required_key = _provider_spec(provider)[0]
    if not os.getenv(required_key):
        sys.exit(
            f"{required_key} is not set (LLM_PROVIDER={provider}). "
            "Copy .env.example to .env and fill in the matching key."
        )
    from cnapi.xurl_util import resolve_xurl
    xurl_bin = resolve_xurl()
    if not shutil.which(xurl_bin) and not os.path.isfile(xurl_bin):
        sys.exit("xurl is not installed, or its folder is not on your PATH. See README step A.1.")


def selection_score(p: PostWithContext) -> float:
    """L1: continuous n_suggestions count (the signal present at selection time).

    Time-split holdout Top-500 CRH lift = 2.177 [1.92-2.48], AUC 0.6379
    (n=35,855, no future data) — see src/offline/verify_selector_product.py.
    The earlier 2.265 figure mixed future data and is retired; 1.185 measured
    the old binarised score (2*sugg>0 + 1*src>0), not this function.
    """
    return float(len(p.note_request_suggestions or []))


def _rank_posts(posts: list[PostWithContext]) -> list[PostWithContext]:
    return sorted(posts, key=selection_score, reverse=True)


def sync_seen_from_api(state: quota.QuotaState) -> int:
    """Reconcile with the authoritative notes_written record.

    Only test-mode notes are queried; during the official scoring period the
    local state is the primary record. A failure never blocks the run.
    """
    try:
        from check_scores import get_all_test_notes_written
        notes = get_all_test_notes_written()
        ids = [str((n.get("info") or {}).get("post_id") or "") for n in notes]
        return quota.merge_seen(state, [i for i in ids if i])
    except Exception as exc:  # noqa: BLE001 - 记录主流程外围异常，兜底不中断
        print(f"[warn] could not sync notes_written ({type(exc).__name__}); using local state only")
        return 0


def _log(ctx, stage, post_id, **fields) -> None:
    provider, model = _provider_model()
    try:
        event = telemetry.log_event(
            ctx["log_path"], run_id=ctx["run_id"], stage=stage,
            post_id=post_id, provider=provider, model=model, **fields,
        )
        # 同一客观事件镜像一份到可读 run.log（logging 门面）。
        from ops import runlog
        runlog.emit(event)
    except (ValueError, OSError) as exc:
        # Telemetry must never silently corrupt a run: surface it.
        print(f"[warn] telemetry write failed: {exc}")


def _draft_candidates(post: PostWithContext, n: int, ctx) -> tuple:
    """Return (candidate notes, first result). n=1 is the original behaviour."""
    import note_writer.llm_util as lu

    notes, first = [], None
    for i in range(max(1, n)):
        t0 = time.time()
        lu.LAST_USAGE.clear()
        result: NoteResult = research_post_and_write_note(post, candidate_index=i)
        decision = "note" if result.note else ("refusal" if result.refusal else "error")
        _log(ctx, "llm", post.post.post_id, candidate=i, decision=decision,
             latency_ms=round((time.time() - t0) * 1000, 1),
             input_tokens=lu.LAST_USAGE.get("input_tokens"),
             output_tokens=lu.LAST_USAGE.get("output_tokens"),
             note_text=(result.note.note_text if result.note else None),
             refusal=(result.refusal if result.refusal else None),
             # 可观测性：error 文本与来源质量此前完全没落盘，导致 6 条 error
             # 的真实原因、44 条拒答的来源覆盖都无法诊断。纯记录，不改判据。
             error=(result.error if decision == "error" else None),
             source_authority=result.source_authority,
             weak_sources_only=result.weak_sources_only)
        if first is None:
            first = result
        if result.note:
            notes.append(result.note)
    return notes, first


def _note_domain_prior(note_text: str) -> float:
    """note 内 URL 的历史 CRH 域先验均值；无 URL/未收录返回 -1.0。

    2026-11-30 新增：只在 claim 分档与来源质量都相同时作最后一级 tie-break。
    域先验来自公开数据集真实聚合（signals.domain_rate），不是本产品实测，
    不写进任何"实测 CRH"结论。
    """
    from note_writer.gate import URL_RE
    from note_writer.signals import domain_rate

    rates = [r for r in (domain_rate(u) for u in URL_RE.findall(note_text or "")) if r is not None]
    return sum(rates) / len(rates) if rates else -1.0


def _best_gated_candidate(notes, post_id: str, ctx, context_text: str | None = None):
    """Best-of-N: above-target candidates first, then highest evaluate_note score.

    MIN_CLAIM_SCORE is a ranking term here (soft target), not a skip threshold;
    the hard floor inside gate() already rejected clearly-bad drafts. A failing
    candidate is retried by the next draft in the same best-of-N batch; the post
    is skipped only when every candidate fails. Default N=1 => one call.

    ``context_text`` enables the numeric grounding gate (fail-closed when None).
    URL verdict mode comes from ctx["url_gate_mode"]: admission requires 200.

    Telemetry note: the ``candidate`` field here is the index inside ``notes``
    (drafts that actually produced a note), not the LLM call number — a refusal
    at slot 1 makes slot 2 appear as candidate 1. Both are logged separately.
    """
    target = min_claim_score()
    # 来源质量只作 tie-break：2026-11-30 真实回执显示 High 与核查站/权威来源
    # 高度相关。但绝不让它压过明显更高 claim 的候选，只在同一 0.1 分档内生效。
    band = float(os.getenv("SOURCE_TIE_BAND", "0.1") or 0.1)
    best, best_result, best_key = None, None, (False, float("-inf"), 0, float("-inf"))
    for i, candidate in enumerate(notes):
        g = gate(candidate.note_text, post_id, min_claim_score=target,
                 context_text=context_text, mode=ctx.get("url_gate_mode", "live"))
        _log(ctx, "gate", post_id, candidate=i, decision="passed" if g.passed else "gated",
             reason=g.reason, claim_score=g.claim_opinion_score,
             url_valid=g.url_valid, url_detail=g.url_detail, char_count=g.char_count,
             tone_ok=g.tone_ok, evaluation_available=g.evaluation_available,
             grounding_ok=g.grounding_ok, grounding_reason=g.grounding_reason,
             below_target=g.below_target,
             source_authority=getattr(candidate, "source_authority", 0),
             weak_sources_only=getattr(candidate, "weak_sources_only", False))
        if not g.passed:
            continue
        score = g.claim_opinion_score if g.claim_opinion_score is not None else -1.0
        authority = getattr(candidate, "source_authority", 0)
        # ② 逐 URL 的历史 CRH 域先验（signals.domain_rate，真实公开数据聚合）。
        # 只在来源质量也相同时生效；未收录域名返回 None → 用 -1 排在所有已知
        # 域名之后，绝不给未知来源额外加分。全局 note_intercept 仅作对照，
        # 它没有逐帖信号，不接入排序（不伪造）。
        domain_prior = _note_domain_prior(candidate.note_text)
        # 2026-12-01 新增纠错结构 tie-break：真实回执差分显示「明确纠错」
        # HIGH 83.3% vs 空泛否定 0%。只在同分数档内生效，绝不压过更高分候选；
        # 不新增 gate 拦截、不放宽阈值。诊断与排序共用 text_features 定义。
        from note_writer.text_features import correction_signal
        corr = correction_signal(candidate.note_text)
        key = (score >= target, math.floor(score / band) if band > 0 else score,
               corr, authority, domain_prior, score)
        if key > best_key:
            best, best_result, best_key = candidate, g, key
    return best, best_result


def _worker(post: PostWithContext, dry_run: bool = False, test_mode: bool = True, ctx=None):
    post_id = post.post.post_id
    lines = ["\n" + "-" * 20, f"Post: {post_id}", "-" * 20]
    if ctx is None:
        ctx = {"run_id": telemetry.new_run_id(), "log_path": _log_path(),
               "state": quota.QuotaState(), "lock": threading.Lock(),
               "candidates": 1, "allow_submit": True,
               "url_gate_mode": "admission" if test_mode else "live"}

    n = ctx.get("candidates", 1)
    notes, first = _draft_candidates(post, n, ctx)

    if not notes:
        if first and first.error:
            lines.append(f"\n*ERROR:* {first.error}")
        if first and first.refusal:
            lines.append(f"\n*REFUSAL:* {first.refusal}")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="skip",
             reason=(first.refusal or first.error or "no note") if first else "no result")
        with ctx["lock"]:
            quota.mark_attempted(ctx["state"], post_id)
        return ("skip", (first.refusal or first.error or "no note") if first else "no result")

    note, g = _best_gated_candidate(
        notes, post_id, ctx,
        context_text=(first.context_description if first else None),
    )
    lines.append(f"\n*NOTE:*\n  {note.note_text if note else ''}\n" if note else "\n*NO CANDIDATE PASSED GATE*\n")
    if g:
        lines.append(f"\n*GATE:* passed={g.passed} reason={g.reason} "
                     f"claim_score={g.claim_opinion_score} chars={g.char_count}\n")
    if note is None:
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="gated", reason=g.reason if g else "no candidate")
        with ctx["lock"]:
            quota.mark_attempted(ctx["state"], post_id)
        return ("gated", g.reason if g else "no candidate")

    if dry_run:
        lines.append("\n*DRY RUN - not submitted*\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="dry", claim_score=g.claim_opinion_score)
        return ("dry", "")

    # Reserve under the lock so concurrent workers cannot both pass the cap.
    state, lock = ctx["state"], ctx["lock"]
    with lock:
        ok, reason = quota.reserve(state, post_id) if ctx.get("allow_submit", True) else (True, "ok")
    if not ok:
        lines.append(f"\n*SKIPPED BY QUOTA/IDEMPOTENCY*: {reason}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="blocked", reason=reason)
        return ("blocked", reason)

    try:
        response = submit_note(note=note, test_mode=test_mode, verbose_if_failed=False)
        note_id = response["data"]["id"]
        with lock:
            quota.commit(state, post_id)
        lines.append(f"\n*SUCCESSFULLY SUBMITTED NOTE*  id={note_id}\n")
        print("".join(lines) + "\n")
        # Engagement is observation-only telemetry: attached to the submitted
        # event for later CRH correlation. Never read back into selection/gate.
        _log(ctx, "submit", post_id, decision="submitted", note_id=note_id,
             claim_score=g.claim_opinion_score, test_mode=test_mode,
             engagement=getattr(post.post, "engagement", None))
        return ("submitted", "")
    except Exception as exc:  # noqa: BLE001 - 报告生成外围兜底，避免单条坏数据中断
        with lock:
            quota.release(state, post_id)
        detail = _xurl_error_details(exc)
        lines.append(f"\n*ERROR SUBMITTING NOTE*: {detail}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="error", reason=detail[:300])
        return ("error", detail)


def write_run_report(stats, outcomes, run_id, log_path, out_dir=None, input_zips=None):
    """Render measured run stats into a Markdown + HTML report under data/ops/report/."""
    from offline.ingest import digest_snapshot
    from report.render import render_report_html, render_run_report
    out_dir = out_dir or os.path.join(_PROJECT_ROOT, "data", "ops", "report")
    os.makedirs(out_dir, exist_ok=True)
    meta = {"run_id": run_id, "fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "log_path": log_path}
    snapshots = []
    for zp in (input_zips or []):
        if os.path.isfile(zp):
            snapshots.append(digest_snapshot(zp))
    md = render_run_report(stats, outcomes, meta, snapshots=snapshots)
    md_path = os.path.join(out_dir, "report.md")
    html_path = os.path.join(out_dir, "report.html")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(md)
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(render_report_html(md))
    return {"markdown": md_path, "html": html_path}


def main(num_posts=None, dry_run=False, concurrency=1, test_mode=True,
         sync_seen=True, candidates=None, render_report=False):
    run_id = telemetry.new_run_id()
    state = quota.load(_state_path())
    quota.prune(state)
    ctx = {
        "run_id": run_id,
        "log_path": _log_path(),
        "state": state,
        "lock": threading.Lock(),
        "candidates": candidates if candidates is not None else _env_int("N_CANDIDATES", 1),
        "allow_submit": True,
        # admission 期官方 UrlValidity 逐链接查 HTTP 200；live 期容忍拒 bot 页面。
        "url_gate_mode": "admission" if test_mode else "live",
    }

    cap = quota.effective_cap()
    assumed_yield = float(os.getenv("EXPECTED_YIELD", "0.6") or 0.6)
    need = feed_target(cap, assumed_yield)
    fetch_n = need if num_posts is None else num_posts
    print(f"Feed target: {fetch_n} posts (cap={cap}, assumed_yield={assumed_yield:.2f}; "
          "product assumption, not measured)")
    print(f"Getting up to {fetch_n} eligible posts (test_mode={test_mode})")
    try:
        posts: list[PostWithContext] = get_posts_eligible_for_notes(
            max_results=fetch_n, test_mode=test_mode
        )
    except subprocess.CalledProcessError as exc:
        sys.exit("Could not fetch posts. X API said:\n" + _xurl_error_details(exc))
    print(f"Found {len(posts)} posts")

    learned = sync_seen_from_api(state) if sync_seen else 0
    before = len(posts)
    blocked_ids = set(state.seen) | set(state.attempted)
    posts = [p for p in posts if p.post.post_id not in blocked_ids]
    print(f"Seen sync: +{learned} ids from API; skipped {before - len(posts)} "
          "already-written/attempted posts")
    if not posts:
        _log(ctx, "run", "-", decision="empty_feed", posts_fetched=before)
        return

    posts = _rank_posts(posts)
    # 12/12 live 期可选时效护栏（默认关闭，test-mode 期无影响）：官方 tips
    # 建议只给 <8h 的帖写 note。排序已完成，这里只做剔除，不改 selection_score、
    # gate、阈值或 ClaimOpinion 口径。env MAX_POST_AGE_HOURS>0 才生效。
    age_limit = post_age.max_age_hours_from_env()
    if age_limit > 0:
        posts, dropped_age = post_age.filter_by_age(posts, age_limit)
        print(f"Post-age guard: dropped {dropped_age} posts older than {age_limit}h")
        _log(ctx, "run", "-", decision="age_filter",
             dropped=dropped_age, max_age_hours=age_limit)
    # Coverage-first Top-K：主指标是 CRH 总数，配额内把最有希望的帖子写满，
    # 而不是 fetch 多少写多少。剩余名额 = 当日上限 - 已提交（UTC 日界）。
    remaining = max(0, quota.effective_cap() - quota.daily_count(state, quota.utc_day()))
    if remaining == 0:
        print("Daily quota exhausted; nothing to do this run.")
        _log(ctx, "run", "-", decision="quota_exhausted", posts_fetched=before)
        return
    if len(posts) > remaining:
        print(f"Coverage Top-K: {len(posts)} ranked posts -> top {remaining} (remaining daily quota)")
        posts = posts[:remaining]
    outcomes = []
    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            futures = [ex.submit(_worker, p, dry_run, test_mode, ctx) for p in posts]
            outcomes = [f.result() for f in futures]
    else:
        for p in posts:
            outcomes.append(_worker(p, dry_run, test_mode, ctx))

    c = Counter(o[0] for o in outcomes)
    print("\n=== RUN SUMMARY ===")
    for k, v in c.most_common():
        print(f"  {k}: {v}")
    # 2026-11-30：gated 不再只给一个数字，按原因分类 + 原文打印，
    # 让"0 产出"当场可定位（只观测，不改判据、不重试、不放宽阈值）。
    gated_reasons = summarize_gated(outcomes)
    if gated_reasons:
        print("  gated reasons: " + ", ".join(
            f"{k}={v}" for k, v in gated_reasons.most_common()))
        for status, reason in outcomes:
            if status == "gated":
                print(f"    - {str(reason)[:220]}")
    # ③ 弱来源可观测：只统计与打印，不自动重试、不改门槛。
    # 真实回执显示弱来源（wiki/个人站/x.com）对应 ClaimOpinion Medium，
    # 是否据此换帖或跳过需先做小流量对照，程序侧在这里仅提供信号。
    weak_events = telemetry.read_events(_log_path())
    weak_candidates = sum(
        1 for e in weak_events
        if e.get("stage") == "gate" and e.get("weak_sources_only") is True
    )
    if weak_candidates:
        print(f"  weak-source candidates observed: {weak_candidates} "
              "(diagnostic only; no gate/ retry change)")
    processed = sum(c.values()) - c["blocked"]
    if processed:
        good = c["dry"] + c["submitted"]
        print(f"  observed yield: {good}/{processed} = {good / processed:.3f} "
              "(dry+submitted over processed; blocked excluded)")
    print(f"Daily quota used: {quota.daily_count(state, quota.utc_day())}/{quota.effective_cap()} (UTC)")
    print(eligibility.format_line(state))
    if not dry_run:
        quota.save(state, _state_path())
    stats = telemetry.summarize(telemetry.read_events(_log_path()))
    print(f"Audit log: {_log_path()} | total events={stats['events']} | "
          f"tokens in/out={stats['input_tokens']}/{stats['output_tokens']} | "
          f"cost={stats['estimated_cost_usd']} ({'prices set' if stats['unit_prices_configured'] else 'prices NOT set - no dollar claim'})")
    _log(ctx, "run", "-", decision="complete", summary={k: v for k, v in c.items()},
         posts_fetched=before)
    if render_report:
        paths = write_run_report(stats, c, run_id, _log_path())
        print(f"Report: {paths['markdown']} | {paths['html']}")
    print("Done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Coverage-first CN note writer.")
    parser.add_argument("--num-posts", type=int, default=None,
                        help="Fetch this many posts (default: ceil(DAILY_NOTE_CAP / EXPECTED_YIELD))")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--candidates", type=int, default=None,
                        help="Best-of-N drafts per post (default: N_CANDIDATES from .env, now 3)")
    parser.add_argument("--no-sync", action="store_true",
                        help="Skip the notes_written reconciliation call")
    parser.add_argument("--report", action="store_true",
                        help="Render a structured Markdown+HTML run report from measured stats")
    args = parser.parse_args()
    _check_setup()
    main(
        num_posts=args.num_posts,
        dry_run=args.dry_run,
        concurrency=args.concurrency,
        test_mode=os.getenv("TEST_MODE", "true").strip().lower() != "false",
        sync_seen=not args.no_sync,
        candidates=args.candidates,
        render_report=args.report,
    )
