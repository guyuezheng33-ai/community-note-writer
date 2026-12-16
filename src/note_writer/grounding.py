"""L4.5 事实接地检查（数字层）：阻止幻觉数字进入 note。

为什么必须有一道：现有闸门只验证 URL 是否 HTTP 200，不验证 note 中的
数字/量级是否来自可核材料。模型完全可以写出「上升 37%」配上一个能打开
的链接，而 37% 是编的 —— 这类 note 一旦提交，伤的是产品信誉而不是分数。

判据（只用选贴/写注时已可得的信息，不抓网页、不额外调用模型）：
  1. note 中的每个数字，必须在原帖、引用帖、被回复帖、note request 建议
     文本或来源链接字符串里能找到（同数值 + 同量级单位）；
  2. 找不到时，若 note 明确归因给外部主体（according to X / data from ...），
     放行 —— 这类数字可能来自模型实际打开的源正文，闸门无法核；
  3. 既无本地依据、又无归因 => 按「硬度」分级：
     - 硬数字（百分比 / 量级单位 / 小数 / >=1000 的整数）：**阻断**
     - 软数字（年份 1900-2100、<1000 的纯整数）：只记 warning，**不阻断**

为什么分级：首版把年份与小整数也当硬数字，在真实 dry-run 上误杀了一条
合格 note（`unsupported ['25','2026']`）。年份是时间背景、小整数多是序号
或小额，误杀浪费提交机会；而百分比/大额/小数才是编造事实的典型形态。

已知限制（如实登记）：文字数字（one in five）、中文数字量词不在本层覆盖范围；
量级单位（k/thousand/million/billion）按 10^3/10^6/10^9 归一到同一数值比较。
无上下文（context_text=None/空）时 fail-closed 拒绝，不再向后兼容放行。
"""
import re
from dataclasses import dataclass, field

_URL_RE = re.compile(
    r"https?://(?:[^\s\]\)>\"'()]|\([^\s\]\)>\"'()]*\))+", re.IGNORECASE
)

_NUM_TOKEN = re.compile(
    r"(?<![\w.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(%|percent|million|billion|thousand|k|bn|m))?",
    re.IGNORECASE,
)

_ATTRIB = re.compile(
    r"(?i)\b(?:"
    r"according to|"
    r"per (?:the |a |an )?[A-Z][\w.-]*|"
    r"data (?:from|by|showing)|"
    r"analysis (?:by|from)|"
    r"reported(?:ly)? (?:by|that)|"
    r"reports? (?:by|from|that)|"
    r"study (?:by|from|published)|"
    r"survey (?:by|from)|"
    r"confirmed by|announced by|published by|"
    r"official(?:s)? (?:said|data|figures)"
    r")\b"
)

_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6,
         "bn": 1e9, "billion": 1e9}


@dataclass
class GroundingResult:
    ok: bool
    reason: str = ""
    checked: int = 0
    unsupported: list[str] = field(default_factory=list)
    unit_mismatch: list[str] = field(default_factory=list)
    soft_unsupported: list[str] = field(default_factory=list)
    attributed: bool = False


def _norm_num(raw: str) -> str:
    s = raw.replace(",", "")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _norm_unit(unit: str | None) -> str:
    return (unit or "").strip().lower()


def _key(num: str, unit: str | None) -> tuple:
    """(规范数值串, 是否百分比)。k/thousand/million/billion 归一到同一数值。"""
    u = _norm_unit(unit)
    if u in ("%", "percent"):
        try:
            return (f"{float(num):.10g}", "%")
        except ValueError:
            return (num, "%")
    mult = _MULT.get(u, 1.0)
    try:
        v = float(num) * mult
    except ValueError:
        return (num, "")
    if abs(v - round(v)) < 1e-9:
        return (str(round(v)), "")
    return (f"{v:.10g}", "")


def _tokens(text: str) -> set:
    return {_key(_norm_num(m.group(1)), m.group(2)) for m in _NUM_TOKEN.finditer(text or "")}


def _is_hard(raw_num: str, unit: str | None, is_pct: bool) -> bool:
    """是否属于必须接地的「硬数字」。"""
    u = _norm_unit(unit)
    if is_pct or u in _MULT:
        return True
    if "." in raw_num:
        return True
    try:
        v = float(raw_num)
    except ValueError:
        return True
    if 1900 <= v <= 2100:          # 年份：时间背景，不是量化主张
        return False
    return v >= 1000               # 大额计数：编造成本最高


_DOUBT_RE = re.compile(
    r"(?i)\b(?:"
    r"remain(?:s|ed)?\s+(?:unverified|unconfirmed|unclear|unproven|disputed)|"
    r"cannot\s+be\s+(?:verified|confirmed|established|substantiated)|"
    r"could\s+not\s+be\s+(?:verified|confirmed|established|substantiated)|"
    r"no\s+evidence|no\s+proof|"
    r"not\s+(?:been\s+)?(?:established|verified|confirmed|substantiated)|"
    r"unsubstantiated|unconfirmed|"
    r"unclear\s+whether|"
    r"it\s+is\s+not\s+clear"
    r")\b"
)

# 事实锚点：具体年份、可核数字、引号内的原文。doubt-only 判定只在这三者
# 都不存在时才成立——这样「已证伪 + 给出实际事实」的 note 不会被误杀。
_FACT_ANCHOR_RE = re.compile(
    r"\b(?:19|20)\d{2}\b"          # 年份
    r"|\b\d+(?:[.,]\d+)?\s*(?:%|percent|million|billion|thousand|hours?|days?)\b"
    r"|\b\d{2,}\b"                  # ≥两位的计数
    r"|\"[^\"]{4,}\""               # 引号内原文
    r"|“[^”]{4,}”"
)


def check_doubt_only(note_text: str) -> tuple[bool, str]:
    """拒绝「只到未证实」型 note：全篇只说对方未证实，却不给实际事实。

    2026-12-17 实测（8 条 pending note 逐条打开来源核对）：只写
    「remain unverified / cannot be confirmed / no evidence」的 note 与
    「实际情况是 X」的 note 相比，前者没有任何可判 helpful 的内容——评分者
    要的是纠正，不是存疑。判据刻意保守：命中疑词**且**全篇无任何事实锚点
    （年份 / 数字 / 引号原文）才拦，避免误杀「已证伪并给出实际事实」的 note。
    """
    text = _URL_RE.sub(" ", note_text or "")
    if not _DOUBT_RE.search(text):
        return True, "ok"
    if _FACT_ANCHOR_RE.search(text):
        return True, "ok (doubt with fact anchor)"
    return False, "doubt-only note: states the claim is unverified without saying what is true"


def check_note_grounding(note_text: str, context_text: str | None) -> GroundingResult:
    """返回 note 数字是否可接地。

    2026-11-28 起 fail-closed：context_text 为 None/空时**拒绝**（旧行为是
    跳过检查直接放行，等于给幻觉数字留了后门）。生产路径 write_note 对
    note/refusal/error 都会填 context_description，正常提交流不受影响。
    """
    if not context_text:
        return GroundingResult(ok=False, reason="no context provided (fail-closed)")

    # note 自身的 URL 也算上下文：链接 slug 里常带日期/编号。
    ctx_text = context_text + "\n" + " ".join(_URL_RE.findall(note_text or ""))
    ctx = _tokens(ctx_text)
    attributed = bool(_ATTRIB.search(_URL_RE.sub("", note_text or "")))

    checked, unsupported, unit_mismatch, soft = 0, [], [], []
    body = _URL_RE.sub(" ", note_text or "")
    for m in _NUM_TOKEN.finditer(body):
        raw = m.group(0).strip()
        num_s = _norm_num(m.group(1))
        k = _key(num_s, m.group(2))
        checked += 1
        if k in ctx:
            continue
        if k[1] == "%" and (k[0], "") in ctx:
            unit_mismatch.append(raw)
            continue
        if _is_hard(num_s, m.group(2), k[1] == "%"):
            unsupported.append(raw)
        else:
            soft.append(raw)

    if not unsupported:
        reason = "ok"
        if soft or unit_mismatch:
            reason = f"soft/mismatch tolerated: {soft + unit_mismatch}"
        return GroundingResult(True, reason, checked, [], unit_mismatch, soft, attributed)

    if attributed:
        return GroundingResult(
            True,
            f"unsupported numbers allowed under attribution: {unsupported}",
            checked, unsupported, unit_mismatch, soft, attributed,
        )
    return GroundingResult(
        False,
        f"unsupported hard numbers with no attribution: {unsupported}",
        checked, unsupported, unit_mismatch, soft, attributed,
    )
