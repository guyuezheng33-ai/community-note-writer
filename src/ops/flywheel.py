"""Admission 小流量 quota 飞轮：用真实 evaluator 回执给 DAILY_NOTE_CAP 建议。

官方原文（wsdmcup2027.github.io，2026-11-28 核）：
  * 新写作者 10/day 起步，随 CRH rate 涨，被评 Not Helpful 会掉到 5 或 2。
  * 领奖资格：8 计分期里 >=6 周、每周 >=100 note -> 需要 >=15/day。
  * 竞赛硬上限 65/day，始终不可突破。

为什么用 evaluator 分桶而不是 CRH：计分期（12-12 起）前没有 CRH 回执，
admission 期唯一真实反馈是 check_scores.py 的 test_result.evaluation_outcome
（evaluator_score_bucket: HIGH/MEDIUM/LOW）。这里把它作为**代理质量信号**，
明确标注 PROXY —— 不是官方 CRH rate，不写进任何"实测 CRH"结论。

飞轮规则（可程序拒绝的反例）：
  * quality_rate = HIGH 占比（SOMEWHAT/MEDIUM 半权），来自真实 evaluator 回执；
  * 无真实回执（n=0）-> 返回 HOLD，cap 建议 None，绝不凭空上调；
  * quality_rate 低于保持线 -> 建议下调或保持，绝不上调（防 Not Helpful 掉配额）；
  * quality_rate 达到上调线且样本量足够 -> 建议 >=15/day（周线所需），
    但封顶 65/day，且永远是"建议"，实际改 .env 需人工在 admission 期确认。
"""
from dataclasses import dataclass
from typing import Any

WEEK_TARGET = 100
DAYS_PER_WEEK = 7
MIN_CAP_FOR_WEEK = -(-WEEK_TARGET // DAYS_PER_WEEK)  # ceil(100/7)=15
HARD_CAP = 65
ADMISSION_CAP = 10

# 代理阈值（声明：产品规则，非官方公开数值，来自实测口径的保守估计）。
# HIGH>=0.5 才有上调意义；>=0.6 且 n>=30 才建议上调到周线所需 cap。
HIGH_KEEP = 0.5
HIGH_RAISE = 0.6
MIN_SAMPLES = 30
MEDIUM_WEIGHT = 0.5


@dataclass(frozen=True)
class FlywheelAdvice:
    quality_rate: float | None
    n_evaluations: int
    action: str  # HOLD / RAISE / LOWER / KEEP
    suggested_cap: int | None
    basis: str
    proxy: bool = True

    @property
    def can_apply_automatically(self) -> bool:
        """永不自动改 cap：飞轮只给建议，人工确认后才落 .env。"""
        return False

    def to_dict(self) -> dict:
        return {
            "quality_rate": self.quality_rate,
            "n_evaluations": self.n_evaluations,
            "action": self.action,
            "suggested_cap": self.suggested_cap,
            "basis": self.basis,
            "proxy": self.proxy,
            "current_cap": None,
            "requires_human_confirmation": True,
        }


def _bucket_value(bucket: str | None) -> float | None:
    """HIGH=1 / MEDIUM|SOMEWHAT=0.5 / LOW=0；未知桶返回 None（不计入）。"""
    b = (bucket or "").strip().upper()
    if b in ("HIGH", "HELPFUL"):
        return 1.0
    if b in ("MEDIUM", "SOMEWHAT", "SOMEWHAT_HELPFUL"):
        return MEDIUM_WEIGHT
    if b in ("LOW", "NOT_HELPFUL"):
        return 0.0
    return None


def quality_from_outcomes(outcomes: list[dict[str, Any]]) -> tuple[float | None, int]:
    """从 check_scores 的 evaluation_outcome 列表算代理质量率与有效样本数。"""
    vals = []
    for o in outcomes or []:
        v = _bucket_value(o.get("evaluator_score_bucket"))
        if v is not None:
            vals.append(v)
    if not vals:
        return None, 0
    return sum(vals) / len(vals), len(vals)


def quality_from_notes(notes: list[dict[str, Any]]) -> tuple[float | None, int]:
    """混合口径：所有 evaluator 桶一起算。仅作对照，**不作 cap 决策依据**。

    2026-11-30 真实口径缺陷：HarassmentAbuse / UrlValidity 在 gate 后几乎恒 HIGH，
    把它们混进质量率会把 ClaimOpinion 0.6765 抬到 0.8922（+0.2157），
    使 cap 决策看似达标。决策必须用 quality_note_only()。
    """
    outcomes: list[dict[str, Any]] = []
    for note in notes or []:
        outcomes.extend((note.get("test_result") or {}).get("evaluation_outcome") or [])
    return quality_from_outcomes(outcomes)


def quality_note_only(notes: list[dict[str, Any]]) -> tuple[float | None, int]:
    """决策口径：只看 ClaimOpinion（note 是否有帮助）这一真实质量信号。

    - 缺 evaluator_type 的旧回执条目视为 ClaimOpinion（向后兼容，不放宽判据）；
    - HarassmentAbuse / UrlValidity 是 gate 后结构性恒 HIGH 的合规维度，
      不具区分力，明确排除；
    - 样本不足时由 advise() 的 MIN_SAMPLES 挡住，不在本函数放宽。
    """
    outcomes: list[dict[str, Any]] = []
    for note in notes or []:
        for o in (note.get("test_result") or {}).get("evaluation_outcome") or []:
            ev = (o.get("evaluator_type") or "ClaimOpinion").strip()
            if ev.lower() == "claimopinion":
                outcomes.append(o)
    return quality_from_outcomes(outcomes)


def advise(
    quality_rate: float | None,
    n: int,
    current_cap: int = ADMISSION_CAP,
    hard_cap: int = HARD_CAP,
) -> FlywheelAdvice:
    """核心飞轮判据：低质量绝不上调；无数据 HOLD；高质量才建议上调到周线。"""
    current_cap = max(0, min(current_cap, hard_cap))
    if quality_rate is None or n == 0:
        return FlywheelAdvice(None, n, "HOLD", None,
                              "no real evaluator receipt (n=0); never raise on absence of data")
    if quality_rate < HIGH_KEEP:
        return FlywheelAdvice(quality_rate, n, "LOWER", max(ADMISSION_CAP // 2, 2),
                              f"quality {quality_rate:.3f} < keep {HIGH_KEEP}; Not Helpful risk")
    if quality_rate < HIGH_RAISE or n < MIN_SAMPLES:
        reasons = []
        if quality_rate < HIGH_RAISE:
            reasons.append(f"quality {quality_rate:.3f} < raise {HIGH_RAISE}")
        if n < MIN_SAMPLES:
            reasons.append(f"n={n} < {MIN_SAMPLES}")
        return FlywheelAdvice(quality_rate, n, "KEEP", current_cap,
                              "; ".join(reasons))
    target = min(max(current_cap, MIN_CAP_FOR_WEEK), hard_cap)
    reason = (f"quality {quality_rate:.3f} >= raise {HIGH_RAISE} "
              f"and n={n} >= {MIN_SAMPLES}; needs >={MIN_CAP_FOR_WEEK}/day for "
              f"{WEEK_TARGET}/week")
    # 2026-11-30 真实口径 bug：current_cap 已达标（如 15）时旧代码仍输出
    # RAISE + suggested_cap=15，被读成"还在升配额"。target 不超过当前 cap
    # 时收敛为 KEEP，并保留当前 cap（绝不下调回周线，也不伪造上调）。
    if target <= current_cap:
        return FlywheelAdvice(quality_rate, n, "KEEP", current_cap,
                              reason + f"; cap {current_cap} already meets weekly target")
    return FlywheelAdvice(quality_rate, n, "RAISE", target, reason)
