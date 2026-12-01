"""note 文本的可观测纠错特征（客观正则，不用主观判断）。

2026-12-01 新增。依据：24 条真实 evaluator 回执的差分统计
（diagnose_high_features.py）——
  * 明确纠错（not X; it is Y）：HIGH 5/6=83.3% vs 无 5/18=27.8%
  * 空泛否定（not supported/inaccurate）：HIGH 0/3=0% vs 无 10/21=47.6%

本模块只提供**排序信号与诊断特征**，不新增 gate 拦截、不放宽任何判据。
诊断脚本与 best-of-N 排序共用同一份定义，避免口径漂移。
"""
import re

EXPLICIT_RE = re.compile(
    r"\bnot\b.{0,80}\b(?:according to|but|it is|instead|rather|is a|shows?|faces?)\b",
    re.IGNORECASE,
)
VAGUE_RE = re.compile(
    r"not supported|no cause.{0,30}revealed|inaccurate|unsupported|misleading",
    re.IGNORECASE,
)


def correction_signal(text: str) -> int:
    """候选排序信号：明确纠错 > 中性 > 空泛否定。范围 {-1, 0, 1}。

    只用于在已过闸候选中做 tie-break，不决定某条 note 是否通过 gate。
    """
    if VAGUE_RE.search(text or ""):
        return -1
    if EXPLICIT_RE.search(text or ""):
        return 1
    return 0


def correction_features(text: str) -> dict:
    """诊断用：返回各布尔特征，与 correction_signal 同源。"""
    return {
        "explicit_correction": bool(EXPLICIT_RE.search(text or "")),
        "vague_negation": bool(VAGUE_RE.search(text or "")),
        "signal": correction_signal(text),
    }
