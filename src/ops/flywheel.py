"""Admission 小流量 quota 飞轮：用真实 evaluator 回执给 DAILY_NOTE_CAP 建议。

官方原文（wsdmcup2027.github.io，2026-11-28 核）：
  * 新写作者 10/day 起步，随 CRH rate 涨，被评 Not Helpful 会掉到 5 或 2。
  * 领奖资格：8 计分期里 >=6 周、每周 >=35 note（2026-12-11 官方下调，原 100）-> 需要 >=5/day。
  * 竞赛硬上限 65/day，始终不可突破。

为什么用 evaluator 分桶而不是 CRH：计分期（12-12 起）前没有 CRH 回执，
admission 期唯一真实反馈是 check_scores.py 的 test_result.evaluation_outcome
（evaluator_score_bucket: HIGH/MEDIUM/LOW）。这里把它作为**代理质量信号**，
明确标注 PROXY —— 不是官方 CRH rate，不写进任何"实测 CRH"结论。

飞轮规则（可程序拒绝的反例）：
  * quality_rate = HIGH 占比（SOMEWHAT/MEDIUM 半权），来自真实 evaluator 回执；
  * 无真实回执（n=0）-> 返回 HOLD，cap 建议 None，绝不凭空上调；
  * quality_rate 低于保持线 -> 建议下调或保持，绝不上调（防 Not Helpful 掉配额）；
  * quality_rate 达到上调线且样本量足够 -> 建议 >=5/day（周线所需），
    但封顶 65/day，且永远是"建议"，实际改 .env 需人工在 admission 期确认。
"""
from dataclasses import dataclass
from typing import Any

WEEK_TARGET = 35  # 2026-12-11 官方周线 100 -> 35
DAYS_PER_WEEK = 7
MIN_CAP_FOR_WEEK = -(-WEEK_TARGET // DAYS_PER_WEEK)  # ceil(35/7)=5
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
    action: str  # HOLD / RAISE / LOWER / KEEP / BLOCKED_BY_SERVER
    suggested_cap: int | None
    basis: str
    proxy: bool = True
    # 最近一次被 X 服务端 403 收紧到的日上限（若有）；服务端才是硬约束。
    server_cap: int | None = None
    server_cap_day: str | None = None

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
            "server_cap": self.server_cap,
            "server_cap_day": self.server_cap_day,
            "current_cap": None,
            "requires_human_confirmation": True,
        }


def latest_server_cap(state: Any) -> tuple[int | None, str | None]:
    """最近一个 UTC 日被服务端 403 收紧到的日上限（跨日保守提示）。

    ``day_caps`` 只在被拒后写入、只收紧不放大；新 UTC 日当天还没有记录时，
    用最近一次观测值提示"服务端可能仍受限"，避免飞轮在服务端硬顶之下还建议
    上调。返回 ``(cap, day)``；无记录返回 ``(None, None)``。不依赖 quota 模块，
    直接读鸭子类型的 ``state.day_caps``，便于离线测试构造。
    """
    day_caps = getattr(state, "day_caps", None)
    if not day_caps:
        return None, None
    day = max(day_caps.keys())
    try:
        return int(day_caps[day]), day
    except (TypeError, ValueError):
        return None, None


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
    server_cap: int | None = None,
    server_cap_day: str | None = None,
) -> FlywheelAdvice:
    """核心飞轮判据：低质量绝不上调；无数据 HOLD；高质量才建议上调到周线。

    ``server_cap`` 是最近一次 X 服务端 403 收紧到的日上限（见
    :func:`latest_server_cap`）。它是比本地配置更硬的约束：当质量建议想超过
    服务端上限时，一律收敛为 ``BLOCKED_BY_SERVER``，绝不输出一个会被 403 的
    上调建议。runner 仍用配置 cap 探测、被拒后自行收紧，因此这里只是"别在
    服务端硬顶下喊升配额"，不会把本地 cap 永久锁死。
    """
    current_cap = max(0, min(current_cap, hard_cap))
    base = _advise_quality(quality_rate, n, current_cap, hard_cap)
    if server_cap is None:
        return base
    server_cap = max(0, min(int(server_cap), hard_cap))
    wanted = base.suggested_cap if base.suggested_cap is not None else current_cap
    if wanted <= server_cap:
        # 质量建议本身不超过服务端上限：保留原动作，仅把服务端上限透传出去。
        return FlywheelAdvice(base.quality_rate, base.n_evaluations, base.action,
                              base.suggested_cap, base.basis, base.proxy,
                              server_cap, server_cap_day)
    day_txt = server_cap_day or "a recent UTC day"
    reason = (
        f"server enforced {server_cap}/day on {day_txt} (X API 403 daily limit); "
        f"quality advice wanted {wanted}, but the binding server ceiling is "
        f"{server_cap}. Do not raise DAILY_NOTE_CAP above it; the runner probes the "
        f"configured cap and self-tightens on 403. Ask organizer/X about the "
        f"scoring-round write quota."
    )
    return FlywheelAdvice(base.quality_rate, base.n_evaluations,
                          "BLOCKED_BY_SERVER", server_cap, reason, base.proxy,
                          server_cap, server_cap_day)


def _advise_quality(
    quality_rate: float | None,
    n: int,
    current_cap: int,
    hard_cap: int,
) -> FlywheelAdvice:
    """纯质量飞轮判据（不含服务端硬顶）。"""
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
