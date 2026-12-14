"""帖级可写性预筛（post-level writeability prefilter）。

2026-12-14 实测动机（本地 40 条真实 feed 帖，qwen3.8-27b 判定）：
  - 只有 27.5% 的帖"值得写 note"（含可被第三方证据纠正的具体虚假/误导主张）；
  - 被判定可写的帖里 72.7% 带媒体；
  - **note_request_suggestions 与可写性完全无关**：n_sugg=0 的帖有 8 条可写，
    n_sugg 高的反而是娱乐八卦（Huda / Pawn Stars / Kai Cenat 一类），
    模型只能在那种帖上写"细节考据"，这正是 12-11~12-14 二十条 0 CRH 的选帖层根因。

所以：先用一次批量 LLM 调用把"值不值得写"判出来，再在通过的帖里按
类型/媒体/需求数/曝光/新鲜度排序。判据只决定处理顺序与是否进入写作，
不改任何 gate、阈值、ClaimOpinion 口径。

设计约束：
  - 只用当前 provider 的模型（openweight = qwen3.8-27b，与 bonus 申报一致），
    绝不引入申报外模型；
  - fail-open：任何异常、解析失败、或"可写比例离谱低"（<5%，几乎必是模型抽风）
    都回退为不筛（原序返回），绝不让预筛把跑批打死或饿死；
  - 结果按帖缓存到 data/ops/prefilter_cache.json，重复跑批不重复花钱。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from data_models import PostWithContext

_BATCH = int(os.getenv("PREFILTER_BATCH", "8") or 8)
_MAX_POSTS = int(os.getenv("PREFILTER_MAX", "60") or 60)
_CACHE_PATH = os.getenv(
    "PREFILTER_CACHE", "data/ops/prefilter_cache.json"
)
# 判定类型 -> 排序权重。历史 342 万条实测 CRH 率：media 14.09% / context 12.49%
# / fact 12.27% / outdated 11.26% / unverified 11.99%，media 最高且 CRNH 最低(0.8%)。
_TYPE_PRIORITY = {
    "media": 5,
    "fact": 4,
    "context": 3,
    "outdated": 3,
    "unverified": 2,
    "none": 0,
}

_PROMPT_HEAD = (
    "Judge each post: is a Community Note warranted? A note is warranted ONLY if the "
    "post states a specific checkable factual claim that is false or misleading and "
    "could be corrected with credible public evidence.\n"
    "Never warrant: opinion, jokes/sarcasm, personal/celebrity gossip, vague outrage, "
    "or posts with nothing factually wrong.\n"
    "Type one of: media / fact / context / outdated / unverified / none.\n"
    "Answer with JSON only, no reasoning, no prose:\n"
    '[{"i":0,"w":1,"t":"media"}]\n'
    "POSTS:\n"
)


def enabled() -> bool:
    """默认关闭（2026-12-14 实测后决定）。

    实测结论：预筛判得准（40 条真实 feed 判出 27.5% 可写，与写 note 模型的
    拒答一致），但 dashscope 上的 qwen3.8-27b 对长文本/敏感内容批次会 ReadTimeout
    （串行 8 条一批仍 90s 超时，假帖 bench 只要 19s），单日成本 10-20 分钟且不稳定。
    而我们每天只有 5-10 条配额、候选 172 条、单条写 note 仅 20s——直接靠写 note
    模型的拒答来筛，最多多试 20-30 帖（≈10 分钟），完全够用，不需要预筛。
    需要重新评估时可 PREFILTER=true 开启。
    """
    return os.getenv("PREFILTER", "false").strip().lower() in ("true", "1", "yes")


def _load_cache() -> dict[str, dict]:
    try:
        with open(_CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict[str, dict]) -> None:
    try:
        os.makedirs(os.path.dirname(_CACHE_PATH) or ".", exist_ok=True)
        # 只留最近 4000 条，防止无限增长
        if len(cache) > 4000:
            cache = dict(list(cache.items())[-4000:])
        with open(_CACHE_PATH, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)
    except OSError:
        pass


def _line(i: int, p: PostWithContext) -> str:
    text = re.sub(r"\s+", " ", (p.post.text or ""))[:260]
    media = 1 if getattr(p.post, "media", None) else 0
    eng = getattr(p.post, "engagement", None) or {}
    imp = eng.get("impression_count") if isinstance(eng, dict) else 0
    nsugg = len(p.note_request_suggestions or [])
    return f"[{i}] media={media} imp={imp or 0} nsugg={nsugg} | {text}"


def _call_llm(prompt: str) -> str:
    """复用 openweight 端点（申报模型），保持 provider 一致。"""
    import requests

    url = os.getenv(
        "OPENWEIGHT_BASE_URL",
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
    )
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {os.getenv('OPENWEIGHT_API_KEY', '')}",
            "Content-Type": "application/json",
        },
        json={
            "model": os.getenv("OPENWEIGHT_MODEL", "qwen3.8-27b"),
            "temperature": 0.1,
            "max_tokens": int(os.getenv("PREFILTER_MAX_TOKENS", "700") or 700),
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=float(os.getenv("PREFILTER_TIMEOUT", "90") or 90),
    )
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def _parse_array(text: str) -> list[dict[str, Any]]:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        arr = json.loads(text[start : end + 1])
    except ValueError:
        return []
    return [a for a in arr if isinstance(a, dict) and isinstance(a.get("i"), int)]


def judge(posts: list[PostWithContext]) -> dict[str, dict]:
    """返回 {post_id: {"warrant":bool,"type":str,"why":str}}；失败条目缺席即视为未知。"""
    cache = _load_cache()
    todo = [p for p in posts if p.post.post_id not in cache]
    verdicts: dict[str, dict] = {}
    for p in posts:
        if p.post.post_id in cache:
            verdicts[p.post.post_id] = cache[p.post.post_id]
    chunks = [todo[lo : lo + _BATCH] for lo in range(0, len(todo), _BATCH)]
    if not chunks:
        return verdicts

    def _one(chunk: list[PostWithContext]) -> list[dict[str, Any]]:
        prompt = _PROMPT_HEAD + "\n".join(_line(i, p) for i, p in enumerate(chunk))
        # 一次重试：dashscope 在连续请求下会 429，静默跳过会让整批帖变成"未判定"，
        # 而"未判定"会把垃圾帖放回候选里，等于白改。
        for attempt in (1, 2):
            try:
                arr = _parse_array(_call_llm(prompt))
                if arr:
                    return arr
            except Exception as exc:  # noqa: BLE001 - 预筛是增强项
                if os.getenv("PREFILTER_DEBUG"):
                    print(f"  [prefilter] batch failed ({type(exc).__name__}: {exc})")
                if attempt == 2:
                    return []
        return []

    # 并发实测：dashscope 对该模型的并发极不友好，并发 3 时多数批次 ReadTimeout；
    # 串行（默认 1）反而稳定。再叠加总时间预算，超时即把余下帖当"未判定"放回候选尾部。
    workers = max(1, int(os.getenv("PREFILTER_CONCURRENCY", "1") or 1))
    budget = float(os.getenv("PREFILTER_BUDGET_SEC", "600") or 600)
    started = time.monotonic()
    from concurrent.futures import ThreadPoolExecutor

    results: list[list[dict[str, Any]]] = []
    for chunk in chunks:
        if time.monotonic() - started > budget:
            if os.getenv("PREFILTER_DEBUG"):
                print("  [prefilter] budget exhausted, stop judging")
            break
        if workers == 1:
            results.append(_one(chunk))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results.append(pool.submit(_one, chunk).result())
    for chunk, arr in zip(chunks, results):
        for a in arr:
            idx = a["i"]
            if not (0 <= idx < len(chunk)):
                continue
            p = chunk[idx]
            rec = {
                "warrant": bool(a.get("w", a.get("warrant"))),
                "type": str(a.get("t") or a.get("type") or "none"),
                "why": str(a.get("why") or "")[:80],
            }
            cache[p.post.post_id] = rec
            verdicts[p.post.post_id] = rec
    _save_cache(cache)
    return verdicts


def apply(
    posts: list[PostWithContext],
    rank_key=None,
    log=None,
) -> list[PostWithContext]:
    """预筛 + 重排。fail-open：异常或可写率离谱低时原序返回。

    rank_key(p, rec) -> tuple，用于在通过的帖之间排序；None 时用内置顺序。
    """
    if not posts:
        return posts
    head = posts[:_MAX_POSTS]
    tail = posts[_MAX_POSTS:]
    try:
        verdicts = judge(head)
    except Exception:  # noqa: BLE001
        return posts
    if not verdicts:
        return posts
    judged = [p for p in head if p.post.post_id in verdicts]
    if not judged:
        return posts
    passed = [p for p in judged if verdicts[p.post.post_id]["warrant"]]
    if len(passed) / len(judged) < 0.05:
        # 模型几乎全判不可写：更可能是判据抽风而不是 feed 真没有可写帖。
        if log:
            log("prefilter_suspicious",
                passed=len(passed), judged=len(judged))
        return posts
    unjudged = [p for p in head if p.post.post_id not in verdicts] + tail

    def _key(p: PostWithContext):
        rec = verdicts.get(p.post.post_id)
        if rec is None:
            return (-1, 0, 0.0, 0.0)  # 未判定者排在已判定可写之后、已判定不可写之前
        return (
            _TYPE_PRIORITY.get(rec["type"], 1),
            1 if getattr(p.post, "media", None) else 0,
            float(len(p.note_request_suggestions or [])),
            0.0,
        )

    ordered = sorted(passed, key=_key, reverse=True)
    if log:
        log("prefilter", passed=len(passed), judged=len(judged),
            unjudged=len(unjudged))
    return ordered + unjudged
