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
AUC 0.6379 — old-feed figure, see selection_score). A multiplicative expected-CRH reranker was built and REJECTED by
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
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import dotenv

from cnapi import author_context
from cnapi import oauth2
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from cnapi.submit_note import submit_note
from data_models import NoteResult, PostWithContext
from note_writer import domain_prior as dprior
from note_writer import provider as llm_provider
from note_writer.gate import gate, HARD_ERROR_TAGS as _HARD_ERROR_TAGS
from note_writer.write_note import research_post_and_write_note
from note_writer.research import url_is_social
from ops import (
    author_signal,
    eligibility,
    guard,
    pace,
    post_age,
    post_filters,
    quota,
    rolling_window,
    search_health,
    submit_guard,
    telemetry,
)

# load_dotenv() without an argument relies on a caller frame; give it an
# absolute path so config also works when main() is imported by a test.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
dotenv.load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


# 2026-12-12：X 的 posts_eligible_for_notes 端点对 max_results 的硬上限是 100。
# 12-11 把 EXPECTED_POST_HIT_RATE 设成 0.15 后 coverage_k 算出 134，直接当
# max_results 传给 API，服务端返回 400 invalid params，整批 fetch 失败并 sys.exit——
# 也就是说新参数会把每一天的定时跑全部打崩。这里统一夹到 100：K 仍然按
# 命中率放大（决定处理多少帖），但单次能从 feed 取到的上限就是 100。
FEED_API_MAX = 100

# 2026-12-13：FEED_API_MAX 是「单页」上限，不是「一天能看多少」。分页拿到
# meta.next_token 之后，官方每日约 200 条的 feed 其实可以全量翻完；旧代码把
# fetch_n 也夹在 100，等于每天有一半候选从未进入过滤漏斗（实测 24h 窗口下
# 100 条只剩 2 条可写，200 条剩 5 条）。这里单独给一个总上限。
FEED_TOTAL_MAX = 400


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
    ceiling = min(_env_int("MAX_FEED_POSTS", FEED_TOTAL_MAX), FEED_TOTAL_MAX)
    return min(target, ceiling)


def coverage_k(remaining: int, hit_rate: float | None = None, available: int | None = None) -> int:
    """覆盖度 Top-K：为填满剩余配额，最多处理多少条帖子。

    2026-12-11 真实 live 首批的教训：旧逻辑把 K 直接设成「剩余配额」，隐含假设
    「一帖产一条 note」。真实命中率只有约 0.1–0.2（7 帖出 1 条），于是一天跑
    20 帖、出 2 条就收工，cap=20 全天空转。这里按实测命中率放大候选帖数，
    只改「处理多少帖」，不改 selection_score / gate / 阈值。

    EXPECTED_POST_HIT_RATE 默认 1.0，即完全保持旧行为；小于 1 才放大。
    上限仍然是 MAX_FEED_POSTS 与 feed 实到数量中的较小者。
    """
    if remaining <= 0:
        return 0
    r = hit_rate
    if r is None:
        try:
            r = float(os.getenv("EXPECTED_POST_HIT_RATE", "1.0"))
        except ValueError:
            r = 1.0
    r = min(max(r, 0.05), 1.0)
    k = remaining if r >= 1.0 else math.ceil(remaining / r)
    k = min(k, _env_int("MAX_FEED_POSTS", FEED_TOTAL_MAX), FEED_TOTAL_MAX)
    if available is not None:
        k = min(k, available)
    return max(k, 0)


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


# 默认路径锚定项目根（2026-12-05）：旧默认是相对 CWD 的 data/ops/...，从别的目录启动
# 会悄悄另起一份 state.json（工作区里空的 note-writer/note-writer/data/ops/ 就是这样来的），
# quota.seen 的跨天幂等随之失效。从 note-writer/ 启动时行为与旧版完全相同。
def _state_path() -> str:
    return os.getenv("OPS_STATE_PATH") or os.path.join(_PROJECT_ROOT, quota.DEFAULT_STATE_PATH)


def _log_path() -> str:
    return os.getenv("OPS_LOG_PATH") or os.path.join(_PROJECT_ROOT, telemetry.DEFAULT_LOG_PATH)


# --- 官方额度闸（2026-12-23）------------------------------------------------
# GET /2/notes/quota 只认 OAuth2 user token，返回真实 daily_writing_limit /
# notes_written_in_past_24_hours / remaining_quota / can_write_notes。本地
# rolling_window 是自己数出来的估算值（.env 里 SERVER_WINDOW_LIMIT 只是抄某次
# 实测值，2026-12-23 当天就从 5 涨到 10，说明它随产出动态变化）；一旦官方上调/
# 下调，本地值就失准，按低估跑等于自我限流，按高估跑会把超出部分全撞成 403
# （每次 403 还会触发 submit_guard 收紧当日上限）。所以以官方值为准，本地值只
# 在拿不到官方值时兜底。
def _official_quota_enabled() -> bool:
    return os.getenv("OFFICIAL_QUOTA_GATE", "true").strip().lower() not in ("false", "0", "no")


def _official_quota(ctx, ttl: float = 120.0) -> dict | None:
    """官方额度（按 run 缓存 ``ttl`` 秒）。None = 拿不到（fail-open，退回本地口径）。

    必须在 ctx["lock"] 之外调用：这里自己加锁读缓存，重入会死锁。
    """
    if not _official_quota_enabled() or not isinstance(ctx, dict):
        return None
    now = time.time()
    with ctx["lock"]:
        cached = ctx.get("official_quota")
    if cached and now - float(cached.get("_ts") or 0) <= ttl:
        return cached
    data = oauth2.get_quota()
    if data is None:
        return None
    cached = dict(data)
    cached["_ts"] = now
    with ctx["lock"]:
        ctx["official_quota"] = cached
    _log(ctx, "quota", "-", decision="observed",
         daily_writing_limit=data.get("daily_writing_limit"),
         notes_written_in_past_24_hours=data.get("notes_written_in_past_24_hours"),
         remaining_quota=data.get("remaining_quota"),
         can_write_notes=data.get("can_write_notes"))
    return cached


def _official_quota_reason(quota: dict | None) -> str | None:
    """额度用尽时返回原因字符串；还有额度或未知时返回 None。"""
    if not quota:
        return None
    if quota.get("can_write_notes") is False:
        return "official_quota:can_write_notes=false"
    raw = quota.get("remaining_quota")
    if raw is None:
        return None
    try:
        remaining = int(raw)
    except (TypeError, ValueError):
        return None
    if remaining <= 0:
        return "official_quota_exhausted:0"
    return None


# 单一配置映射表：记账模型名与启动 key 校验必须走同一份定义。
# 2026-12-05 起唯一真源是 note_writer/provider.py（路线 A/B 单点开关 LLM_PROVIDER）；
# 这里只保留向后兼容的薄包装，未知 provider 仍沿用旧行为（xAI 默认）。
def _provider_spec(provider: str) -> tuple[str, str, str]:
    """返回 (key_env, model_env, default_model)；未知 provider 沿用 xAI 旧行为。"""
    s = llm_provider.spec(provider)
    return s.key_env, s.model_env, s.default_model


def _provider_model() -> tuple:
    return llm_provider.name(), llm_provider.model()


def _xurl_error_details(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        return ((exc.stdout or "") + (exc.stderr or "")).strip() or str(exc)
    return str(exc)


def _check_setup() -> None:
    provider = llm_provider.name()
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

    Time-split holdout Top-500 CRH lift = 2.177 [1.891-2.473], AUC 0.6379
    (n=35,855, no future data) — see src/offline/verify_selector_product.py.
    OLD-FEED figure: the post-2026-12 feed (higher demand threshold) cannot be
    re-measured from local data; see src/offline/reverify_selector_newfeed.py and
    data/tables/selector_newfeed_boundary.json for the boundary statement.
    The earlier 2.265 figure mixed future data and is retired; 1.185 measured
    the old binarised score (2*sugg>0 + 1*src>0), not this function.
    """
    return float(len(p.note_request_suggestions or []))


def _recency_ts(p: PostWithContext) -> float:
    """发帖时间戳（秒）；缺失时退回 0，只影响同分排序，不影响入选。"""
    ts = getattr(p.post, "created_at", None)
    try:
        return float(ts.timestamp()) if ts is not None else 0.0
    except (AttributeError, ValueError, OSError):
        return 0.0


def _seed_bucket(p: PostWithContext) -> int:
    """请求者自带「可抓正文」来源的帖优先（1=有，0=没有）。

    2026-12-23 实测动因：真 feed 200 帖里带 request 的 105 条，其中只有 28 条
    带 suggested_source_links —— 这 28 条的链接是 X 侧人工挑的，命中可核验
    证据的概率远高于模型自搜；但若链接全是 x.com/instagram 这类社媒，
    正文抓不到，与「没有链接」等价，所以先过 url_is_social 再判断。
    与 _claim_checkability 一致：这只改排序，不放宽任何 gate 判据。
    """
    links = getattr(p, "suggested_source_links_with_counts", None) or []
    for item in links[:5]:
        url = item.get("url") if isinstance(item, dict) else str(item or "")
        if url and not url_is_social(url):
            return 1
    return 0


def _reach_bucket(p: PostWithContext) -> int:
    """曝光度粗分桶（log10，10 倍一档）。指标缺失时退回 0，只影响同分排序。

    2026-12-12（官方论文 App.B）：note 要有约 10 个评分才可能到 CRH，而 54% 的
    NMR note 拿不到 10 个评分。曝光是拿到评分的必要条件，所以同 note-request 数
    时优先高曝光帖；有曝光才有评分，有评分才有 CRH。
    """
    eng = getattr(p.post, "engagement", None)
    if not isinstance(eng, dict):
        return 0
    v = eng.get("impression_count")
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        return 0
    return int(math.log10(v) * 10)


def _velocity_bucket(p: PostWithContext) -> int:
    """曝光增速粗分桶：impression_count / 已发布小时数，log10 后 10 倍一档。

    2026-12-14：我们 20 条 live note 里 19 条过了 3 天仍停在 Needs More Ratings。
    官方 bridges 规则要求每条 note 至少有 5 个正因子 + 5 个负因子共 10 个评分者
    同意，所以"能不能拿到 10 个评分"才是 CRH 的前置条件，而不是"写得多好"。
    绝对曝光高的帖如果已经定型（发布已久、增长停滞），新 note 挂上去很难再被
    足够多人看到；正在传播中的帖（曝光/小时高）才会持续把 note 推给新的人。
    指标缺失或时间无法解析时退回 0，只影响同分排序。
    """
    eng = getattr(p.post, "engagement", None)
    if not isinstance(eng, dict):
        return 0
    v = eng.get("impression_count")
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        return 0
    age_h = _age_hours(p)
    if age_h is None or age_h <= 0:
        age_h = 1.0
    age_h = max(age_h, 0.5)  # 防止极新帖把分母压到 0 造成虚假高增速
    return int(math.log10(v / age_h) * 10)


def _age_hours(p: PostWithContext):
    """帖子已发布小时数；解析失败返回 None。

    显式把末尾 Z 换成 +00:00：feed 里的 created_at 是 RFC3339 的 Z 形式，
    3.11 之前的 fromisoformat 不认 Z，直接替换比依赖版本行为更稳。
    """
    raw = getattr(p.post, "created_at", None)
    if not raw:
        return None
    try:
        text = str(raw)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        t = datetime.fromisoformat(text)
        if t.tzinfo is None:
            t = t.replace(tzinfo=UTC)
        return (datetime.now(UTC) - t).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001 - 时间格式异常不应拖垮排序
        return None


def _has_media(p: PostWithContext) -> int:
    """帖是否带图片/视频（0/1，仅用于排序）。

    2026-12-14：114 条自有 test 样本里 manipulated_media 类 5/5 全 High，
    是命中率最高的一类。feed 实测 65% 的帖带媒体、EN+媒体+曝光≥50k 有 115 条，
    供给远大于每日配额，所以把"带媒体"提到排序最前不牺牲吞吐。
    """
    return 1 if getattr(p.post, "media", None) else 0


def _request_bucket(p: PostWithContext) -> int:
    """note-request 数分桶（2026-12-14 第三轮）。

    本地 calibration（expected_crh_calibration.json）按 request 数分桶的 CRH 先验：
    0 条 10.1%、1 条 9.7%、2 条 19.7%、3 条 24.4%、4 条 30.4%。
    也就是说 0 与 1 没有区别，只有 >=2 才是真信号。所以 0/1 并桶，>=2 逐级抬升。
    返回 0..3，作为处理顺序的最高优先级（不改 gate 判据）。
    """
    n = len(getattr(p, "note_request_suggestions", None) or [])
    if n <= 1:
        return 0
    if n == 2:
        return 1
    if n <= 4:
        return 2
    return 3


# 2026-12-15 五改：帖子拥挤度对「我们自己那条 note」的实测期望。
#
# 数据来源：cn.db 全量 2,775,047 条 MISINFORMED_OR_POTENTIALLY_MISLEADING note，
# 按所在帖的最终 note 数 k 分组，求该组内所有 note 的平均 CRH 率（即"我们在这个
# 尺寸的帖上留一条 note"的期望，位置按该帖真实位置分布平均）：
#   k=1 → 8.85%   k=2 → 13.01%   k=3 → 13.66%   k=4 → 12.82%   k=5 → 11.16%
#   k=6 → 8.85%   k=7 → 7.32%    k=8 → 5.95%    k=9 → 5.76%    k=10 → 4.74%
#   k=12 → 3.27%  k=14 → 2.50%
# 曲线是单峰：峰值在 k=3。控制位置后这个效应依然独立存在——只看 rk=1 的 note，
# 帖内 1 条 8.85%、2 条 12.47%、3-4 条 11.91%、5-8 条 7.23%、9+ 条 2.77%。
#
# 为什么旧 calibration 会误导：expected_crh_calibration.json 量的是"这个帖会不会
# 出现任意一条 CRH"（帖级），拥挤帖当然更容易被某个队命中，于是 req 4+ 被算成
# 30.4% 并排到最前。但那只说明别人能命中，不说明我们那条会命中；帖子越挤，我们
# 被挤到第 6 条以后（rk6 6.72% → rk8 3.54%）。
# 2026-12-16 重算（口径改为「写入时帖龄 <=8h」的 note，即帖龄折扣生效后的实际池子）：
#   k=1 → 6.55%(n=10,649)  k=2 → 9.66%(5,196)  k=3 → 10.31%(2,212)
#   k=4 → 12.29%(659)      k>=5 → 10.47%(716)
# 旧表（8.85/13.01/13.66/12.82）是全时龄混合的。同一 k 分层在 24-48h 老帖上只有
# 4.94/5.25/2.96/3.10%——混表会让「24-48h 的 req=2 老帖」（真实 5.25%）在排序上
# 压过「3-6h 的 req=1 新帖」（真实 8.45%），方向完全相反。故基线改成新鲜池，
# 老帖的折扣在 _age_mult 里单独乘。k=3/4 两格 CI 交叉，取池化值附近。
_TRUSTED_TRAFFIC_SIZE_EV = {
    1: 0.0655,
    2: 0.0966,
    3: 0.1055,
    4: 0.1076,
    5: 0.1047,
    6: 0.0950,
    7: 0.0850,
    8: 0.0750,
}

# (帖龄上限小时, 折扣)。数据：cn.db 2026-12 的 28,896 条 note，按写入时距发帖
# 多久分桶的单条 CRH 率——0-1h 6.62% / 1-3h 8.45% / 3-6h 8.64% / 6-12h 7.90% /
# 12-24h 5.81% / 24-48h 4.55% / 48h+ 3.73%，以 3-6h 为 1.00 归一。
_AGE_EV_MULT = (
    (1.0, 0.77),
    (6.0, 1.00),
    (12.0, 0.91),
    (24.0, 0.67),
    (48.0, 0.53),
    (float("inf"), 0.43),
)


def _age_mult(p: PostWithContext) -> float:
    """帖龄折扣；时间戳缺失按 1.0（不惩罚），与仓库其它守卫口径一致。"""
    created = getattr(getattr(p, "post", None), "created_at", None)
    if created is None:
        return 1.0
    moment = created if created.tzinfo is not None else created.replace(tzinfo=UTC)
    hours = (datetime.now(UTC) - moment).total_seconds() / 3600.0
    if hours < 0:
        return 1.0
    for limit, mult in _AGE_EV_MULT:
        if hours <= limit:
            return mult
    return _AGE_EV_MULT[-1][1]


def _expected_crh_bucket(p: PostWithContext) -> int:
    """期望 CRH 千分比 = 拥挤度基线 × 帖龄折扣，作主排序键。

    用 note-request 数作帖内最终 note 数的估计，并做两侧夹紧：
      * req 0 与 1 都按 1 条（我们多半是唯一那条）：6.55%
      * req >=8 按 8 条：7.50%（保守，不给"更差"额外加权，避免和其它信号打架）
    再乘帖龄折扣，避免把「老帖看起来肥」当成「我们那条能命中」。
    实测佐证：2026-12-15 17:05，按旧排序（req 降序）处理到的最前面两个帖
    req=12 / req=9 分别返回 403 post_saturated —— 池子里最挤的帖已被写满。
    """
    n = len(getattr(p, "note_request_suggestions", None) or [])
    k = min(max(n, 1), 8)
    return round(_TRUSTED_TRAFFIC_SIZE_EV[k] * _age_mult(p) * 1000)


_CLAIM_CUES = ("false", "misleading", "misleadingly", "no evidence", "not true",
               "fake", "hoax", "wrong", "inaccurate", "outdated", "misquote",
               "debunk", "conspiracy", "fabricat", "fake statistic", "cherry-pick",
               # 2026-12-23：真实 request suggestion 的措辞（实测样例："Poster claims
               # police solicited sex in video. No such thing occurred in video"）
               "no such", "did not", "didn't", "never happened", "out of context",
               "old video", "recycled", "parody", "satire", "miscaption", "wrong year",
               "ai-generated", "doctored", "edited video")


def _request_suggestion_text(p: PostWithContext) -> str:
    """把该帖所有 request suggestion 拼成一段小写文本（线上是 dict，测试里可能是标量）。"""
    out = ""
    for s in (getattr(p, "note_request_suggestions", None) or [])[:5]:
        if isinstance(s, dict):
            text = (s.get("suggestion") or s.get("text") or "").lower()
            if not text:
                text = " ".join(str(v) for k, v in s.items() if k != "suggestion_id").lower()
        else:
            text = str(s).lower()
        out += " " + text
    return out


def _claim_substance(p: PostWithContext) -> bool:
    """硬门槛用的二值判据：这帖到底有没有「可被外部来源核实/推翻」的东西。

    与 _claim_checkability（排序分）刻意分开：排序分里"请求者写了 ≥20 字"也加
    1 分，那只是"有人认真看了"，不足以证明帖里有事实争议——用它做硬门槛等于
    谁都能过。这里只认两类硬信号：
      1) 请求文案里出现事实性指控词（false / misleading / no such / recycled …）；
      2) 正文里出现可对照的数字口径（百分比、量级）或年份。
    """
    if any(c in _request_suggestion_text(p) for c in _CLAIM_CUES):
        return True
    body = (getattr(getattr(p, "post", None), "text", "") or "")
    if re.search(r"\d", body) and (re.search(r"%|\bpercent\b|\bbillion\b|\bmillion\b", body.lower())
                                   or re.search(r"\b(19|20)\d{2}\b", body)):
        return True
    return False


def _no_progress_abort_minutes() -> float:
    """多久没有任何 note 产出就收轮（NO_PROGRESS_ABORT_MINUTES，默认 10；0=关闭）。

    2026-12-23 实测：检索通道半死时（连接超时而非秒失败），单帖能拖几分钟，
    一轮跑满 100 分钟预算却 0 产出。这不只是 token，更是把当天额度窗口整段占掉。
    """
    try:
        return max(0.0, float(os.getenv("NO_PROGRESS_ABORT_MINUTES", "10").strip() or 10))
    except ValueError:
        return 10.0


def _search_dead_abort_after() -> int:
    """连续多少次"证据不足"就判定检索断线并收轮（SEARCH_DEAD_ABORT_AFTER，默认 8；0=关闭）。"""
    try:
        return max(0, int(os.getenv("SEARCH_DEAD_ABORT_AFTER", "8").strip()))
    except ValueError:
        return 8


def _cache_only_backends() -> bool:
    """SEARCH_BACKENDS 只有 cache 一个后端时为 True（离线证据桥模式）。"""
    names = [b.strip().lower() for b in os.getenv("SEARCH_BACKENDS", "").split(",") if b.strip()]
    return bool(names) and all(n == "cache" for n in names)


def _cache_primary_mode() -> bool:
    """以人工缓存为主、且 Harnyx 余额尚未确认时为 True —— 覆盖率闸生效的条件。

    为什么要一个显式开关：Harnyx 的 `no_credits` 60 分钟后会自动放宽成
    "trial"（等充值到账自愈），所以不能拿 harnyx_alive() 当"有钱了"的证据；
    否则每逢 TTL 过期就放行一轮必拒的起草。改为 HARNYX_CREDIT_CONFIRMED=1
    由人/助手在确认余额到账后置位，语义明确、可回滚。
    """
    names = [b.strip().lower() for b in os.getenv("SEARCH_BACKENDS", "").split(",") if b.strip()]
    if "cache" not in names:
        return False
    # 2026-12-23 17:5x：新增 wikifacts 这类真能检索的后端后，覆盖率闸必须让路——
    # 它原本是"只有人工缓存能动"时的止血阀。只要 backends 里出现 cache 之外的
    # 可用检索后端（harnyx 除外：它在无余额时不可用，由 HARNYX_CREDIT_CONFIRMED 管），
    # 就不按覆盖率整轮跳过。
    if any(n not in ("cache", "harnyx") for n in names):
        return False
    return os.getenv("HARNYX_CREDIT_CONFIRMED", "0").strip().lower() not in ("1", "true", "yes")




def _search_dead_streak(outcomes: list[tuple[str, object]]) -> int:
    """从尾部往前数：连续多少条是"证据不足"（任何 NOT ENOUGH EVIDENCE 变体）。

    2026-12-23 实测动因：ddg 被 202 拦住的那几个小时，一轮会连撞 20+ 次
    NOT ENOUGH EVIDENCE（每次都要检索 + 起草），产出 0，token 全烧掉。
    这里的判据只看拒答措辞，不改任何 gate；一旦连续断线就提前收轮，
    剩余帖保持未处理（不写 attempted），等检索恢复后还能原样再用。
    """
    streak = 0
    for status, reason in reversed(outcomes):
        if status == "skip" and str(reason).startswith("NOT ENOUGH EVIDENCE"):
            streak += 1
        else:
            break
    return streak


def _claim_checkability(p: PostWithContext) -> int:
    """主张可检验性：优先"可被外部来源证实/推翻"的帖，压掉纯观点空转。

    2026-12-23 实测动因：放宽曝光门槛后候选有了，但 3 条起草里 2 条被判
    NO NOTE NEEDED、1 条 NOT ENOUGH EVIDENCE —— 不是检索坏，是**选的帖没有
    可核验的事实主张**（梗、吐槽、个人感想）。请求者给出的理由里出现
    "false / misleading / no evidence / outdated" 这类词，意味着该帖确实被指
    为事实性错误；主张本身带数字（百分比、量级、年份）也说明它有可对照的口径。
    这只是一个排序偏好，不放宽任何 gate 判据。
    """
    cues = _CLAIM_CUES
    score = 0
    sug_text = _request_suggestion_text(p)
    if any(c in sug_text for c in cues):
        score += 2
    # 请求者愿意写一句成文理由（而不是只点按钮），本身说明该帖争议点明确。
    if len(sug_text.strip()) >= 20:
        score += 1
    body = (getattr(getattr(p, "post", None), "text", "") or "")
    if re.search(r"\d", body) and (re.search(r"%|\bpercent\b|\bbillion\b|\bmillion\b", body.lower())
                                   or re.search(r"\b(19|20)\d{2}\b", body)):
        score += 1
    return score


def _claim_floor_min() -> int:
    """纯观点帖硬门槛（CLAIM_SUBSTANCE_FLOOR，默认 1；0/false/off=关闭）。"""
    raw = os.getenv("CLAIM_SUBSTANCE_FLOOR", "1").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 1


def _claim_pool_min() -> int:
    """断供保护线（CLAIM_POOL_MIN，默认 40）：剔完不足这个数就整体放宽。"""
    try:
        return max(0, int(os.getenv("CLAIM_POOL_MIN", "40").strip()))
    except ValueError:
        return 40


def _apply_claim_floor(posts: list[PostWithContext]) -> tuple[list[PostWithContext], int, int]:
    """把「请求文案里没有任何事实性指控、正文也没有可对照数字」的帖剔掉。

    2026-12-23 实测动因：12:05 那轮 33 次尝试 = 31×NOT ENOUGH EVIDENCE +
    2×NO NOTE NEEDED + 1 条成 note（转化率约 3%）。逐个看被拒的帖，请求文案
    里几乎都没有「这是假的/错的/过时/断章取义」这类事实性指控，正文也没有
    年份、百分比之类的可对照口径——这类帖起草注定空转，先剔掉能把每轮预算
    集中到真有争议点的帖上。

    断供保护：剔完不足 CLAIM_POOL_MIN 条就整体放宽（原样返回），宁可多烧
    几次 LLM，也不能让这一轮没帖可处理。只决定「处理谁」，不改 gate 判据。
    """
    floor = _claim_floor_min()
    if floor <= 0 or not posts:
        return posts, 0, len(posts)
    kept = [p for p in posts if _claim_substance(p)]
    if len(kept) < _claim_pool_min():
        return posts, 0, len(kept)
    return kept, len(posts) - len(kept), len(kept)


def _rank_posts(posts: list[PostWithContext]) -> list[PostWithContext]:
    """主序：期望 CRH（按帖子拥挤度）> 绝对曝光 > 曝光增速 > 新鲜度 > selection_score。

    2026-12-15 五改（关键证据：cn.db 2,775,047 条 MISINFORMED note 按帖内 note
    数分层，见 _expected_crh_bucket）：把主键从「req 越大越优先」改成「期望 CRH
    单峰曲线」，req 3 最高（13.66%），req>=6 掉到 8.85% 以下，req 9/12 实测直接
    403 写满。旧逻辑把最挤的帖排最前，等于每轮先把预算烧在写不进去或必然低分的
    帖上。次级键全部保持 12-14 轮已验收的契约不变（曝光 > 增速 > 新鲜度 > sugg）。

    2026-12-14 第四轮（保留）：
      - MISINFORMED 类一旦判定，CRH 占 78.2%；NOT_MISLEADING 类几乎必死。
      - 全库 85% 的 note 永远停在 pending，判定率由"有多少人真正看到"决定，
        所以绝对曝光比"当前增速"更直接；增速只在曝光同档时才有区分度。
    """
    return sorted(
        posts,
        key=lambda p: (_expected_crh_bucket(p), _claim_checkability(p), _seed_bucket(p),
                       _reach_bucket(p),
                       _velocity_bucket(p), _recency_ts(p), selection_score(p)),
        reverse=True,
    )


def _notes_per_run_cap() -> int:
    """本轮最多成功提交几条；0 表示不限（默认 0，保持旧行为）。

    2026-12-12：服务端给新 writer 的额度是 10 notes/day，而 6 个窗口 × 每轮 4 条
    产出约 24 条候选。不设本轮上限会在上午两轮就把额度烧光，把机会用在较旧的帖
    （官方 tips：评分窗口集中在发帖后 24h 内，越早发布越好）。按 2 条/轮 × 6 轮
    ≈ 12 条，既接近额度，又让每一轮只挑当下最新鲜的候选。
    """
    raw = os.getenv("MAX_NOTES_PER_RUN", "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def sync_seen_from_api(state: quota.QuotaState, test_mode: bool = True) -> int:
    """Reconcile with the authoritative notes_written record.

    2026-12-05：按本次 run 的模式查询（live 期查 test_mode=false）。旧代码永远查
    test_mode=true，live 期本地 state 一旦丢失就无法从服务端恢复 seen。
    live 端点的查询参数沿用官方 test_mode=false 写法，本地未在 live 端点实测
    （AUDIT.md §4 已标注）。A failure never blocks the run.
    """
    try:
        from check_scores import get_all_test_notes_written
        notes = get_all_test_notes_written(test_mode=test_mode)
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
        # 同一客观事件镜像一份到可读 run.log（logging 门面），与 events.jsonl 同目录。
        # 2026-12-05：以前固定写 data/ops/run.log，单测/离线验收用临时 log_path 时
        # 也会把假事件混进生产 run.log；生产路径下两者同目录，行为不变。
        from ops import runlog
        runlog.append(event, path=os.path.join(os.path.dirname(os.path.abspath(ctx["log_path"])), "run.log"))
    except (ValueError, OSError) as exc:
        # Telemetry must never silently corrupt a run: surface it.
        print(f"[warn] telemetry write failed: {exc}")


def _tags_of(note):
    """观测用：把 note 的标签取成字符串列表；结构不符时返回 None（不抛）。"""
    tags = getattr(note, "misleading_tags", None) if note else None
    if not isinstance(tags, (list, tuple)):
        return None
    return [getattr(t, "value", str(t)) for t in tags]


# 硬错误类标签：帖子本身说错了/被做了手脚，而不是"少给了一点背景"。
# 常量定义在 gate.HARD_ERROR_TAGS（同一条判据既做闸门也做排序），此处不重复维护。


def _hard_error_tag(note) -> int:
    """1 = 候选的标签里有硬错误类；0 = 只有缺背景/过时这类软标签（排后）。"""
    tags = _tags_of(note) or []
    return 1 if any(t in _HARD_ERROR_TAGS for t in tags) else 0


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
             weak_sources_only=result.weak_sources_only,
             # 观测项：本条产出的标签与是否声明为媒体 note。此前 tags 从未落盘，
             # 无法验证「模型在带媒体帖上到底选了哪个成因」，也就无法判断
             # is_media_note 这条 16.45% vs 10.31% 的杠杆是否真的被触发。
             misleading_tags=_tags_of(result.note),
             is_media_note=(bool(getattr(result.note, "is_media_note", False))
                            if result.note else None))
        if first is None:
            first = result
        if result.note:
            notes.append(result.note)
    return notes, first


def _note_domain_prior(note_text: str) -> float:
    """note 内 URL 的历史 CRH 域先验均值（全量域表口径）；无 URL 返回 -1.0。

    2026-12-05 起读 data/tables/domain_prior_full.csv（note_writer/domain_prior.py），
    不再读只含前 200 个高 CRH 域的 signals.S1（12-04 提交的 15 个 URL 无一命中）。
    域先验来自公开数据集真实聚合，不是本产品实测，不写进任何"实测 CRH"结论。
    保留本函数（签名与"无 URL 返回 -1"语义不变）作为排序键里的末级 tie-break。
    """
    from note_writer.gate import URL_RE

    if not URL_RE.findall(note_text or ""):
        return -1.0
    return dprior.score_note(note_text).mean_prior


def _note_domain_score(note_text: str, ctx) -> "dprior.NoteDomainScore":
    """逐 URL 先验 + 低先验占比 + 排序扣分；cfg 与闭环降权域每个 run 只读一次。"""
    cfg = ctx.get("domain_cfg") if ctx else None
    tilted = ctx.get("domain_tilt") if ctx else None
    return dprior.score_note(note_text, cfg=cfg, tilted=tilted)


def candidate_rank_key(score: float | None, target: float, band: float, corr: int,
                       authority: int, domain_prior: float, domain_penalty: float,
                       internal_only_penalty: float = 0.0,
                       broad_corr: int = 0, multi_external: int = 0,
                       weak_source: int = 0, hard_error: int = 0) -> tuple:
    """best-of-N 排序键（纯函数，离线回放与单测共用）。

    rank_score = claim_score - domain_penalty - internal_only_penalty。
    domain_penalty = 低 CRH 域 URL 占比 × DOMAIN_LOW_PENALTY（默认 1.0）。
    internal_only_penalty：note 的唯一引用是 X/Twitter 站内帖时扣分（默认由调用方
    按 INTERNAL_SOURCE_PENALTY 传入）。依据 75 条真实评分：0/48 High 的唯一来源
    是 x.com，而 4 Medium + 1 Low 是。另一个用户的帖子不是独立核查证据。
    两者都只降权、不拒绝：若某帖唯一过闸门的候选仍会被选中，覆盖率不变；
    gate 的硬地板 -2.5 判据不变。末位参数有默认值，旧调用（6 参数）保持兼容。

    2026-12-05 次级 tie-break（不改变上面的 eff 主轴）：在原 corr 相等时，
    先看广义纠错信号（原 EXPLICIT_RE 只识别 14/28 High），再看是否引用 >=2 个
    独立外部 URL（High 10/37 vs Medium 3/38）。真实同 claim 分档 10 对
    High/Medium：原键 4/10 胜，新键 7/10 胜且零倒退。可用
    BROAD_CORRECTION_RANK / MULTI_SOURCE_RANK=false 分别关闭。

    2026-12-07 弱来源同档次级 tie-break：note 文本引用 instagram/reddit/translate.com
    等非独立宿主时降权，**只放在 claim 分档之后**，绝不跨档压过更高 claim 的候选。
    依据 89/103/104/109 四套真实评分快照：同档 High-first 分别 7→10、12→15、
    12→15、12→15，全部零倒退；跨分档全对也各 +3 且零倒退。全局 AUC 反而为
    0.472（新增 1 条 High 含 instagram.com 但 claim=2.023 且处于独高分档），
    因此只做同档次级排序，不动 gate。可用 WEAK_SOURCE_RANK=false 回滚。

    2026-12-20 标签档级 tie-break（hard_error）：同一 claim 档内，标签含
    factual_error / manipulated_media / disputed_claim_as_fact 的候选排在"只写了
    missing_important_context"的前面。依据：线上 4 条 CRNH 的标签全带
    missing_important_context（其中 3 条只有"缺背景"这一种毛病），评分员对
    "给没错的帖子补背景"普遍判 not helpful；唯一一条 helpful 是硬错误（谎称杀人，
    实际只是 KO）。只作同档排序，不拒绝任何候选。
    """
    raw = score if score is not None else -1.0
    eff = raw - (domain_penalty or 0.0) - (internal_only_penalty or 0.0)
    return (eff >= target, math.floor(eff / band) if band > 0 else eff,
            -(weak_source or 0), -(0 if hard_error else 1), corr,
            broad_corr or 0, multi_external or 0,
            authority, domain_prior, eff)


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
    # 2026-12-05：唯一来源为 X 站内帖的候选降权（75 条真实评分：High 0/48、
    # Medium/Low 5/5）。只降权不拒绝；INTERNAL_SOURCE_PENALTY=0 可关闭。
    internal_penalty = float(os.getenv("INTERNAL_SOURCE_PENALTY", "1.0") or 0.0)
    # 2026-12-05 次级 tie-break 开关：默认开，回滚只需设 false，不动 gate。
    broad_on = os.getenv("BROAD_CORRECTION_RANK", "true").strip().lower() not in ("false", "0", "no")
    multi_on = os.getenv("MULTI_SOURCE_RANK", "true").strip().lower() not in ("false", "0", "no")
    weak_on = os.getenv("WEAK_SOURCE_RANK", "true").strip().lower() not in ("false", "0", "no")
    from note_writer.text_features import (
        broad_correction_signal,
        correction_signal,
        multi_external_sources,
        only_internal_sources,
        weak_unindependent_sources,
    )

    best, best_result, best_key = None, None, None
    last_failed = None
    for i, candidate in enumerate(notes):
        g = gate(candidate.note_text, post_id, min_claim_score=target,
                 context_text=context_text, mode=ctx.get("url_gate_mode", "live"),
                 tags=getattr(candidate, "misleading_tags", None))
        # 2026-12-05 改造一：域先验进入排序（扣分），逐 URL 结果落盘便于回放与闭环。
        ds = _note_domain_score(candidate.note_text, ctx)
        domain_prior = _note_domain_prior(candidate.note_text)
        corr = correction_signal(candidate.note_text)
        broad_corr = broad_correction_signal(candidate.note_text) if broad_on else 0
        multi_ext = int(multi_external_sources(candidate.note_text)) if multi_on else 0
        weak_source = int(weak_unindependent_sources(candidate.note_text)) if weak_on else 0
        hard_error = _hard_error_tag(candidate)
        authority = getattr(candidate, "source_authority", 0)
        internal_only = only_internal_sources(candidate.note_text)
        int_pen = internal_penalty if internal_only else 0.0
        key = candidate_rank_key(g.claim_opinion_score, target, band, corr, authority,
                                 domain_prior, ds.penalty, int_pen,
                                 broad_corr, multi_ext, weak_source, hard_error) if g.passed else None
        _log(ctx, "gate", post_id, candidate=i, decision="passed" if g.passed else "gated",
             reason=g.reason, claim_score=g.claim_opinion_score,
             url_valid=g.url_valid, url_detail=g.url_detail, char_count=g.char_count,
             tone_ok=g.tone_ok, evaluation_available=g.evaluation_available,
             grounding_ok=g.grounding_ok, grounding_reason=g.grounding_reason,
             below_target=g.below_target,
             source_authority=authority,
             weak_sources_only=getattr(candidate, "weak_sources_only", False),
             weak_source_rank=weak_source,
             hard_error_tag=hard_error,
             rank_score=(round(key[-1], 4) if key else None), correction_signal=corr,
             broad_correction_signal=broad_corr, multi_external_sources=multi_ext,
             internal_only_sources=internal_only, internal_only_penalty=int_pen,
             **ds.as_log())
        if not g.passed:
            last_failed = g
            continue
        if best_key is None or key > best_key:
            best, best_result, best_key = candidate, g, key
    if best is None:
        # 可观测性修复：旧代码这里返回 (None, None)，RUN SUMMARY 只能显示
        # "no candidate"（12-04 pm2 的 gated reasons: other=2 就是这样来的），
        # 闸门误杀无法从摘要定位。现在带回最后一个失败候选的 GateResult。
        return None, last_failed
    return best, best_result


def _apply_claim_rewrite(note, g, post_id: str, ctx, context_description):
    """best-of-N 之后：evaluate 分低于软目标时定向重写一次再 gate。

    只有重写仍通过 gate 且分更高才采用（绝不放宽任何判据）；重写失败、分更低、
    或 provider 不支持自检重写时一律保留原文。返回 (note, g)，可能原样返回。
    """
    if note is None or g is None or not g.passed \
            or g.claim_opinion_score is None \
            or g.claim_opinion_score >= min_claim_score():
        return note, g
    from note_writer.write_note import rewrite_for_claim
    target = min_claim_score()
    rtext = rewrite_for_claim(context_description or "", note.note_text,
                              g.claim_opinion_score, target)
    if not rtext:
        return note, g
    rg = gate(rtext, post_id, min_claim_score=target,
              context_text=context_description, mode=ctx.get("url_gate_mode", "live"),
              tags=getattr(note, "misleading_tags", None))
    if rg.passed and rg.claim_opinion_score is not None \
            and rg.claim_opinion_score > g.claim_opinion_score:
        _log(ctx, "gate", post_id, decision="claim_rewrite_adopted",
             old_claim=g.claim_opinion_score, new_claim=rg.claim_opinion_score)
        return note.model_copy(update={"note_text": rtext}), rg
    _log(ctx, "gate", post_id, decision="claim_rewrite_kept_original",
         old_claim=g.claim_opinion_score,
         new_claim=(rg.claim_opinion_score if rg else None))
    return note, g


def _keep_zero_request_when_none() -> bool:
    """req=0 兜底保留（2026-12-19 收紧）：默认不保留。

    依据：线上 50 条 note 里 48 条至今 needs_more_ratings、scoring 期 impressions=0。
    没有 note request 的帖不会被排进 rater 队列，写上去只是白烧一个提交名额。
    当前额度 10/24h、周量已不可能凑到 100，唯一值得花的名额是「有人请求 + 大流量」
    的帖，所以默认宁可不跑这一轮。ZERO_REQUEST_ALLOW_WHEN_NONE=1 恢复旧兜底。
    """
    return os.getenv("ZERO_REQUEST_ALLOW_WHEN_NONE", "0").strip().lower() in ("1", "true", "yes")


def _zero_request_guard(post: PostWithContext, note, test_mode: bool = False):
    """0 note request 的帖上只准交媒体 note，否则跳过（返回原因字符串）。

    官方 feed 里约一半帖没有任何 note request；没有 request 就几乎不会有人把
    这条帖送进 rater 队列，普通 note 在上面等于把每日配额扔进黑洞。唯一例外
    是媒体 note：它挂到「所有包含该媒体的帖」上，不看本帖的 request 队列——
    这正是 2026 年媒体 note CRH 16.45% vs 普通 10.31% 的机制来源。
    返回 None 表示允许提交。ZERO_REQUEST_MEDIA_ONLY=false 可关闭本保护。
    test_mode 提交不消耗真实配额，因此不做该保护。

    2026-12-19 新增新鲜帖豁免（ZERO_REQUEST_BYPASS_MAX_AGE_H，默认 12，<=0 关闭）：
    刚发的帖 request 队列还没形成，拿 request=0 当「没人会看到」是错的。依据是榜首
    105 条 live note（public dataset 还原）写入时帖龄中位 5.6h、39% 在 6h 内，而我们的
    12h 内候选几乎全是 request=0。实测 12-19 03:09 那一轮，两条过闸门的 note
    （claim +0.156 / +0.612）就是被这条保护跳过的。
    """
    if test_mode:
        return None
    if os.getenv("ZERO_REQUEST_MEDIA_ONLY", "true").strip().lower() in ("false", "0", "no"):
        return None
    n_req = len(getattr(post, "note_request_suggestions", None) or [])
    if n_req > 0 or bool(getattr(note, "is_media_note", False)):
        return None
    try:
        max_age = float(os.getenv("ZERO_REQUEST_BYPASS_MAX_AGE_H", "12") or "12")
    except ValueError:
        max_age = 12.0
    if max_age > 0:
        age = _age_hours(post)
        if age is not None and age <= max_age:
            return None
    return "zero_request_non_media"


def _worker(post: PostWithContext, dry_run: bool = False, test_mode: bool = True, ctx=None):
    post_id = post.post.post_id
    lines = ["\n" + "-" * 20, f"Post: {post_id}", "-" * 20]
    if ctx is None:
        ctx = {"run_id": telemetry.new_run_id(), "log_path": _log_path(),
               "state": quota.QuotaState(), "lock": threading.Lock(),
               "candidates": 1, "allow_submit": True,
               "url_gate_mode": "admission" if test_mode else "live"}

    # 改造三：起草前先看今天还能不能交。服务端拒绝导致的停机/收紧上限之后，
    # 后续帖子不再花 N 次 LLM + evaluate_note + URL 探测去撞同一堵墙。
    if not dry_run and ctx.get("allow_submit", True) and "state" in ctx:
        with ctx["lock"]:
            halted = ctx.get("halt_reason")
            ok, why = (False, "halted") if halted else quota.can_submit(
                ctx["state"], post_id, ignore_day_cap=bool(ctx.get("window_mode")))
        if not ok:
            reason = halted or why
            lines.append(f"\n*SKIPPED BEFORE DRAFTING*: {reason}\n")
            print("".join(lines) + "\n")
            decision = "halted" if (halted or why.startswith("halted_today")) else "blocked"
            _log(ctx, "submit", post_id, decision=decision, reason=reason)
            return (decision, reason)

        # 官方额度闸（2026-12-23）：本地 rolling_window 的上限是估算值，官方
        # /2/notes/quota 才是真的。remains=0 时起草再漂亮也只能 403，白烧
        # N 次 LLM + evaluate。test_mode 不计入官方 live 计数，故只挡 live。
        if not test_mode:
            q_reason = _official_quota_reason(_official_quota(ctx))
            if q_reason:
                lines.append(f"\n*SKIPPED — OFFICIAL QUOTA*: {q_reason}\n")
                print("".join(lines) + "\n")
                _log(ctx, "submit", post_id, decision="blocked", reason=q_reason)
                return ("blocked", q_reason)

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
        # 2026-12-23：error（网络 3 次重试失败 / 400 DataInspectionFailed / Access denied）
        # 不是"这条帖不值得写"的判断结果，不该像拒答一样永久消耗候选。
        # attempted 按设计永不回收，把这些帖记进去等于把一次基础设施抖动变成本轮永久损失：
        # 12-20 09:08-09:10 五条网络错误、12-21 17:10 与 12-22 17:20 的 DataInspectionFailed
        # 都走了这里。只有真正的拒答（refusal）才记 attempted，判据不变。
        if not (first and first.error):
            with ctx["lock"]:
                quota.mark_attempted(ctx["state"], post_id)
        return ("skip", (first.refusal or first.error or "no note") if first else "no result")

    note, g = _best_gated_candidate(
        notes, post_id, ctx,
        context_text=(first.context_description if first else None),
    )
    note, g = _apply_claim_rewrite(note, g, post_id, ctx,
                                   first.context_description if first else None)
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
        _log(ctx, "submit", post_id, decision="dry", claim_score=g.claim_opinion_score,
             is_media_note=bool(getattr(note, "is_media_note", False)))
        return ("dry", "")

    # 配额很贵（10 条子弹决定 T 是否撞上 20 的悬崖），0 request 帖只放行媒体 note。
    zero_req = _zero_request_guard(post, note, test_mode)
    if zero_req:
        lines.append(f"\n*SKIPPED — NO RATER CAN SEE THIS POST*: {zero_req}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="skip", reason=zero_req,
             claim_score=g.claim_opinion_score, is_media_note=False)
        with ctx["lock"]:
            quota.mark_attempted(ctx["state"], post_id)
        return ("skip", zero_req)

    # 2026-12-16 质量储备（QUALITY_RESERVE，见 _reserve_hold）：低于质量线的 note 现在
    # 交不交由 pace.low_claim_release 决定（slack 上限：落后节奏线才交；tight 上限：只在
    # 周末补位窗口内交）。不交的先放进本轮储备，轮末再判一次。
    hold = _reserve_hold(ctx, g)
    if hold:
        with ctx["lock"]:
            ctx.setdefault("reserve", []).append(
                {"post": post, "note": note, "g": g, "lines": lines})
        lines.append(f"\n*HELD IN QUALITY RESERVE*: {hold}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="reserved", reason=hold,
             claim_score=g.claim_opinion_score)
        return ("reserved", hold)

    return _submit_one(post, note, g, ctx, test_mode, lines)


def _reserve_bar() -> float:
    """质量线：默认取 MIN_CLAIM_SCORE（当前 .env 为 0.0）；RESERVE_CLAIM_BAR 可单独覆盖。"""
    raw = os.getenv("RESERVE_CLAIM_BAR", "").strip()
    try:
        return float(raw) if raw else min_claim_score()
    except ValueError:
        return min_claim_score()


def _reserve_hold(ctx, g) -> str | None:
    """返回 None = 现在就提交；返回原因字符串 = 放进本轮质量储备。

    依据：官方 API 文档"claim_opinion_score 越高，CRH 概率越高、CRNH 概率越低"；
    本账号 114 条 test-mode 回执里 claim>=0 的 15/15 为 ClaimOpinion High，
    [-1,0) 2/14，<-1 0/14。计分期 30 条 live note 有 17 条 claim<0，唯一 CRNH 的
    claim 是 -1.49。低分 note 增加 CRNH 风险（NH_5>=3 → 官方写作上限直接掉到 5），
    稀释命中率（HR 决定写作上限），还会在 CRH 同分时输掉"提交更少"的 tie-break。

    fail-open：开关关闭、未接入节奏数据、计分期外、claim 达线时一律返回 None
    （与 2026-12-16 之前的行为完全相同）；其余情况由 pace.low_claim_release 决定。
    闸门判据一律不动。
    """
    if not ctx.get("reserve_on"):
        return None
    score = getattr(g, "claim_opinion_score", None)
    bar = ctx.get("reserve_bar", _reserve_bar())
    if score is not None and score >= bar:
        return None
    week_pace = ctx.get("pace")
    if week_pace is None or week_pace.week is None:
        return None
    decision = _release_decision(ctx)
    if decision.release:
        return None
    shown = "n/a" if score is None else f"{score:.3f}"
    return f"claim {shown} < bar {bar:.2f}; {decision.reason}"


def _release_decision(ctx) -> "pace.ReleaseDecision":
    """低分 note 此刻能不能交：按写作上限分 slack / tight 两种局面（见 pace.low_claim_release）。"""
    with ctx["lock"]:
        extra = int(ctx.get("run_submitted", 0))
    limit = int(ctx.get("window_limit") or rolling_window.limit_from_env())
    remaining0 = ctx.get("window_remaining0")
    if remaining0 is None:
        remaining0 = limit
    return pace.low_claim_release(ctx["pace"], extra, limit, int(remaining0), ctx.get("now"))


def _flush_reserve(ctx, test_mode: bool) -> list[tuple]:
    """轮末：按 claim 从高到低逐条重判 pace.low_claim_release，放行的补交，其余标记 attempted。"""
    with ctx["lock"]:
        reserve = list(ctx.get("reserve") or [])
        ctx["reserve"] = []
    if not reserve:
        return []
    week_pace = ctx.get("pace")
    outcomes: list[tuple] = []
    reserve.sort(key=lambda c: (c["g"].claim_opinion_score
                                if c["g"].claim_opinion_score is not None else float("-inf")),
                 reverse=True)
    for cand in reserve:
        if ctx.get("halt_reason"):
            # 本轮已因服务端拒绝停下（含滚动窗口 403）：剩余储备不提交、也不标记
            # attempted，下一轮可以重新起草。
            break
        decision = _release_decision(ctx) if week_pace is not None and week_pace.week is not None \
            else pace.ReleaseDecision(True, "off", "no pace data")
        if decision.release:
            cand["lines"].append(f"\n*RELEASED FROM QUALITY RESERVE* ({decision.reason})\n")
            outcomes.append(_submit_one(cand["post"], cand["note"], cand["g"], ctx, test_mode,
                                        cand["lines"]))
        else:
            pid = cand["post"].post.post_id
            _log(ctx, "submit", pid, decision="reserve_dropped",
                 reason=f"end of run: {decision.reason}",
                 claim_score=cand["g"].claim_opinion_score)
            with ctx["lock"]:
                quota.mark_attempted(ctx["state"], pid)
    return outcomes


def _submit_one(post: PostWithContext, note, g, ctx, test_mode: bool, lines: list[str]):
    """reserve → submit → commit/拒绝记账。_worker 与储备补交共用同一条提交路径。"""
    post_id = post.post.post_id
    # 提交前再核对一次官方额度（45s 缓存）：起草一条要几分钟，并发 worker
    # 期间官方 remaining 可能已经被用光，此时 reserve 会成功但 submit 必 403。
    # 403 会触发 submit_guard 收紧当日上限，代价比直接放过一条候选更贵。
    if not test_mode and ctx.get("allow_submit", True):
        q_reason = _official_quota_reason(_official_quota(ctx, ttl=45.0))
        if q_reason:
            lines.append(f"\n*SKIPPED — OFFICIAL QUOTA*: {q_reason}\n")
            print("".join(lines) + "\n")
            _log(ctx, "submit", post_id, decision="blocked", reason=q_reason,
                 claim_score=getattr(g, "claim_opinion_score", None))
            return ("blocked", q_reason)
    # Reserve under the lock so concurrent workers cannot both pass the cap.
    state, lock = ctx["state"], ctx["lock"]
    run_cap = int(ctx.get("run_cap") or 0)
    with lock:
        # 本轮额度：并发 worker 可能同时通过 gate，必须在锁内再判一次，
        # 否则一轮会溢出到 concurrency 条（12-12 彩排实测溢出 1 条）。
        if run_cap and int(ctx.get("run_submitted", 0)) >= run_cap:
            ok, reason = False, "run_note_cap"
        elif ctx.get("allow_submit", True):
            ok, reason = quota.reserve(state, post_id,
                                       ignore_day_cap=bool(ctx.get("window_mode")))
        else:
            ok, reason = True, "ok"
    if not ok:
        lines.append(f"\n*SKIPPED BY QUOTA/IDEMPOTENCY*: {reason}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="blocked", reason=reason)
        return ("blocked" if reason != "run_note_cap" else "run_cap", reason)

    try:
        try:
            response = submit_note(note=note, test_mode=test_mode, verbose_if_failed=False)
            note_id = submit_guard.note_id_or_raise(response)
        except Exception as media_exc:
            # 媒体 note 降级重试（2026-12-14）：is_media_note 通道历史 CRH 22.12%
            # （普通 note 10.31%，342 万条全量实测；见 _should_mark_media_note 注释），
            # 但服务端对媒体 note 偶发 403/400。首次失败且本条确实置了该标记时，
            # 去掉标记重试一次，仍失败才按拒绝记账——避免整条已合格的 note 白丢。
            if getattr(note, "is_media_note", False) is not True:
                raise
            _log(ctx, "submit", post_id, decision="media_downgrade",
                 reason=str(media_exc)[:220])
            note.is_media_note = False
            response = submit_note(note=note, test_mode=test_mode, verbose_if_failed=False)
            note_id = submit_guard.note_id_or_raise(response)
    except Exception as exc:  # noqa: BLE001 - 任何提交失败都按"服务端拒绝"记账，绝不记成成功
        detail = _xurl_error_details(exc) if not isinstance(exc, submit_guard.SubmitRejected) \
            else exc.detail
        rej = submit_guard.classify(detail)
        with lock:
            quota.release(state, post_id)
            decision = submit_guard.apply(state, post_id, rej,
                                          window_mode=bool(ctx.get("window_mode")))
            if decision.halted:
                ctx["halt_reason"] = decision.halt_reason
            _persist_state(ctx)
        lines.append(f"\n*SUBMIT REJECTED* kind={rej.kind} status={rej.status}: {detail[:300]}\n")
        if decision.halted:
            lines.append(f"\n{decision.halt_reason}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="rejected", reason=detail[:300],
             status_code=rej.status, kind=rej.kind,
             req=len(getattr(post, "note_request_suggestions", None) or []),
             **decision.as_log())
        if decision.halted:
            _log(ctx, "run", "-", decision="halted", reason=decision.halt_reason,
                 status_code=rej.status, kind=rej.kind)
        if decision.cooldown_s > 0:
            print(f"[submit-guard] rate limited: cooling down {decision.cooldown_s:.0f}s before next post")
            ctx.get("sleep", time.sleep)(decision.cooldown_s)
        return ("rejected", f"{rej.kind}:{rej.status}")

    with lock:
        quota.commit(state, post_id, test_mode=test_mode)
        ctx["run_submitted"] = int(ctx.get("run_submitted", 0)) + 1
        # 每次成功立即落盘：进程中途崩溃也不会丢 seen（跨进程/跨天幂等）。
        _persist_state(ctx)
    lines.append(f"\n*SUCCESSFULLY SUBMITTED NOTE*  id={note_id}\n")
    print("".join(lines) + "\n")
    # Engagement is observation-only telemetry: attached to the submitted
    # event for later CRH correlation. Never read back into selection/gate.
    _log(ctx, "submit", post_id, decision="submitted", note_id=note_id,
         claim_score=g.claim_opinion_score, test_mode=test_mode,
         engagement=getattr(post.post, "engagement", None),
         # 供离线复盘（src/offline/grok_crosscheck.py）配对"帖文→note"，
         # 截断 500 字；只写日志，不参与任何判据。
         post_text=(getattr(post.post, "text", "") or "")[:500],
         note_text=(getattr(note, "note_text", "") or "")[:500],
         # 观测项（不参与判据）：官方 note request 数决定这条帖在 CN 端有没有
         # rater 在看——0 request 的帖几乎拿不到评级，也就没有 CRH。落日志以便
         # 日后把「requested vs 0-request」的 CRH 率分开核对。
         note_request_count=len(getattr(post, "note_request_suggestions", None) or []),
         suggested_link_count=len(getattr(post, "suggested_source_links_with_counts", None) or []),
         # 观测项：本条是否以媒体 note 提交。快照隔天才能看到 isMediaNote，
         # 落日志用于「提交声明 vs 官方回执」对账。
         is_media_note=bool(getattr(note, "is_media_note", False)),
         # 观测项（2026-12-15 补）：提交事件此前不记录 misleading_tags，导致事后
         # 无法核对"最终提交出去的是哪套标签"。历史数据里单 tag 非媒体 note 的
         # CRNH 明显更高（4.62% vs 1.96%），而写出阶段的 note 事件可能有多个候选
         # 版本，只有提交事件能定版，故在此落最终 tags。
         # 取值复用 _tags_of：测试里的 note 是 Mock，直接 list(Mock()) 会抛
         # TypeError 并让整条 worker 崩掉（已被 test_main_summary_smoke 抓到一次）。
         misleading_tags=_tags_of(note))
    return ("submitted", "")


def _persist_state(ctx) -> None:
    """调用方持锁。只在真实提交模式（ctx['persist']）落盘；dry-run 与单测不写文件。"""
    if ctx.get("persist") and ctx.get("state_path"):
        quota.save(ctx["state"], ctx["state_path"])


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


def _print_guard(state: quota.QuotaState, test_mode: bool) -> None:
    """每条退出路径都打印守护行（断线报警 + 周进度），不许默默跑完。"""
    try:
        events = telemetry.read_events(_log_path())
    except (OSError, ValueError) as exc:
        print(f"  ALERT GUARD_UNAVAILABLE: could not read {_log_path()} ({type(exc).__name__})")
        events = []
    for line in guard.alert_lines(state, events, test_mode=test_mode):
        print(f"  {line}")
    for line in guard.week_lines(state):
        print(f"  {line}")
    # 2026-12-16：官方按 AoE（UTC-12）切周。上面的 WEEK 行按 UTC 日期切周，W1 会多算
    # 12-12 00:00–12:00 UTC 的资格轮 note（本账号多算 5 条）。资格线以下面这行为准。
    try:
        times = rolling_window.load_submit_times(_log_path())
        week_pace = pace.snapshot(_log_path())
        lim = pace.effective_limit(times, state.rejections)
        print(f"  {week_pace.line(rolling_window.describe(times, limit=lim))}")
        print("  (WEEK/eligibility lines above count UTC days; the official weekly line is WEEK-AoE)")
        for line in pace.alert_lines(week_pace, lim, rolling_window.remaining(times, limit=lim)):
            print(f"  {line}")
    except Exception as exc:  # noqa: BLE001 - 守护行失败不得中断收尾
        print(f"  ALERT PACE_UNAVAILABLE: {type(exc).__name__}: {str(exc)[:120]}")


def main(num_posts=None, dry_run=False, concurrency=1, test_mode=True,
         sync_seen=True, candidates=None, render_report=False, resume_after_halt=False):
    # 跨进程互斥：两个进程同时跑同一份 state.json 会让 quota.seen 的幂等失效。
    # dry-run 不写 state，不需要锁。
    locked = False
    if not dry_run:
        locked, info = quota.acquire_run_lock(_state_path())
        if not locked:
            print(f"ALERT RUN_LOCKED: {info}. Another main.py is running on the same state; "
                  "do not start a second one. See RUNBOOK 4.8.")
            return
    try:
        return _main(num_posts, dry_run, concurrency, test_mode, sync_seen,
                     candidates, render_report, resume_after_halt)
    finally:
        if locked:
            quota.release_run_lock(_state_path())


def _main(num_posts, dry_run, concurrency, test_mode, sync_seen, candidates,
          render_report, resume_after_halt):
    run_id = telemetry.new_run_id()
    state = quota.load(_state_path())
    quota.prune(state)
    today = quota.utc_day()
    # 2026-12-16：额度模型切成滚动 24h 窗口（实测 10/24h）。日历日 day_caps 不再
    # 参与决策，否则一次 403 会把当天剩余额度整段锁死（12-16 只发 3 条的根因）。
    window_mode = _env_flag("WINDOW_QUOTA", True)
    win_times = rolling_window.load_submit_times(_log_path()) if window_mode else []
    # 2026-12-16：实际上限 = min(.env 的 SERVER_WINDOW_LIMIT, 最近一次额度 403 时的窗口计数)。
    # 官方公式在总数 >=20 后可能把上限从 10 换算到 5，切换时刻本地无法预知。
    all_times = win_times or rolling_window.load_submit_times(_log_path())
    eff_limit = pace.effective_limit(all_times, state.rejections)
    window_remaining0 = rolling_window.remaining(all_times, limit=eff_limit)
    ctx = {
        "run_id": run_id,
        "log_path": _log_path(),
        "state": state,
        "state_path": _state_path(),
        "persist": not dry_run,
        "lock": threading.Lock(),
        "candidates": candidates if candidates is not None else _env_int("N_CANDIDATES", 1),
        "allow_submit": True,
        # 2026-12-16：服务端额度是滚动 24h 窗口（实测 10/24h），不是日历日。
        "window_mode": window_mode,
        # admission 期官方 UrlValidity 逐链接查 HTTP 200；live 期容忍拒 bot 页面。
        "url_gate_mode": "admission" if test_mode else "live",
        # 改造一 + 改造二：域先验配置与闭环降权域，每个 run 读一次。
        "domain_cfg": dprior.config(),
        "domain_tilt": dprior.load_tilted_domains(),
        # 2026-12-16 质量储备：只在 live 生效；节奏按官方 AoE 周界，每个 run 读一次。
        "reserve_on": _env_flag("QUALITY_RESERVE", True) and not test_mode,
        "reserve_bar": _reserve_bar(),
        "pace": pace.snapshot(_log_path()),
        "reserve": [],
        "window_limit": eff_limit,
        "window_remaining0": window_remaining0,
    }
    print(f"Model route: {llm_provider.route_line()}")
    if eff_limit < rolling_window.limit_from_env():
        print(f"Server limit observed: {eff_limit}/24h (a quota 403 at that window count; "
              f".env says {rolling_window.limit_from_env()}). Scheduling uses {eff_limit}.")
    if ctx["reserve_on"]:
        _p = ctx["pace"]
        _d = _release_decision(ctx) if _p.week is not None else None
        print(f"Quality reserve: on · bar claim>={ctx['reserve_bar']:.2f} · {_p.line()} · "
              f"limit {eff_limit}/24h · low-score notes now: "
              f"{'released' if (_d is None or _d.release) else 'held'}"
              f"{'' if _d is None else ' (' + _d.regime + ': ' + _d.reason + ')'}")
    dcfg = ctx["domain_cfg"]
    print(f"Domain prior: table={'loaded' if dcfg.table_loaded else 'MISSING (run src/offline/build_domain_prior.py)'} "
          f"low_threshold={dcfg.low_threshold:.4f} unknown_prior={dcfg.unknown_prior:.4f} "
          f"penalty={dcfg.low_penalty:.2f} tilted_domains={len(ctx['domain_tilt'])}")

    if resume_after_halt and today in state.halts:
        cleared = quota.clear_halt(state, today)
        print(f"Resume after halt: cleared today's halt ({(cleared or {}).get('kind')}) by operator flag")
        _log(ctx, "run", "-", decision="halt_cleared", reason=(cleared or {}).get("reason"))
        if not dry_run:
            quota.save(state, _state_path())
    if today in state.halts:
        h = state.halts[today]
        print(f"{h.get('reason')}\nToday ({today} UTC) is halted since {h.get('ts')}; "
              "no feed fetch, no drafting, no submission. See RUNBOOK 4.6.")
        _log(ctx, "run", "-", decision="halted", reason=h.get("reason"), kind=h.get("kind"),
             status_code=h.get("status"))
        print("\n=== RUN SUMMARY ===")
        _print_guard(state, test_mode)
        return

    if window_mode:
        # 日历日上限彻底不参与，cap 直接对齐「今天已发 + 滚动窗口剩余」。
        cap = quota.daily_count(state, today) + rolling_window.remaining(win_times, limit=eff_limit)
        cap = min(cap, quota.today_cap(state, today, ignore_day_cap=True))
        print(f"Quota mode: rolling 24h — {rolling_window.describe(win_times, limit=eff_limit)}")
    else:
        cap = quota.today_cap(state, today)
    assumed_yield = float(os.getenv("EXPECTED_YIELD", "0.6") or 0.6)
    need = feed_target(cap, assumed_yield)
    fetch_n = need if num_posts is None else num_posts
    # 无论 K 或 CLI 传多大，都不得超过 feed 端点的 max_results 上限（否则 400 崩批）。
    # 分页后总上限是 FEED_TOTAL_MAX；单页 100 的限制由 get_posts_eligible_for_notes 内部处理。
    fetch_n = max(1, min(int(fetch_n), FEED_TOTAL_MAX))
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

    learned = sync_seen_from_api(state, test_mode=test_mode) if sync_seen else 0
    before = len(posts)
    # 2026-12-23：attempted 改软黑名单（默认 12 小时）。永久拉黑会让一个 400 帖的
    # 池子在几轮拒答后被烧空（实测 11:00 那轮只剩 2 条候选），而检索通道刚改过，
    # 旧帖本来就该有第二次机会。
    blocked_ids = set(state.seen) | quota.attempted_active(state)
    posts = [p for p in posts if p.post.post_id not in blocked_ids]
    print(f"Seen sync: +{learned} ids from API; skipped {before - len(posts)} "
          "already-written/attempted posts")
    if not posts:
        _log(ctx, "run", "-", decision="empty_feed", posts_fetched=before)
        print("\n=== RUN SUMMARY ===")
        print(f"  feed: fetched {before}, 0 new after seen/attempted filter "
              "(FEED_EMPTY; see RUNBOOK 4.4)")
        if not dry_run:
            quota.save(state, _state_path())
        _print_guard(state, test_mode)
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
    # 2026-12-12 计分期：语言 / note request / 曝光三道硬过滤（只减处理量，
    # 不改排序与 gate 判据）。依据见 ops/post_filters.py 顶部注释。
    posts, fstats, pre_request = post_filters.apply_all(posts)
    if any(fstats.values()):
        print("Post filters: " + ", ".join(f"{k} dropped {v}" for k, v in fstats.items() if v)
              + f" -> {len(posts)} left")
        _log(ctx, "run", "-", decision="post_filters", **fstats, left=len(posts))
    # 2026-12-23：纯观点帖硬门槛（断供时自动放宽，见 _apply_claim_floor）。
    posts, dropped_claim, kept_claim = _apply_claim_floor(posts)
    if _claim_floor_min() > 0:
        if dropped_claim:
            print(f"Claim-substance filter: dropped {dropped_claim} opinion-only -> {len(posts)} left")
            _log(ctx, "run", "-", decision="claim_floor", dropped=dropped_claim, left=len(posts))
        else:
            # 放宽时必须留痕：否则"过滤器没生效"和"没有纯观点帖"两种情况无法区分。
            print(f"Claim-substance filter: relaxed (substantive {kept_claim} < pool_min {_claim_pool_min()})"
                  f", keeping all {len(posts)}")
            _log(ctx, "run", "-", decision="claim_floor_relaxed",
                 substantive=kept_claim, pool_min=_claim_pool_min(), left=len(posts))
    if not posts and pre_request:
        # 兜底：这一轮确实一条「至少 2 人请求」的帖都没有。按 2 -> 1 -> 0 逐级放宽，
        # 只要还有人请求就优先用请求帖（配额只被通过 gate 的提交消耗，处理
        # 0-request 帖不会吃掉配额，但 CRH 先验低一半）。
        for floor in (1, 0):
            restored, _ = post_filters.filter_note_requests(pre_request, floor=floor)
            if restored:
                posts = restored
                print(f"Note-request filter fallback: relaxed to >={floor}, restored {len(posts)} posts")
                break
        if not posts:
            posts = pre_request
            print(f"Note-request filter fallback: restored {len(posts)} posts")
    # 2026-12-18：软门槛的保底。门槛默认 2（req>=2 单条先验 9.66-10.55% vs req 0/1 的
    # 6.55%），但池子被砍到 REQUEST_POOL_MIN 以下时逐级放宽到 1 / 0，保证 10/天窗口
    # 不断供。只改「这轮处理哪些帖」，不改排序与 gate 判据。
    req_floor = post_filters.request_floor()
    req_pool = post_filters.request_pool_min()
    if req_floor > 0 and posts and len(posts) < req_pool:
        relaxed, used = post_filters.relax_request_floor(pre_request, floor=req_floor, pool_min=req_pool)
        print(f"Note-request floor relaxed: {req_floor} -> {used} (pool {len(relaxed)}/{req_pool})")
        _log(ctx, "run", "-", decision="request_floor_relaxed", from_floor=req_floor,
             to_floor=used, left=len(relaxed))
        posts = relaxed
    # 2026-12-15：req=0 的普通 note 在 live 期必然被 _zero_request_guard 拦掉，
    # 但旧流程是在起草之后才拦，每轮白烧三分之一预算在必丢的帖上。这里把放弃点
    # 前移到起草之前，结果完全等价、只省成本。判据见 post_filters.zero_request_is_deadweight。
    deadweight = post_filters.zero_request_is_deadweight()
    if deadweight:
        kept, dropped0 = post_filters.filter_zero_request_deadweight(posts, True)
        if kept:
            posts = kept
            print(f"Zero-request deadweight: dropped {dropped0} posts (guard would skip them later)")
            _log(ctx, "run", "-", decision="zero_request_skipped", dropped=dropped0,
                 left=len(posts))
        elif _keep_zero_request_when_none():
            print("Zero-request deadweight: all candidates have 0 requests, keeping them "
                  "(ZERO_REQUEST_ALLOW_WHEN_NONE=1)")
        else:
            print("Zero-request deadweight: no candidate has any note request -> "
                  "skipping this round instead of burning a submission slot")
            _log(ctx, "run", "-", decision="zero_request_none_halt", dropped=dropped0,
                 left=0)
            posts = []
    # 帖级可写性预筛（2026-12-14）：实测 40 条真实 feed 只有 27.5% 值得写，
    # 且 note_request 数与可写性无关——按 n_sugg 排会先撞娱乐八卦，模型只能写
    # 细节考据。这里用一次批量 LLM 调用判定，只留可写帖并按其类型优先级排序。
    # 只改处理顺序，不改 gate/阈值/ClaimOpinion 口径；异常一律 fail-open。
    from note_writer import prefilter as _prefilter

    # 2026-12-23 成本闸：纯 cache 后端时，先按真实 query 抽样算覆盖率，0 命中就整轮跳过。
    # 放在 prefilter 之前——prefilter 本身要花一次 LLM，缓存没覆盖时连它都不该跑。
    if posts and _cache_primary_mode() and not os.getenv("PYTEST_CURRENT_TEST"):
        from ops import search_health as _sh
        hits, checked = _sh.cache_coverage(posts)
        print(f"Cache coverage: {hits}/{checked} sampled posts have cached sources")
        _log(ctx, "run", "-", decision="cache_coverage", hits=hits, checked=checked)
        if hits == 0:
            print("Cache coverage: 0 -> skipping this round before any LLM call")
            _log(ctx, "run", "-", decision="cache_coverage_halt")
            posts = []

    if _prefilter.enabled() and posts and not os.getenv("PYTEST_CURRENT_TEST"):
        _before_pf = len(posts)
        posts = _prefilter.apply(
            posts,
            log=lambda ev, **kw: _log(ctx, "prefilter", "-", decision=ev, **kw),
        )
        print(f"Prefilter: {_before_pf} -> {len(posts)} posts after writeability screen")
    if not posts:
        print("No posts left after age/language/note-request/reach filters; nothing to do.")
        _log(ctx, "run", "-", decision="filters_empty", posts_fetched=before, **fstats)
        print("\n=== RUN SUMMARY ===")
        print(f"  feed: fetched {before}, 0 after filters (see RUNBOOK 4.4)")
        if not dry_run:
            quota.save(state, _state_path())
        _print_guard(state, test_mode)
        return
    # Coverage-first Top-K：主指标是 CRH 总数，配额内把最有希望的帖子写满，
    # 而不是 fetch 多少写多少。剩余名额 = cap - 已提交。
    # window_mode 下 cap 已经等于「已发 + 滚动 24h 剩余」，所以两者同式。
    remaining = max(0, cap - quota.daily_count(state, today))
    if remaining == 0:
        print("Daily quota exhausted; nothing to do this run.")
        _log(ctx, "run", "-", decision="quota_exhausted", posts_fetched=before,
             window_mode=window_mode,
             window_remaining=(rolling_window.remaining(win_times, limit=eff_limit)
                               if window_mode else None))
        print("\n=== RUN SUMMARY ===")
        if window_mode:
            print(f"  Day tally (UTC, informational only): {quota.daily_count(state, today)} today")
            print(f"  {rolling_window.describe(win_times, limit=eff_limit)}")
        else:
            print(f"  Daily quota used: {quota.daily_count(state, today)}/{cap} (UTC)")
        _print_guard(state, test_mode)
        return
    k_target = coverage_k(remaining, available=len(posts))
    if len(posts) > k_target:
        print(f"Coverage Top-K: {len(posts)} ranked posts -> top {k_target} "
              f"(remaining quota {remaining}, hit-rate {min(max(float(os.getenv('EXPECTED_POST_HIT_RATE', '1.0') or 1.0), 0.05), 1.0):.2f})")
        posts = posts[:k_target]
    # 2026-12-12 §6.1「作者画像」：对入围候选批量取一次作者资料（一次 /2/users 调用，
    # ≤AUTHOR_PROFILE_MAX 个），产出 tier/flags 观察信号。只读 + fail-open，不改
    # selection_score / gate / 任何阈值；tier 只进 events.jsonl，供后续与 live note
    # 结果离线关联（RUNBOOK §6.2 阶段 B/C，有正收益才升级为过滤）。
    if author_context.enabled() and posts and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            watch = posts[:author_context.max_profiles_from_env()]
            ids = [p.post.author_id for p in watch if p.post.author_id]
            users = author_context.fetch_users(ids)
            profiles = []
            for p in watch:
                prof = author_signal.profile(users.get(str(p.post.author_id)))
                profiles.append(prof)
                _log(ctx, "author_profile", p.post.post_id,
                     author_id=prof.get("author_id"), tier=prof.get("tier"),
                     risk=prof.get("risk"), flags=",".join(prof.get("flags") or []),
                     age_days=prof.get("age_days"), followers=prof.get("followers"))
            print("  " + author_signal.format_line(author_signal.summarize(profiles)))
        except Exception as exc:  # noqa: BLE001 - 画像属附加观察，异常不得中断跑批
            print(f"  [warn] author profile skipped ({type(exc).__name__})")
    # 时间预算：无人值守跑批要在计划任务的 2 小时超时前自己收尾，不能跑到一半
    # 被强杀（强杀会留下未写完的 run 记录）。RUN_BUDGET_MINUTES=0 表示不限。
    budget_min = float(os.getenv("RUN_BUDGET_MINUTES", "0") or 0)
    deadline = (time.monotonic() + budget_min * 60) if budget_min > 0 else None
    # 无产出熔断：时间过半（默认 10 分钟）仍一条 note 都没产出，就收轮。
    np_min = _no_progress_abort_minutes()
    no_progress_deadline = (time.monotonic() + np_min * 60) if np_min > 0 else None
    outcomes = []
    step = max(1, concurrency)
    per_run_cap = _notes_per_run_cap()
    ctx["run_cap"] = per_run_cap
    ctx["run_submitted"] = 0
    # 2026-12-23 轮前检索体检：三个网页通道全挂时整轮跳过，一次 LLM 都不调。
    # 实测依据见 ops/search_health.py 顶部注释；开关 RETRIEVAL_PREFLIGHT 可关。
    if posts and _env_flag("RETRIEVAL_PREFLIGHT", True) and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            ok, detail = search_health.retrieval_ok()
            print("  search preflight: " + ", ".join(f"{k}={v}" for k, v in detail.items()))
            _log(ctx, "run", "-", decision="search_preflight", ok=ok, **detail)
            if not ok:
                print("  Search channels all unavailable; skipping this round with 0 LLM calls "
                      f"({len(posts)} posts left untouched, no attempted marks).")
                ctx["halt_reason"] = "search_preflight_failed"
                posts = []
        except Exception as exc:  # noqa: BLE001 - 体检自身失败不得中断跑批
            print(f"  [warn] search preflight skipped ({type(exc).__name__})")
    for i in range(0, len(posts), step):
        # 本轮提交数封顶（见 _notes_per_run_cap）：dry-run 不计，只统计真实提交。
        if per_run_cap:
            submitted_this_run = sum(1 for o in outcomes if o[0] == "submitted")
            if submitted_this_run >= per_run_cap:
                left = len(posts) - i
                print(f"Per-run note cap {per_run_cap} reached; stopping with {left} posts "
                      "unprocessed (keeps remaining daily quota for later windows).")
                _log(ctx, "run", "-", decision="run_note_cap", skipped=left,
                     per_run_cap=per_run_cap)
                break
        if deadline is not None and time.monotonic() > deadline:
            left = len(posts) - i
            print(f"Run budget {budget_min:.0f} min reached; stopping with {left} posts "
                  "unprocessed (already-submitted notes are final).")
            _log(ctx, "run", "-", decision="budget_exhausted", skipped=left)
            break
        if no_progress_deadline is not None and time.monotonic() > no_progress_deadline:
            good = sum(1 for o in outcomes if o[0] in ("submitted", "dry"))
            if good == 0:
                left = len(posts) - i
                print(f"No-progress abort: {np_min:.0f} min elapsed with 0 notes; "
                      f"stopping with {left} posts unprocessed (no attempted marks).")
                _log(ctx, "run", "-", decision="no_progress_abort", skipped=left,
                     minutes=np_min, processed=len(outcomes))
                ctx["halt_reason"] = f"no_progress_abort ({np_min:.0f}min,0 notes)"
                break
        chunk = posts[i:i + step]
        # 2026-12-14：单帖异常不得炸掉整轮。实测一条非法 misleading_tag 让
        # MisleadingTag(t) 抛 ValueError，f.result() 直接把整个 run 带崩、当天额度报废。
        # 这里把异常收敛成一条 error 结果，剩余帖子继续处理。
        if concurrency > 1:
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                futures = [ex.submit(_worker, p, dry_run, test_mode, ctx) for p in chunk]
                for f, p in zip(futures, chunk):
                    try:
                        outcomes.append(f.result())
                    except Exception as exc:  # noqa: BLE001 - 单帖失败必须可观测且可继续
                        msg = f"{type(exc).__name__}: {exc}"
                        print(f"  [error] worker crashed on {p.post.post_id}: {msg}")
                        outcomes.append(("error", msg))
        else:
            for p in chunk:
                try:
                    outcomes.append(_worker(p, dry_run, test_mode, ctx))
                except Exception as exc:  # noqa: BLE001 - 同上
                    msg = f"{type(exc).__name__}: {exc}"
                    print(f"  [error] worker crashed on {p.post.post_id}: {msg}")
                    outcomes.append(("error", msg))
        # 2026-12-23 检索断线熔断（见 _search_dead_streak 注释）。
        dead_after = _search_dead_abort_after()
        if dead_after:
            streak = _search_dead_streak(outcomes)
            if streak >= dead_after:
                left = len(posts) - (i + step)
                print(f"Search-outage circuit breaker: {streak} consecutive NOT ENOUGH EVIDENCE; "
                      f"stopping with {max(0, left)} posts unprocessed (no attempted marks).")
                _log(ctx, "run", "-", decision="search_dead_abort", streak=streak,
                     skipped=max(0, left))
                ctx["halt_reason"] = f"search_dead_abort (streak={streak})"
                break

    # 2026-12-16 质量储备轮末结算：落后于 AoE 节奏线时按 claim 从高到低补交，
    # 其余标记 attempted（不重复起草）。dry-run 不会产生储备。
    if not dry_run:
        try:
            outcomes.extend(_flush_reserve(ctx, test_mode))
        except Exception as exc:  # noqa: BLE001 - 结算失败不得吞掉已完成的提交
            print(f"  [error] quality reserve flush failed: {type(exc).__name__}: {exc}")
            outcomes.append(("error", f"reserve_flush: {exc}"))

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
    # 只统计本 run（旧代码读整份 events.jsonl，日志累积后数字会无限增长）。
    run_events = [e for e in telemetry.read_events(_log_path()) if e.get("run_id") == run_id]
    weak_candidates = sum(
        1 for e in run_events
        if e.get("stage") == "gate" and e.get("weak_sources_only") is True
    )
    if weak_candidates:
        print(f"  weak-source candidates observed: {weak_candidates} "
              "(diagnostic only; no gate/ retry change)")
    low_domain = sum(1 for e in run_events
                     if e.get("stage") == "gate" and e.get("decision") == "passed"
                     and (e.get("domain_low_share") or 0) > 0)
    passed_n = sum(1 for e in run_events if e.get("stage") == "gate" and e.get("decision") == "passed")
    if passed_n:
        print(f"  low-CRH-domain candidates (passed gate, down-ranked not rejected): {low_domain}/{passed_n}")
    if c.get("rejected"):
        kinds = Counter(str(r).split(":")[0] for s, r in outcomes if s == "rejected")
        print("  server rejections: " + ", ".join(f"{k}={v}" for k, v in kinds.most_common())
              + f" (today total {len(state.rejections.get(today, []))}; see RUNBOOK 4.1/4.6)")
    if ctx.get("halt_reason"):
        print(f"  {ctx['halt_reason']}")
    processed = sum(c.values()) - c["blocked"] - c["halted"]
    if processed:
        good = c["dry"] + c["submitted"]
        print(f"  observed yield: {good}/{processed} = {good / processed:.3f} "
              "(dry+submitted over processed; blocked/halted excluded)")
    print(f"Daily quota used: {quota.daily_count(state, today)}/{quota.today_cap(state, today)} (UTC)"
          + (f" · server-tightened cap today={state.day_caps[today]}" if today in state.day_caps else ""))
    if window_mode:
        # 真正的物理约束：滚动 24h 窗口（日历日口径仅供参考，day_caps 已不参与决策）。
        # 2026-12-16：按轮末的提交记录与观测上限重算（含本轮新增的提交与额度 403），
        # 否则上限掉到 5 后这一行仍按开轮时的 10 显示空位。
        end_times = rolling_window.load_submit_times(_log_path())
        end_limit = pace.effective_limit(end_times, state.rejections)
        print(f"Rolling window: {rolling_window.describe(end_times, limit=end_limit)}"
              " (authoritative quota; day_caps not enforced)")
    print(eligibility.format_line(state))
    if not dry_run:
        quota.save(state, _state_path())
    _print_guard(state, test_mode)
    print(f"Model route: {llm_provider.route_line()}")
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
    parser.add_argument("--resume-after-halt", action="store_true",
                        help="Clear today's server-rejection halt (RUNBOOK 4.7: owner approval required)")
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
        resume_after_halt=args.resume_after_halt,
    )
