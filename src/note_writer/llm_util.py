"""LLM 调用层：支持 xAI（正式）、DeepSeek（离线）与 Qwen 千问（联网/离线两用）三个 provider。

设计原则：
- xAI 路径保持 starter/既有验收完全不变（verify_retry.py 依赖 _make_request 的行为）。
- DeepSeek 走 OpenAI 兼容 chat/completions，用于在没有 Grok credits 时验证流水线。
- Qwen 走百炼 OpenAI 兼容端点：QWEN_OFFLINE=false（默认）用 qwen-plus + enable_search
  联网；QWEN_OFFLINE=true 或 open-weight 档（a3b/27b 等）强制离线，禁止编造 URL。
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
- If you cannot write a correction that is both verifiable from well-established
  knowledge AND accompanied by a real URL present in the Post description,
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
            response = requests.post(responses_url, headers=headers, json=payload, timeout=300)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e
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
            raise Exception(f"Error making request: {response.status_code} {response.text}")
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")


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
            response = requests.post(_DEEPSEEK_URL, headers=headers, json=payload, timeout=300)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            try:
                return data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as e:
                raise Exception(f"Unexpected DeepSeek response shape: {str(data)[:300]}") from e
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")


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
            response = requests.post(_QWEN_URL, headers=headers, json=payload, timeout=300)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == _MAX_RETRIES:
                raise Exception(f"Network error after {_MAX_RETRIES} retries: {e}") from e
            time.sleep(min(_BASE_DELAY * (2 ** attempt), 60))
            continue
        if response.status_code == 200:
            data = response.json()
            _record_usage(data)
            try:
                return data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as e:
                raise Exception(f"Unexpected Qwen response shape: {str(data)[:300]}") from e
        if response.status_code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
            raise Exception(f"Error making request: {response.status_code} {response.text}")
        retry_after = response.headers.get("Retry-After")
        delay = float(retry_after) if retry_after else _BASE_DELAY * (2 ** attempt)
        time.sleep(min(delay, 60))
    raise Exception("Request failed after retries")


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
    """从可能带 markdown fence 的文本里解析出唯一的 JSON 对象。"""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise Exception(f"Model did not return a JSON object: {text[:300]}")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise Exception("Model returned JSON that is not an object")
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


def get_grok_search_json_response(
    prompt: str,
    schema: dict,
    model: str = "grok-4.3",
) -> dict:
    """返回符合 schema 的 dict。

    LLM_PROVIDER=xai（默认）：一次调用让 Grok 搜索 web/X 并以严格 JSON schema 作答。
    LLM_PROVIDER=deepseek：离线 dry-run 路径，无联网工具，禁止编造来源。
    LLM_PROVIDER=qwen：百炼联网档（qwen-plus）或 open-weight 档（强制离线）。
    """
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    if provider == "deepseek":
        return _deepseek_json_response(prompt, schema)
    if provider == "qwen":
        return _qwen_json_response(prompt, schema)
    if provider != "xai":
        raise Exception(
            f"Unknown LLM_PROVIDER={provider!r}; expected 'xai', 'deepseek' or 'qwen'"
        )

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
