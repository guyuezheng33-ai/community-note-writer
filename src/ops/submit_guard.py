"""服务端提交拒绝的识别、记账与退让（改造三，2026-12-05）。

背景（AUDIT.md §3）：本地 quota.effective_cap 是自算的，服务端真实写作额度
（新 writer 10/day 起步，被评 Not Helpful 会掉到 5 或 2）本地看不到。旧路径里
服务端拒绝只会变成一条 decision=error 的 submit 事件，状态码不解析、不降速、
不停机：后面每一帖照样跑 N 次 LLM + evaluate_note + URL 探测再去撞同一堵墙。

本模块只做三件事：
  1. classify(detail) -> Rejection(kind, status)：从 xurl 输出里抠状态码并分类；
  2. note_id_or_raise(response)：xurl 退出码 0 但响应体没有 data.id 时也判为拒绝
     （旧代码会抛 KeyError('data')，状态码与原文全部丢失）；
  3. apply(state, ...)：记账 + 当日降速 + 连续 N 次即当日停机。规则写死在这里，
     阈值可用 env 覆盖，执行方不需要自己判断。

kind 取值（RUNBOOK.md 异常分支按此分类）：
  quota        429/403 且文案含 daily/quota/usage cap/writing limit/notes limit 等额度词 —— 服务端额度用完
  rate_limited 429 其他 —— 限流
  auth         401，或 403 且不含额度文案 —— 鉴权/权限
  duplicate    409，或文案含 already —— 该帖已有本 writer 的 note（只记 seen，不计连续被拒）
  post_saturated 403，文案说"这个帖子上的 AI note 数量已达上限" —— 帖级饱和，只记 seen，
                不计连续被拒、不停机（2026-12-11 真实踩坑：该 403 曾被误判为 auth，
                一条饱和帖直接把当天整批停掉）
  media_ineligible 403，文案说"User is not eligible to write media notes" —— 账号没有
                媒体 note 权限，只影响这一条，只记 seen、不计连续被拒、不停机、不降额度
                （2026-12-13 真实踩坑：同样的误判又停了一整天）
  client       其他 4xx（含 400）
  server       5xx
  unknown      抠不到状态码
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from ops import quota

KINDS = ("quota", "rate_limited", "auth", "duplicate", "client", "server", "unknown",
         "post_saturated", "media_ineligible", "post_ineligible")

_STATUS_PATTERNS = (
    re.compile(r'"status"\s*:\s*"?(\d{3})\b'),
    re.compile(r"\bHTTP/\d(?:\.\d)?\s+(\d{3})\b"),
    re.compile(r"\bstatus(?:\s+code)?[\s:=]+(\d{3})\b", re.IGNORECASE),
    re.compile(r"\b([45]\d\d)\s+(?:Too Many Requests|Forbidden|Unauthorized|Bad Request|Conflict|"
               r"Not Found|Unprocessable|Internal Server Error|Service Unavailable|Bad Gateway)",
               re.IGNORECASE),
)
# 额度类文案（区别于通用限流 "rate limit exceeded"）：服务端说"今天的额度/上限到了"。
_QUOTA_WORDS = re.compile(
    r"daily|quota|usage\s*cap|usagecapexceeded|writing\s+limit|notes?\s+limit|limit\s+of\s+notes|"
    r"too many notes|cap\s+reached|per[- ]day",
    re.IGNORECASE)
_RATE_WORDS = re.compile(r"too many requests|rate[ _-]?limit", re.IGNORECASE)
_DUP_WORDS = re.compile(
    r"already\s+(?:has|have|written|exists|submitted|created|added|posted)|duplicate|"
    r"note\s+already\s+exists", re.IGNORECASE)
# 帖级饱和（2026-12-11 实测原文）：
#   {"detail":"Failed to create a note. The number of AI API notes on this post
#    has reached limit.","status":403,"title":"Forbidden"}
# 这是"这一帖写满了"，与凭据/权限无关，也与当天额度无关：换帖即可继续。
_POST_SATURATED_WORDS = re.compile(
    r"notes?\s+on\s+this\s+post.{0,40}(?:limit|reached|exceeded)|"
    r"this\s+post.{0,40}(?:notes?\s+limit|reached\s+(?:its\s+)?limit)",
    re.IGNORECASE)
# 媒体 note 未授权（2026-12-13 实测原文）：
#   {"detail":"Failed to create a note. User is not eligible to write media notes.",
#    "status":403,"title":"Forbidden"}
# 这不是凭据失效、也不是当天额度用完，而是**账号没有媒体 note 权限**：
# 已被误判为 auth 一天之内把整批停掉（16 条候选直接空转）。只影响带
# is_media_note 的那一条，必须只跳过本帖、不计连续被拒、不停机、不降额度。
_MEDIA_INELIGIBLE_WORDS = re.compile(
    r"not\s+eligible\s+to\s+write\s+media\s+notes?|media\s+notes?\s+(?:are\s+)?not\s+(?:allowed|permitted)",
    re.IGNORECASE)
# 帖本身已不可写（2026-12-23 实测原文，注意是 **400** 而不是 403）：
#   {"detail":"One or more parameters to your request was invalid.",
#    "message":"Failed to create a note. The post is ineligible to write a note via API call.",
#    "title":"Invalid Request","status":400}
# 旧分类会落进 client(400) → 计入连续被拒 → 三条这样的帖（在 feed 里很常见：
# 拉回来合格、起草期间过期/写满）就把整轮停掉；而它其实只影响这一条。
_POST_INELIGIBLE_WORDS = re.compile(
    r"post\s+is\s+ineligible\s+to\s+write\s+a\s+note|"
    r"post\s+(?:has\s+been\s+)?(?:closed|locked)\s+for\s+notes?",
    re.IGNORECASE)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def max_consecutive() -> int:
    """连续被拒 N 次即当日停机。默认 3。"""
    return max(1, _env_int("SUBMIT_MAX_CONSECUTIVE_REJECTIONS", 3))


def cooldown_seconds() -> float:
    """限流后的冷却基数（秒），第 k 次连续被拒冷却 base*2^(k-1)，封顶 300。默认 60。"""
    return max(0.0, _env_float("SUBMIT_COOLDOWN_SECONDS", 60.0))


@dataclass(frozen=True)
class Rejection:
    kind: str
    status: int | None
    detail: str


class SubmitRejected(Exception):
    """xurl 正常退出但响应体不是成功提交（无 data.id）。"""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def note_id_or_raise(response) -> str:
    try:
        nid = response["data"]["id"]
    except (KeyError, TypeError, IndexError):
        nid = None
    if not nid:
        try:
            blob = json.dumps(response, ensure_ascii=False)[:500]
        except (TypeError, ValueError):
            blob = str(response)[:500]
        raise SubmitRejected(f"no data.id in submit response: {blob}")
    return str(nid)


def extract_status(detail: str) -> int | None:
    for pat in _STATUS_PATTERNS:
        m = pat.search(detail or "")
        if m:
            code = int(m.group(1))
            if 400 <= code <= 599:
                return code
    if _RATE_WORDS.search(detail or ""):
        return 429
    return None


def classify(detail: str) -> Rejection:
    text = detail or ""
    status = extract_status(text)
    if _POST_SATURATED_WORDS.search(text):
        kind = "post_saturated"
    elif _MEDIA_INELIGIBLE_WORDS.search(text):
        kind = "media_ineligible"
    elif _POST_INELIGIBLE_WORDS.search(text):
        kind = "post_ineligible"
    elif status == 409 or _DUP_WORDS.search(text):
        kind = "duplicate"
    elif status == 429:
        kind = "quota" if _QUOTA_WORDS.search(text) else "rate_limited"
    elif status == 403:
        kind = "quota" if _QUOTA_WORDS.search(text) else "auth"
    elif status == 401:
        kind = "auth"
    elif status is not None and 400 <= status < 500:
        kind = "client"
    elif status is not None and status >= 500:
        kind = "server"
    else:
        kind = "unknown"
    return Rejection(kind, status, text[:300])


@dataclass(frozen=True)
class GuardDecision:
    streak: int
    halted: bool
    halt_reason: str
    cooldown_s: float
    new_day_cap: int | None
    mark_seen: bool

    def as_log(self) -> dict:
        return {"reject_streak": self.streak, "halted": self.halted,
                "halt_reason": self.halt_reason or None, "cooldown_s": self.cooldown_s,
                "new_day_cap": self.new_day_cap}


def halt_message(kind: str, status: int | None, streak: int) -> str:
    """停机文案写死（RUNBOOK.md §4 逐字引用），执行方不需要解读。"""
    if kind == "auth":
        return (f"HALT auth: server returned {status} on submit. Credentials or writer "
                "permission are not valid. Stop for today; follow RUNBOOK 4.2 (401/403).")
    if kind == "quota":
        return (f"HALT quota: server refused submit with {status} and a limit/quota message "
                f"{streak} time(s) in a row. Server daily limit is below DAILY_NOTE_CAP. "
                "Stop for today; follow RUNBOOK 4.6.")
    return (f"HALT rejections: {streak} consecutive server rejections today "
            f"(last kind={kind}, status={status}). Stop for today; follow RUNBOOK 4.6.")


def window_quota_message() -> str:
    """滚动窗口额度用尽（2026-12-16 实测模型）。"""
    return ("HALT window-quota: server refused submit with a daily-limit message. "
            "Measured quota is 10 notes per ROLLING 24h (not per calendar day); "
            "a slot frees each time an older submission ages out of the window. "
            "This run stops WITHOUT writing a day halt, so a later run today can "
            "continue once the window has room.")


def apply(state: quota.QuotaState, post_id: str, rej: Rejection, now=None,
          cap: int | None = None, window_mode: bool = False) -> GuardDecision:
    """调用方需持锁。记账 -> 降速 -> 必要时停机。返回本次决定，供日志与 RUN SUMMARY。

    window_mode=True（2026-12-16）：服务端额度按滚动 24h 窗口计算，quota 类 403
    不再把 `day_caps[当天]` 收紧到已成功数（那会锁死当天剩余时间），也不落当天
    halt；只停本轮，让窗口恢复后的下一轮继续。
    """
    day = quota.utc_day(now)
    per_post = rej.kind in ("duplicate", "post_saturated", "media_ineligible",
                            "post_ineligible")
    counts = not per_post
    # 2026-12-23：`unknown`（xurl 超时 / 空 stdout / 非 JSON）是**结果未知**的写入——
    # 服务端可能已经落了这条 note。旧逻辑既不记 seen 也不停，下一轮会拿同一帖重新起草
    # 再提交一次：既白付一次 LLM，又去撞 "already created a note for this post"。
    # 处理：计入连续被拒（基础设施坏了要能停下来），但把帖记进 seen（不再重花一次钱）。
    mark_seen_this = per_post or rej.kind == "unknown"
    streak = quota.record_rejection(state, post_id, rej.status, rej.kind, rej.detail, now,
                                    counts_toward_streak=counts)
    submitted_today = quota.daily_count(state, day)
    new_cap: int | None = None
    cooldown = 0.0
    window_blocked = False
    if rej.kind == "quota":
        if window_mode:
            window_blocked = True
        else:
            # 服务端明确说额度用完：今天到此为止，上限收紧到已成功数。
            new_cap = quota.tighten_day_cap(state, day, submitted_today)
    elif rej.kind == "rate_limited":
        # 限流：剩余额度减半 + 指数冷却。
        remaining = max(0, quota.today_cap(state, day, cap) - submitted_today)
        new_cap = quota.tighten_day_cap(state, day, submitted_today + remaining // 2)
        cooldown = min(300.0, cooldown_seconds() * (2 ** max(0, streak - 1)))
    halted, reason = False, ""
    if window_blocked:
        halted = True
        reason = window_quota_message()
    elif rej.kind == "auth" or (counts and streak >= max_consecutive()):
        halted = True
        reason = halt_message(rej.kind, rej.status, streak)
        quota.halt_day(state, day, reason, rej.kind, rej.status, now)
    if mark_seen_this:
        quota.merge_seen(state, [post_id])
    return GuardDecision(streak, halted, reason, cooldown, new_cap, mark_seen_this)
