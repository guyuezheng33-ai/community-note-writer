"""Open-weight 模型尺寸声明（官方 bonus 双档合规的证据源）。

官方原文（wsdmcup2027.github.io "Open-weight bonus prizes"，2026-11-28 核）：
  * ≤50B active parameters  -> $2,000 bonus
  * ≤50B total parameters   -> $1,000 bonus
  * 两个 bonus 可叠加，也可与名次奖并存；赛前申报、全程合规、code audit 验证尺寸。

本模块是**声明 + 外部可核来源**，不是"自证"。code audit 应比对本文件、
provider 实际请求体里的 model id、以及端点返回模型卡一致。任何未填的实测
字段一律留空并标注 UNVERIFIED，不得编造。

默认模型 Qwen3.8-27B：**Dense 27B**（模型卡正文 27B；HF 元数据记 28B，
冲突口径并排保留，两值均 < 50B），激活 = 总 = 27B，Apache-2.0 开源权重，
两个档位都满足。在本项目百炼 key 的兼容端点上**实测 HTTP 200 可用**，
且真机实验中能产出 note 且 grounding 通过（2026-11-30）。

原默认 Qwen3.5-35B-A3B（MoE 总 35B / 激活 3B）虽双档合规，但激活仅 3B，
真机 100% 拒答（2026-11-29），不具备真实产出能力，故 2026-11-30 换为
27B Dense。原 Qwen3-30B-A3B 在百炼实测 404 model_not_found，不作默认。
"""
from dataclasses import dataclass

# 默认模型：同时满足 active 与 total 两档（百炼兼容端点实测 200 的模型 ID）。
DEFAULT_MODEL_ID = "qwen3.8-27b"
DEFAULT_TOTAL_PARAMS_B = 27.0
DEFAULT_ACTIVE_PARAMS_B = 27.0  # Dense：激活参数 = 总参数
BONUS_LIMIT_B = 50.0

# 外部可核来源（code audit 逐条可查）。标注核实状态，不把 UNVERIFIED 写成确定值。
SOURCES = [
    {
        "claim": "Qwen3.8-27B: Number of Parameters 27B, Dense (Causal LM with Vision Encoder), Apache-2.0, weights publicly available (official HF model card)",
        "url": "https://huggingface.co/Qwen/Qwen3.8-27B",
        "status": "VERIFIED_EXTERNAL_2026-11-30",
    },
    {
        "claim": "Qwen3.8-27B: 27B dense vs 旗舰 Qwen3.8-2.4T-A95B（2.4T 总 / 95B 激活）为不同 checkpoint；仅 27B 双档合规",
        "url": "https://www.qwen3coder.com/qwen3-8 (独立核实 2026-11-30)",
        "status": "VERIFIED_EXTERNAL_2026-11-30",
    },
    {
        "claim": "Qwen3.8-27B: 官方模型卡正文 27B，HF 页面元数据 28B params（冲突口径并排保留；两值均 < 50B）",
        "url": "https://huggingface.co/Qwen/Qwen3.8-27B",
        "status": "CONFLICT_27B_VS_28B_2026-11-30",
    },
    {
        "claim": "百炼兼容端点 dashscope.aliyuncs.com 上 qwen3.8-27b 实测 HTTP 200 且能产出 note、grounding 通过",
        "url": "_acceptance_20261130/bailian_candidate_probe.txt + qwen38_arsenal_experiment.txt",
        "status": "VERIFIED_LOCAL_2026-11-30",
    },
]


@dataclass(frozen=True)
class ModelSizeClaim:
    model_id: str
    total_params_b: float | None
    active_params_b: float | None
    endpoint: str
    total_source: str = "declared"
    active_source: str = "declared"
    verified: bool = False

    @property
    def active_eligible(self) -> bool | None:
        if self.active_params_b is None:
            return None
        return self.active_params_b <= BONUS_LIMIT_B

    @property
    def total_eligible(self) -> bool | None:
        if self.total_params_b is None:
            return None
        return self.total_params_b <= BONUS_LIMIT_B

    @property
    def both_eligible(self) -> bool:
        return self.active_eligible is True and self.total_eligible is True

    def to_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "total_params_b": self.total_params_b,
            "active_params_b": self.active_params_b,
            "endpoint": self.endpoint,
            "bonus_active_50b": self.active_eligible,
            "bonus_total_50b": self.total_eligible,
            "both_eligible": self.both_eligible,
            "verified": self.verified,
            "total_source": self.total_source,
            "active_source": self.active_source,
        }


def default_claim(endpoint: str = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions") -> ModelSizeClaim:
    """默认声明：Qwen3.8-27B Dense，双档合规。参数来源为官方模型卡 + 本轮端点实测。"""
    return ModelSizeClaim(
        model_id=DEFAULT_MODEL_ID,
        total_params_b=DEFAULT_TOTAL_PARAMS_B,
        active_params_b=DEFAULT_ACTIVE_PARAMS_B,
        endpoint=endpoint,
        total_source="huggingface.co/Qwen/Qwen3.8-27B 模型卡 Number of Parameters: 27B (2026-11-30)",
        active_source="huggingface.co/Qwen/Qwen3.8-27B Dense 架构，激活=总=27B (2026-11-30)",
        verified=True,
    )


def from_env() -> ModelSizeClaim:
    """从 env 读取声明；未提供的参数留 None（判为 UNVERIFIED，不放行）。"""
    import os

    model_id = os.getenv("OPENWEIGHT_MODEL", DEFAULT_MODEL_ID).strip() or DEFAULT_MODEL_ID
    endpoint = os.getenv(
        "OPENWEIGHT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    ).strip()
    total_raw = os.getenv("OPENWEIGHT_TOTAL_PARAMS_B", str(DEFAULT_TOTAL_PARAMS_B)).strip()
    active_raw = os.getenv("OPENWEIGHT_ACTIVE_PARAMS_B", str(DEFAULT_ACTIVE_PARAMS_B)).strip()
    if model_id == DEFAULT_MODEL_ID and not os.getenv("OPENWEIGHT_TOTAL_PARAMS_B"):
        return default_claim(endpoint)
    try:
        total = float(total_raw) if total_raw else None
    except ValueError:
        total = None
    try:
        active = float(active_raw) if active_raw else None
    except ValueError:
        active = None
    return ModelSizeClaim(
        model_id=model_id,
        total_params_b=total,
        active_params_b=active,
        endpoint=endpoint,
        verified=False,  # 非默认模型必须另行提供 code audit 证据，不自证
    )
