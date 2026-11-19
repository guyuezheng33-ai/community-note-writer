"""L4 决策层：evaluate_note 闸门 + URL 预校验 + 字数硬校验。

这是 starter 完全没有的一层，也是防止 CRNH 吃掉配额的关键。
starter 是"写出即提交"，本模块在提交前做三道检查。
"""
import json
import os
import re
from dataclasses import dataclass
from typing import List, Optional

from cnapi.xurl_util import run_xurl

URL_RE = re.compile(r"https?://[^\s\]\)>\"']+", re.I)
# 官方 evaluator 的 URL 校验逻辑见 evaluator/url_evaluator.py：
# 每个 URL 都要 HTTP 200；没有 URL 直接不合格。


@dataclass
class GateResult:
    passed: bool
    reason: str
    claim_opinion_score: Optional[float] = None
    url_valid: Optional[bool] = None
    char_count: Optional[int] = None


def count_chars(text: str) -> int:
    """URL 不计入字符数（与 API 规则一致）。"""
    return len(URL_RE.sub("", text).strip())


def check_urls(text: str, timeout: int = 10) -> bool:
    """校验 note 里所有 URL 都返回 200。用 requests，跟随重定向。"""
    urls = URL_RE.findall(text)
    if not urls:
        return False
    try:
        import requests
    except ImportError:
        return True  # 无 requests 时跳过，交给 API 侧评估器
    for u in urls:
        for variant in (u, u.rstrip(".,;:!?)]}\"'")):
            try:
                r = requests.get(variant, timeout=timeout, allow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code == 200:
                    break
            except Exception:
                continue
        else:
            return False
    return True


def evaluate_claim_opinion(note_text: str, post_id: str) -> Optional[float]:
    """POST /2/evaluate_note，返回 claim_opinion_score。

    官方 API 文档明确：高分 note 的 CRH 概率高得多、CRNH 概率低得多。
    端点失败时返回 None（不阻断提交，但需要记录）。
    """
    payload = {"note_text": note_text, "post_id": post_id}
    try:
        resp = run_xurl([
            "xurl", "-X", "POST", "/2/evaluate_note", "-d", json.dumps(payload)
        ], verbose_if_failed=False)
        data = resp.get("data") or resp
        if isinstance(data, dict):
            score = data.get("claim_opinion_score")
            if score is not None:
                return float(score)
        return None
    except Exception:
        return None


def gate(note_text: str, post_id: str, min_claim_score: float = 0.5) -> GateResult:
    """三道闸门：字数 → URL → claim_opinion。

    min_claim_score 默认 0.5；调整为经验值前需用 evaluate_note 实测分布校准。
    """
    n = count_chars(note_text)
    if n < 1 or n > 280:
        return GateResult(False, f"char count {n} outside 1..280", char_count=n)
    if not check_urls(note_text):
        return GateResult(False, "URL check failed", char_count=n, url_valid=False)
    score = evaluate_claim_opinion(note_text, post_id)
    # score 为 None 时不因闸门失败而丢弃（避免 API 不可用时全线停摆），但记录
    if score is not None and score < min_claim_score:
        return GateResult(
            False, f"claim_opinion {score:.3f} < {min_claim_score}",
            claim_opinion_score=score, url_valid=True, char_count=n,
        )
    return GateResult(
        True, "passed", claim_opinion_score=score, url_valid=True, char_count=n
    )
