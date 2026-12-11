"""模型 provider 单点开关（2026-12-05）。

切换路线只改一个环境变量：LLM_PROVIDER。
  * 路线 A（全开源权重，保 bonus）：LLM_PROVIDER=openweight
  * 路线 B（闭源 API，弃 bonus）：  LLM_PROVIDER=xai
  * qwen / deepseek：开发与离线 dry-run 用，不是计分路线（见 MODEL-ROUTE.md）。

业务代码（main.py / write_note.py / llm_util.py）只通过本模块读取 provider 的能力，
不再各自写 `os.getenv("LLM_PROVIDER") == "openweight"`。新增一条路线 = 在 PROVIDERS
里加一行 + 在 llm_util 里加一个调用函数，业务代码不动。

open_weights 字段是"该 provider 默认模型是否开放权重"的**声明**，依据见
note_writer/model_size.py 与 AI_DISCLOSURE.md；它只用于打印与审计，不参与任何判据。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    key_env: str            # 启动时必须存在的密钥变量名（只校验存在，不打印值）
    model_env: str          # 模型名变量
    default_model: str
    open_weights: bool      # 默认模型是否开放权重（bonus 组要求全程开放权重）
    external_research: bool  # 是否需要外接检索层注入来源（模型本身不联网）
    self_check_rewrites: bool  # 是否启用空泛否定 / 编造 URL 的定向重写
    route: str              # "A" / "B" / "dev"
    note: str


PROVIDERS: dict[str, ProviderSpec] = {
    "openweight": ProviderSpec(
        "openweight", "OPENWEIGHT_API_KEY", "OPENWEIGHT_MODEL", "qwen3.8-27b",
        open_weights=True, external_research=True, self_check_rewrites=True, route="A",
        note="Qwen3.8-27B dense via OpenAI-compatible endpoint; sources injected by research.py",
    ),
    "xai": ProviderSpec(
        "xai", "XAI_API_KEY", "XAI_MODEL", "grok-4.3",
        open_weights=False, external_research=False, self_check_rewrites=False, route="B",
        note="Grok with built-in web_search/x_search; closed model, not bonus-eligible",
    ),
    "qwen": ProviderSpec(
        "qwen", "QWEN_API_KEY", "QWEN_MODEL", "qwen-plus",
        open_weights=False, external_research=False, self_check_rewrites=False, route="dev",
        note="qwen-plus (closed) with enable_search; transition/dev only",
    ),
    "deepseek": ProviderSpec(
        "deepseek", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "deepseek-flash",
        open_weights=False, external_research=False, self_check_rewrites=False, route="dev",
        note="offline dry-run only; no web tools, refuses by design",
    ),
}

# 默认路线 = A（openweight, Qwen3.8-27B）。计分与 bonus 申报都以此为准；
# 未设置 LLM_PROVIDER 时不允许静默回落到闭源 grok（那会直接失去 bonus 资格）。
DEFAULT_PROVIDER = "openweight"


def name() -> str:
    return os.getenv("LLM_PROVIDER", DEFAULT_PROVIDER).strip().lower() or DEFAULT_PROVIDER


def spec(provider: str | None = None) -> ProviderSpec:
    """未知 provider 沿用 xAI 的 key/model 记账（旧行为）；llm_util 仍会对未知值报错。"""
    return PROVIDERS.get((provider or name()).strip().lower(), PROVIDERS["xai"])


def current() -> ProviderSpec:
    return spec(name())


def model() -> str:
    s = current()
    return os.getenv(s.model_env, s.default_model)


def is_known(provider: str | None = None) -> bool:
    return (provider or name()) in PROVIDERS


def route_line() -> str:
    """每次 run 开头与 RUN SUMMARY 打印的一行，执行方据此确认路线未被误切。"""
    s = current()
    known = "" if is_known() else f" (UNKNOWN LLM_PROVIDER={name()!r})"
    bonus = "bonus-eligible(open weights)" if s.open_weights else "NOT bonus-eligible(closed/unverified)"
    return (f"route={s.route} provider={s.name} model={model()} · {bonus} · "
            f"external_research={s.external_research}{known}")
