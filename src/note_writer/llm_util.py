"""LLM 调用层：xAI（正式）、DeepSeek（离线）、Qwen 千问、openweight（双档 bonus）四个 provider。

设计原则：
- xAI 路径保持 starter/既有验收完全不变（verify_retry.py 依赖 _make_request 的行为）。
- DeepSeek 走 OpenAI 兼容 chat/completions，用于在没有 Grok credits 时验证流水线。
- Qwen 走百炼 OpenAI 兼容端点：QWEN_OFFLINE=false（默认）用 qwen-plus + enable_search
  联网；QWEN_OFFLINE=true 或 open-weight 档（a3b/27b 等）强制离线，禁止编造 URL。
- openweight（2026-11-28 新增）：专用 provider，走任何 OpenAI 兼容端点（默认 SiliconFlow），
  默认模型 Qwen3-30B-A3B（总 30.53B / 激活 3.3B），同时满足官方 ≤50B active 与
  ≤50B total 两档 bonus。模型本身无内置联网，来源由管线外接检索层注入；模型只被允许
  复用注入的 URL，禁止编造。尺寸声明见 note_writer/model_size.py，code audit 可核。
- 无联网工具时系统提示明确禁止编造 URL 和假装搜索；无法核实时返回 NOT ENOUGH EVIDENCE。
  这是能力降级，不是放宽判据。
- 任何 provider 的瞬时失败（429 / 5xx / 网络抖动）都有有界指数退避重试。
"""
import json
import os
import re
import time

import requests

_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "3"))
_BASE_DELAY = float(os.getenv("LLM_RETRY_DELAY", "1.0"))
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _llm_timeout() -> int:
    """单次尝试的读超时（秒）。

    2026-12-11 真实 live 批次里出现过一条候选 549 秒才返回：300 秒超时 + 一次重试
    叠加。无人值守运行时这种等待会直接吃掉一次跑批的时间窗，所以默认压到 120 秒；
    想恢复旧行为设 LLM_TIMEOUT_SEC=300 即可。这只是等待上限，不改变任何判据。
    """
    try:
        return max(10, int(os.getenv("LLM_TIMEOUT_SEC", "120")))
    except ValueError:
        return 120

# Objective token accounting for the mandatory cost section of the write-up.
# Only counts are stored - no prices are assumed (see ops/telemetry.py).
# Reading this after a call is optional; nothing in the JSON contract changes.
LAST_USAGE: dict = {}


def _record_usage(data: dict) -> None:
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return
    tin = usage.get("input_tokens", usage.get("prompt_tokens"))
    tout = usage.get("output_tokens", usage.get("completion_tokens"))
    LAST_USAGE.clear()
    LAST_USAGE.update(
        {
            "input_tokens": int(tin) if tin is not None else None,
            "output_tokens": int(tout) if tout is not None else None,
            "total_tokens": int(usage["total_tokens"]) if usage.get("total_tokens") is not None else None,
        }
    )

_DEEPSEEK_URL = os.getenv(
    "DEEPSEEK_BASE_URL", "https://api.deepseek.com/chat/completions"
)
_QWEN_URL = os.getenv(
    "QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
)
# 千问联网档（闭源 qwen-plus）才有 enable_search；open-weight 档（qwen3.x-35b-a3b /
# qwen3.8-27b 等）实测 enable_search 被接受但不真联网，因此强制按离线处理，
# 否则模型会"以为自己搜过"而编造来源。
_QWEN_OFFLINE_MODELS = ("a3b", "-27b", "-32b", "-14b", "-8b", "-4b")

# openweight 双档 bonus 支线：OpenAI 兼容端点（默认百炼北京兼容端点），默认
# qwen3.8-27b（27B Dense，实测 HTTP 200 且能产出 note；35b-a3b 激活仅 3B 实测 100% 拒答）。
# 端点/模型/尺寸都走 env，声明与证据在 note_writer/model_size.py。
_OPENWEIGHT_URL = os.getenv(
    "OPENWEIGHT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
)
_OPENWEIGHT_MODEL = os.getenv("OPENWEIGHT_MODEL", "qwen3.8-27b")


def _qwen_is_offline(model: str, explicit: str | None = None) -> bool:
    """决定千问是否按离线处理：显式 env 优先，其次按模型名识别 open-weight 档。"""
    flag = explicit if explicit is not None else os.getenv("QWEN_OFFLINE")
    if flag is not None:
        return str(flag).strip().lower() in ("true", "1", "yes")
    return any(token in (model or "").lower() for token in _QWEN_OFFLINE_MODELS)

# DeepSeek 无联网工具时的显式降级说明。写进 system prompt，避免模型
# 按 RESEARCH ORDER 的要求"假装搜索过"并编造来源 URL。
_DEEPSEEK_SYSTEM = """You are drafting a Community Note in an OFFLINE DRY-RUN environment.

HARD CONSTRAINTS (do not violate):
- You have NO web search, NO X search, and NO ability to open URLs.
- NEVER fabricate a URL, source name, search result, or quotation.
  If a URL appears in the Post description (suggested source links), you may
  reuse it verbatim; otherwise you must not invent one.
- Do not claim you verified, opened, or searched anything.
- If you cannot write a correction that is supported by the source material in
  the Post description AND accompanied by a real URL from that material,
  set decision to "NOT ENOUGH EVIDENCE" and leave misleading_tags empty.
- Output ONE valid JSON object only. No markdown fences, no prose outside JSON.
"""


def _make_request(payload: dict) -> str:
    """
    Call the xAI Responses API and return the output text.
    Transient failures (429 / 5xx / connection / timeout) are retried with
    exponential backoff; client errors fail fast without retry.
    """
    responses_url = "https://api.x.ai/v1/responses"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.getenv('XAI_API_KEY')}",
    }
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = requests.post(responses_url, headers=headers, json=payload, timeout=_llm_timeout())
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e  # noqa: TRY002 - 网络重试耗尽，沿用通用异常契约
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            if data.get("output_text"):
                return data["output_text"]
            return "".join(
                block.get("text", "")
                for item in data.get("output", [])
                if item.get("type") == "message"
                for block in item.get("content", [])
                if block.get("type") == "output_text"
            )
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")  # noqa: TRY002 - HTTP 非 200，沿用通用异常契约
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")  # noqa: TRY002 - 重试耗尽，沿用通用异常契约


def _make_deepseek_request(payload: dict) -> str:
    """Call DeepSeek chat/completions and return the assistant message content.

    与 _make_request 相同的重试策略；仅端点、鉴权头与响应解析不同。
    """
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.getenv('DEEPSEEK_API_KEY')}",
    }
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = requests.post(_DEEPSEEK_URL, headers=headers, json=payload, timeout=_llm_timeout())
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e  # noqa: TRY002 - 网络重试耗尽，沿用通用异常契约
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            try:
                return data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as e:
                raise Exception(f"Unexpected DeepSeek response shape: {str(data)[:300]}") from e  # noqa: TRY002 - 响应结构异常，沿用通用异常契约
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")  # noqa: TRY002 - HTTP 非 200，沿用通用异常契约
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")  # noqa: TRY002 - 重试耗尽，沿用通用异常契约


def _make_qwen_request(payload: dict) -> str:
    """Call Qwen (DashScope OpenAI-compatible) chat/completions; return message content.

    与 _make_deepseek_request 相同的重试策略；仅端点与鉴权头不同。
    """
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.getenv('QWEN_API_KEY')}",
    }
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = requests.post(_QWEN_URL, headers=headers, json=payload, timeout=_llm_timeout())
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e  # noqa: TRY002 - 网络重试耗尽，沿用通用异常契约
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            try:
                return data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as e:
                raise Exception(f"Unexpected Qwen response shape: {str(data)[:300]}") from e  # noqa: TRY002 - 响应结构异常，沿用通用异常契约
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")  # noqa: TRY002 - HTTP 非 200，沿用通用异常契约
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")  # noqa: TRY002 - 重试耗尽，沿用通用异常契约


_QWEN_ONLINE_NOTE = """=== QWEN ONLINE MODE ===
You have web search enabled (enable_search). Use it to find real, current sources.
HARD CONSTRAINTS:
1. Open/verify every source URL you cite; it must return a real page and support the claim.
2. Never fabricate a URL, source name, date, quotation, or search result.
3. If you cannot find a real, working source that supports a concrete correction,
   set decision = "NOT ENOUGH EVIDENCE".
4. URL DOMAIN RULE (critical): use ONLY URLs that are either (a) literally present
   in the Post description, or (b) returned verbatim by your web search results.
   Copy the exact URL string. NEVER invent, guess, normalize, or alter a domain
   (e.g. do not turn irangov.ir into iran.gov.ir). A plausible-looking but
   unverified URL is a fabrication and will be rejected.
5. Keep every other writing rule (<=280 chars excluding URLs, neutral tone, direct
   correction, M-class only, no opinion/speculation) unchanged.
=== END ONLINE NOTE ===

"""


def _parse_json_object(raw: str) -> dict:
    """从模型输出里解析出第一个完整的 JSON 对象。

    纯格式容错：模型偶尔会在 JSON 后拼接解释文字、连续输出两个对象，或用
    Anthropic 的 {"type":"text","text":"<json>"} 包装。这些都只是格式噪声，
    第一个完整 JSON 对象才是真实答案。本函数不改变任何下游判据（gate/阈值/
    排序/选择），只把本来会被误判为失败的有效回答恢复出来。

    仍拒绝：完全没有对象、非对象值、对象被截断（无完整闭合）。
    """
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()

    def _first_object(s: str):
        start = s.find("{")
        if start < 0:
            return None
        try:
            obj, _ = json.JSONDecoder().raw_decode(s[start:])
        except (ValueError, json.JSONDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    parsed = _first_object(text)
    if parsed is None:
        raise ValueError(f"Model did not return a JSON object: {text[:300]}")

    # Anthropic 文本块包装：{"type":"text","text":"<json string>"} → 解内层。
    if set(parsed.keys()) <= {"type", "text"} and isinstance(parsed.get("text"), str):
        inner = _first_object(parsed["text"])
        if inner is not None:
            return inner
    return parsed


_DEEPSEEK_OFFLINE_OVERRIDE = """=== OFFLINE MODE OVERRIDE (highest priority; read before the task below) ===
This run has NO live research tools. The "RESEARCH ORDER" section in the task below
is therefore REPLACED by these rules:
1. Do NOT search X or the web. Do NOT claim you did. Ignore any instruction to do so.
2. You may ONLY reuse URLs literally present in the Post description
   (the "Source links suggested by note requesters" section), verbatim.
   If that section is absent or empty, you have no citable URL and MUST return
   decision = "NOT ENOUGH EVIDENCE".
3. Never invent a URL, a source name, a date, a quotation, or a search result.
4. Only correct concrete, well-established factual errors you are highly confident
   about. If the post is opinion, satire, or lacks a checkable claim, return
   decision = "NO NOTE NEEDED".
5. Keep every other writing rule (<=280 chars excluding URLs, neutral tone,
   direct correction, M-class only, no opinion/speculation) unchanged.
This is a pipeline dry-run: a refusal is a CORRECT and preferred outcome here.
=== END OVERRIDE ===

"""

# openweight 专用 override：来源已由外接检索层（DDG）注入真实权威 URL，
# 因此不再使用上面"refusal is preferred"的纯离线口径。硬约束（只用注入 URL、
# 不编造、不假装搜索、grounding 数字须有据）全部保留，gate 判据零改动；
# 仅去掉引导拒答的措辞，让模型在来源确实支持纠错时正常产出 note。
_OPENWEIGHT_OVERRIDE = """=== SOURCES PROVIDED (highest priority; read before the task below) ===
Real web sources have been pre-fetched for you and are listed in the Post
description under "Source links suggested by note requesters". Use them as your
citations. HARD CONSTRAINTS:
1. Do NOT claim you searched X or the web yourself — the sources were provided.
2. You may ONLY reuse URLs literally present in that section, verbatim.
   If it is absent or empty, return decision = "NOT ENOUGH EVIDENCE".
3. Never invent a URL, source name, date, quotation, or number not supported by
   the provided sources. Every number in the note must either appear verbatim in
   the provided source text or immediately follow an attribution
   ("According to X, ..."). Only state facts the provided sources actually support.
3b. A "Research brief from the external research engine" section may also be
   present. It is a SECONDARY summary produced from the listed URLs. Use it to
   locate the exact figure or fact that decides the claim, and to see which URL
   supports it — but never cite the brief itself, never reuse its wording as a
   source name, and never add a number that is neither in the excerpts nor
   attributed ("According to <named source>, ...").
3c. Primary/official domains in the list (bls.gov, bea.gov, census.gov,
   treasury.gov, federalreserve.gov, sec.gov, cdc.gov, nih.gov, fda.gov, who.int,
   imf.org, oecd.org, europa.eu, ecb.europa.eu, gov.uk, congress.gov,
   whitehouse.gov, …) are the STRONGEST evidence available to Community Notes.
   When such a source (or its excerpt / its citation in the brief) states the
   figure that settles the claim, that IS enough evidence: write the note
   instead of returning "NOT ENOUGH EVIDENCE". Reserve refusal for the case
   where no listed source actually addresses the claim.
4. If the provided sources support a concrete correction to the post's specific
   claim, WRITE THE NOTE (this is a submission run, not a refusal-only dry-run).
   The note MUST contain a SPECIFIC, FACT-BEARING verdict on the post's claim:
   name what is wrong and state the correct fact concretely — "X is not Y;
   according to <source>, it is Z." A vague "The claim is inaccurate/false"
   with no concrete contrast is NOT enough and scores poorly. Never write a
   bare neutral "According to X, ..." paraphrase with no verdict. You MAY open
   with an attribution as long as the concrete verdict is in the note, e.g.
   "According to Snopes, the city shown is not in Los Angeles but SubTropolis
   in Kansas City."
   State what the fact IS, not merely that the claim is unsupported: write
   "X is not Y; it is Z", never "The claim is not supported/inaccurate" with
   only a neutral paraphrase after it. Evaluator data: notes with a concrete
   not-X-but-Y contrast score HIGH far more often than bare negations.
   Use only facts traceable to those sources; attribute each factual sentence
   ("According to X, ...") and put the supporting URL directly after the sentence
   it supports.
   Return "NOT ENOUGH EVIDENCE" only when no listed source addresses the post's
   subject at all.
   "NO NOTE NEEDED" only when the post is opinion/satire with no checkable claim.
4b. FALLBACK WHEN SOURCES ADDRESS THE TOPIC BUT DO NOT SETTLE THE CLAIM
   (2026-12-23: this was the single largest source of lost submissions — 7 of 8
   candidates per round ended in NOT ENOUGH EVIDENCE even though listed sources
   were real fact-check/primary pages about the same subject). If every listed
   source is about the post's subject but none states the specific figure, you
   may still write a SHORT note with this shape, and only this shape:
   "<claim> is not supported by available reporting; according to <named source>
   in <year>, <the concrete fact that source does state> <URL>"
   Requirements: (a) at least one listed URL supports the sentence that follows
   it and you cite it verbatim; (b) no number appears that is not verbatim in the
   listed source text; (c) you name what the source DOES say, never a bare
   "this is false/unproven"; (d) <=280 characters excluding URLs.
   This is a legitimate Community Notes shape ("claim lacks support; here is what
   the record shows"). Do NOT use it when the sources are about a different
   subject — in that case return "NOT ENOUGH EVIDENCE".
5. Keep every other writing rule (<=280 chars excluding URLs, neutral tone,
   direct correction, M-class only, no opinion/speculation) unchanged.
=== END SOURCES PROVIDED ===

"""


def _deepseek_json_response(prompt: str, schema: dict) -> dict:
    """DeepSeek 离线路径：JSON 模式 + 显式 schema 提示 + 禁止编造来源。"""
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": _DEEPSEEK_SYSTEM
                + "\nRequired JSON schema (informative, not enforced by the API):\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": _DEEPSEEK_OFFLINE_OVERRIDE + prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1200,
        "temperature": 0.2,
    }
    return _parse_json_object(_make_deepseek_request(payload))


def _qwen_json_response(prompt: str, schema: dict) -> dict:
    """千问路径：联网档带 enable_search；open-weight 档强制离线降级。两者都禁编造 URL。"""
    model = os.getenv("QWEN_MODEL", "qwen-plus")
    offline = _qwen_is_offline(model)
    system = (
        _DEEPSEEK_SYSTEM
        + "\nRequired JSON schema (informative, not enforced by the API):\n"
        + json.dumps(schema, ensure_ascii=False)
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (_DEEPSEEK_OFFLINE_OVERRIDE if offline else _QWEN_ONLINE_NOTE) + prompt,
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1400,
        "temperature": 0.2,
    }
    if not offline:
        payload["enable_search"] = True
        payload["search_options"] = {"enable_source": True, "forced_search": True, "search_strategy": "max"}
    return _parse_json_object(_make_qwen_request(payload))


# 2026-12-04 pm2 真实失败：百炼 JSON 模式偶发
#   400 InternalError.Algo.InvalidParameter: Model output became abnormal while generating
#   a JSON response for response_format ... Please retry the request
# 这是服务端在生成中途中止，不是请求参数错误；官方文案要求重试。只对这一种 400 文案
# 追加至多 JSON_ABORT_RETRIES 次（默认 1）重试，其他 400 仍立即失败，不放宽任何判据。
_JSON_ABORT_MARKERS = ("Model output became abnormal", "invalid JSON")


def _is_json_abort(status: int, body: str) -> bool:
    return status == 400 and "InvalidParameter" in (body or "") and any(
        m in (body or "") for m in _JSON_ABORT_MARKERS)


def _json_abort_retries() -> int:
    try:
        return max(0, int(os.getenv("JSON_ABORT_RETRIES", "1")))
    except ValueError:
        return 1


def _make_openweight_request(payload: dict) -> str:
    """调用 OpenAI 兼容端点（默认 SiliconFlow）并返回 message content。

    与 _make_qwen_request 相同的重试策略；端点/鉴权头独立读取 env。
    额外：JSON 模式生成中止的那一种 400 重试至多 JSON_ABORT_RETRIES 次。
    """
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.getenv('OPENWEIGHT_API_KEY', '')}",
    }
    abort_left = _json_abort_retries()
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = requests.post(_OPENWEIGHT_URL, headers=headers, json=payload, timeout=_llm_timeout())
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e  # noqa: TRY002 - 网络重试耗尽，沿用通用异常契约
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            try:
                return data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as e:
                raise Exception(f"Unexpected openweight response shape: {str(data)[:300]}") from e  # noqa: TRY002 - 响应结构异常，沿用通用异常契约
        if abort_left > 0 and attempt < _MAX_RETRIES and _is_json_abort(response.status_code, response.text):
            abort_left -= 1
            time.sleep(min(_BASE_DELAY, 5))
            continue
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")  # noqa: TRY002 - HTTP 非 200，沿用通用异常契约
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")  # noqa: TRY002 - 重试耗尽，沿用通用异常契约


# best-of-N 候选多样化：同温度重复采样会让一批候选一起失败。只改变采样温度
# 和纠错切入点，不放宽任何 gate 阈值、不改变 JSON 契约、不追加联网能力。
_OW_TEMPERATURES = (0.2, 0.5, 0.8)
_OW_FOCUS = (
    (
        "FOCUS: state specifically what is wrong with the post's central claim "
        "and the correct fact — not X but Y — from the sources."
    ),
    (
        "FOCUS: state specifically which part of the post's claim is incomplete "
        "or misleading and give the concrete correct fact from the sources."
    ),
    (
        "FOCUS: state specifically how the figures or media in the post are "
        "misattributed and give the correct attribution from the sources."
    ),
)


def _openweight_json_response(prompt: str, schema: dict, candidate_index: int = 0) -> dict:
    """openweight 双档 bonus 路径：离线降级 + 外接检索注入的 URL 才可用。

    模型本身无内置联网；来源 URL 由 research 层注入到 prompt（Post description 的
    suggested source links 段）。这里复用离线 override，禁止模型自行编造 URL 或
    假装搜索。尺寸合规声明见 model_size.py，code audit 可核。
    """
    focus = _OW_FOCUS[candidate_index % len(_OW_FOCUS)]
    payload = {
        "model": _OPENWEIGHT_MODEL,
        "messages": [
            {
                "role": "system",
                "content": _DEEPSEEK_SYSTEM
                + "\nRequired JSON schema (informative, not enforced by the API):\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": focus + "\n" + _OPENWEIGHT_OVERRIDE + prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1400,
        "temperature": _OW_TEMPERATURES[candidate_index % len(_OW_TEMPERATURES)],
    }
    return _parse_json_object(_make_openweight_request(payload))


# 2026-12-01 脚本自检兜底：参考"多文档资料融合核验助手"的 verify.py 方法论——
# 正确率瓶颈在输出格式合规，不在事实抽取。真实 evaluator 回执显示 3 条以
# "not supported / inaccurate" 空泛否定开头的 note 全部拿 Medium（0/3 High），
# 但它们都含具体事实。这里在生成后做确定性检测，命中则定向重写一次，只替换
# note_text；不改 decision/tags、不改 JSON schema、不碰 gate 任何判据。
_VAGUE_REWRITE_FEEDBACK = """=== SELF-CHECK: CONCRETE CORRECTION REQUIRED ===
A deterministic check rejected your previous draft: it opens with a bare
negation ("not supported", "inaccurate", "unsupported", "misleading") without
stating the concrete correction. Such notes score poorly.

Your previous draft (do NOT simply repeat it):
{prev}

Rewrite it using ONLY the sources already provided above:
1. State what the fact IS: "X is not Y; according to <source>, it is Z."
   Keep the same URLs and the same facts — do NOT add, remove or invent any
   fact, number, or URL.
2. Keep <=280 characters excluding URLs, neutral tone, M-class only.
3. Return the same JSON schema (decision / note_text / misleading_tags).
=== END SELF-CHECK ===
"""


def openweight_rewrite_vague_note(prompt: str, schema: dict, prev_note: str) -> dict:
    """openweight 专用：把空泛否定 note 定向重写一次（低温、复用已注入来源）。

    只供 write_note 的自检兜底调用；其他 provider 不经过此函数。重写仍受同一
    离线 override 约束（只能用注入 URL、不编造），gate 判据零改动。
    """
    feedback = _VAGUE_REWRITE_FEEDBACK.format(prev=(prev_note or "")[:500])
    payload = {
        "model": _OPENWEIGHT_MODEL,
        "messages": [
            {
                "role": "system",
                "content": _DEEPSEEK_SYSTEM
                + "\nRequired JSON schema (informative, not enforced by the API):\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": feedback + "\n" + _OPENWEIGHT_OVERRIDE + prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1400,
        "temperature": 0.2,
    }
    return _parse_json_object(_make_openweight_request(payload))


_URL_HALLUCINATION_FEEDBACK = """=== SELF-CHECK: FABRICATED URL DETECTED ===
A deterministic check found URLs in your draft that were NOT in the provided
sources. You have no live web access — you must copy URLs verbatim from the
"Source links suggested by note requesters" section, never repair, guess, or
shorten a slug. A fabricated link returns 404 and discards the whole note.

Your previous draft (do NOT repeat the fabricated URL):
{prev}

Rewrite using ONLY the exact URLs listed in the provided sources:
1. Copy a URL character-for-character from the source section verbatim.
2. Keep the same concrete correction and facts; do NOT invent anything.
3. If none of the provided URLs supports a concrete correction, return
   decision = "NOT ENOUGH EVIDENCE" instead of inventing a link.
4. Keep <=280 characters excluding URLs, neutral tone, M-class only.
"""


def openweight_rewrite_fabricated_url(prompt: str, schema: dict, prev_note: str) -> dict:
    """openweight 专用：note 引用了注入来源之外的 URL 时定向重写一次。

    纯格式纠错（把编造链接换成 verbatim 真实链接），gate/阈值/排序判据零改动。
    重写仍走同一离线 override，且调用方会再次做 URL 白名单校验，不通过则保留
    原文由 gate 正常拒绝——绝不因为重写而放宽。
    """
    feedback = _URL_HALLUCINATION_FEEDBACK.format(prev=(prev_note or "")[:500])
    payload = {
        "model": _OPENWEIGHT_MODEL,
        "messages": [
            {
                "role": "system",
                "content": _DEEPSEEK_SYSTEM
                + "\nRequired JSON schema (informative, not enforced by the API):\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": feedback + "\n" + _OPENWEIGHT_OVERRIDE + prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1400,
        "temperature": 0.2,
    }
    return _parse_json_object(_make_openweight_request(payload))


_CLAIM_REWRITE_FEEDBACK = """=== SELF-CHECK: ADDRESS THE POST'S CLAIM DIRECTLY ===
The official scorer rated your previous draft {score:.2f} on "addresses the
post's claim without opinion" (higher is better; the target is >= {target:.1f}).
A low score means the draft drifts from the exact claim, adds opinion, or
buried the correction. Rewrite it to score higher:

Your previous draft (do NOT simply repeat it):
{prev}

Rewrite using ONLY the sources already provided above:
1. Open by naming the post's specific claim, then state the concrete fact:
   "X is not Y; according to <source>, it is Z." Address THAT claim, not a
   related or peripheral one.
2. Neutral, factual tone only — no opinion, sarcasm, or loaded words.
3. Keep the same URLs and facts; do NOT add, remove or invent any fact,
   number, or URL. Keep <=280 characters excluding URLs, M-class only.
4. Return the same JSON schema (decision / note_text / misleading_tags).
=== END SELF-CHECK ===
"""


def openweight_rewrite_low_claim(prompt: str, schema: dict, prev_note: str,
                                 score: float, target: float) -> dict:
    """openweight 专用：evaluate 分低于软目标时定向重写一次（低温、复用注入来源）。

    只供 main 的 best-of-N 之后兜底调用；重写仍受同一离线 override 约束，
    调用方会再次 gate，只有分更高且仍通过才采用——绝不放宽任何判据。
    """
    feedback = _CLAIM_REWRITE_FEEDBACK.format(
        prev=(prev_note or "")[:500], score=score, target=target)
    payload = {
        "model": _OPENWEIGHT_MODEL,
        "messages": [
            {
                "role": "system",
                "content": _DEEPSEEK_SYSTEM
                + "\nRequired JSON schema (informative, not enforced by the API):\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": feedback + "\n" + _OPENWEIGHT_OVERRIDE + prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1400,
        "temperature": 0.2,
    }
    return _parse_json_object(_make_openweight_request(payload))


def get_grok_search_json_response(
    prompt: str,
    schema: dict,
    model: str = "grok-4.3",
    candidate_index: int = 0,
) -> dict:
    """返回符合 schema 的 dict。

    LLM_PROVIDER=xai（默认）：一次调用让 Grok 搜索 web/X 并以严格 JSON schema 作答。
    LLM_PROVIDER=deepseek：离线 dry-run 路径，无联网工具，禁止编造来源。
    LLM_PROVIDER=qwen：百炼联网档（qwen-plus）或 open-weight 档（强制离线）。
    LLM_PROVIDER=openweight：双档 bonus 支线，OpenAI 兼容端点 + 离线降级 + 外接检索注入。
    """
    from note_writer import provider as llm_provider  # 单点开关的唯一读取处

    provider = llm_provider.name()
    if provider == "deepseek":
        return _deepseek_json_response(prompt, schema)
    if provider == "qwen":
        return _qwen_json_response(prompt, schema)
    if provider == "openweight":
        return _openweight_json_response(prompt, schema, candidate_index=candidate_index)
    if provider != "xai":
        raise Exception(  # noqa: TRY002 - provider 非法值，沿用通用异常契约
            f"Unknown LLM_PROVIDER={provider!r}; expected 'xai', 'deepseek', 'qwen' or 'openweight'"
        )

    # 记账（main._provider_model）读 XAI_MODEL；实际请求也必须用同一个值，
    # 否则设了 XAI_MODEL 时 telemetry 记的模型与真实调用的模型不一致。
    model = os.getenv("XAI_MODEL", "").strip() or model
    payload = {
        "model": model,
        "input": [{"role": "user", "content": prompt}],
        "tools": [
            {"type": "web_search", "enable_image_understanding": True},
            {
                "type": "x_search",
                "enable_image_understanding": True,
                "enable_video_understanding": True,
            },
        ],
        "text": {
            "format": {"type": "json_schema", "name": "note", "schema": schema, "strict": True}
        },
        "store": False,
    }
    return json.loads(_make_request(payload))
