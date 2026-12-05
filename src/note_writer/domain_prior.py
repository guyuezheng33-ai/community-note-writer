"""来源域先验：候选 note 引用的域名在历史公开数据里的 CRH 率，进入 best-of-N 排序。

为什么重做（2026-12-05 审计，见根目录 AUDIT.md §2）：
  旧实现用 signals.S1_domain_whitelist —— 它只保留了**CRH 率最高的 200 个域**
  （最低 0.407，含 pastebin、support.coinex.com 这类一次性证据源）。12-04 提交的
  9 条 note 引用的 15 个 URL（gov.uk / cbsnews / trustamai / antigravityban /
  diplomacyandlaw …）**一个都不在表里**，domain_rate 全部返回 None → 先验恒为 -1，
  且它在排序键里排第 5 位。结果：域先验对选择的影响恰好为 0。

新口径：
  * 全量域表 data/tables/domain_prior_full.csv，由 src/offline/build_domain_prior.py
    从官方 notes + noteStatusHistory 全量聚合（只统计 M 类 note，n>=MIN_N），不截前 200。
  * 逐 URL 查表：精确域 → 逐级父域（edition.cnn.com → cnn.com）。
  * 未见于历史的域（如 trustamai.com）= UNKNOWN，按"低先验"处理。
    这是**产品规则**（历史上从未被 CN note 引用过 20 次以上的域，视同低分位），
    不是实测结论；阈值全部可通过环境变量覆盖。
  * 已收录域默认**不按 CRH 率判低**（DOMAIN_LOW_THRESHOLD 默认 0）：全量表显示
    pewresearch / pbs / un.org / state.gov 的历史 CRH 率（0.07~0.10）低于 gov.uk / apnews /
    bbc（0.125~0.140），且都低于全局 0.149 —— 域 CRH 率主要被话题混杂，不是来源质量。
    率只作为末级 tie-break（mean_prior）。证据见 domain_prior_full.meta.json:lowest_large_n。
  * 运行期倾斜：data/ops/domain_tilt.json（由 ops/crh_loop.py 根据 evaluator 回执
    自动生成）里列出的域，一律视为 LOW —— 这就是 CRH 反馈闭环落到排序上的那一步。

排序只降权、不拒绝：低先验候选在同一帖的 best-of-N 内被扣分，若它是该帖唯一通过闸门
的候选，仍然会被提交（避免误杀）。闸门判据一律不变。
"""
from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
DEFAULT_TABLE_PATH = os.path.normpath(os.path.join(_ROOT, "data", "tables", "domain_prior_full.csv"))
DEFAULT_META_PATH = os.path.normpath(os.path.join(_ROOT, "data", "tables", "domain_prior_full.meta.json"))
DEFAULT_TILT_PATH = os.path.normpath(os.path.join(_ROOT, "data", "ops", "domain_tilt.json"))

# 默认值（全部可用 env 覆盖，见 RUNBOOK.md §2）：
#   DOMAIN_LOW_THRESHOLD  未设置时取全量表 meta 里的 low_threshold（默认 0 = 已收录域不按率判低）；
#                         表也缺失时退回 0。
#   DOMAIN_UNKNOWN_PRIOR  未收录域的先验；未设置时取 meta 里的 p10（全量表 10 分位）。
#   DOMAIN_LOW_PENALTY    低先验 URL 占比 × 本值 = 从 claim_score 中扣掉的分数。默认 1.0。
#                         对照：12-04 通过闸门的 note claim 分布 -1.91 .. +1.57，好 note
#                         实测 -0.89 / +1.02，因此 1.0 ≈ "一个好 note 与另一个好 note 的差距"，
#                         足以在同帖候选间改变排序，但不会把好 note 压到硬地板 -2.5 以下
#                         （扣分只用于排序，不参与 gate）。
_FALLBACK_LOW_THRESHOLD = 0.0
_FALLBACK_UNKNOWN_PRIOR = 0.05
DEFAULT_LOW_PENALTY = 1.0


def normalize_domain(url_or_host: str) -> str | None:
    """'https://www.Reuters.com/x' -> 'reuters.com'；无法解析返回 None。"""
    raw = (url_or_host or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        host = urlparse(raw).netloc.lower()
    except ValueError:
        return None
    host = host.split("@")[-1].split(":")[0].strip().rstrip(".,;:!?")
    host = host.removeprefix("www.")
    return host or None


def _parents(host: str):
    """yield host 本身与逐级父域，至少保留两段（a.b.cnn.com -> b.cnn.com -> cnn.com）。"""
    parts = host.split(".")
    for i in range(len(parts) - 1):
        yield ".".join(parts[i:])


@lru_cache(maxsize=4)
def _load_table(path: str) -> dict[str, tuple[int, int, float]]:
    out: dict[str, tuple[int, int, float]] = {}
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                out[row["domain"]] = (int(row["n"]), int(row["crh"]), float(row["smoothed_rate"]))
            except (KeyError, ValueError):
                continue
    return out


@lru_cache(maxsize=4)
def _load_meta(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def table_path() -> str:
    return os.getenv("DOMAIN_PRIOR_TABLE", "").strip() or DEFAULT_TABLE_PATH


def tilt_path() -> str:
    return os.getenv("DOMAIN_TILT_PATH", "").strip() or DEFAULT_TILT_PATH


def _meta_path_for(table: str) -> str:
    if table == DEFAULT_TABLE_PATH:
        return DEFAULT_META_PATH
    base, _ = os.path.splitext(table)
    return base + ".meta.json"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


@dataclass(frozen=True)
class DomainConfig:
    low_threshold: float
    unknown_prior: float
    low_penalty: float
    table_loaded: bool


def config() -> DomainConfig:
    table = table_path()
    meta = _load_meta(_meta_path_for(table))
    loaded = bool(_load_table(table))
    low = _env_float("DOMAIN_LOW_THRESHOLD", float(meta.get("low_threshold", _FALLBACK_LOW_THRESHOLD)))
    unk = _env_float("DOMAIN_UNKNOWN_PRIOR", float(meta.get("p10", _FALLBACK_UNKNOWN_PRIOR)))
    pen = _env_float("DOMAIN_LOW_PENALTY", DEFAULT_LOW_PENALTY)
    return DomainConfig(low_threshold=low, unknown_prior=unk, low_penalty=max(0.0, pen),
                        table_loaded=loaded)


def load_tilted_domains(path: str | None = None) -> set[str]:
    """读取闭环生成的降权域列表；文件缺失/损坏一律返回空集（不影响主流程）。"""
    p = path or tilt_path()
    if not os.path.isfile(p):
        return set()
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return set()
    items = raw.get("downweighted", []) if isinstance(raw, dict) else []
    out = set()
    for it in items:
        d = it.get("domain") if isinstance(it, dict) else it
        nd = normalize_domain(str(d or ""))
        if nd:
            out.add(nd)
    return out


@dataclass(frozen=True)
class UrlPrior:
    url: str
    domain: str | None
    prior: float
    source: str  # table / unknown / tilt
    low: bool


def url_prior(url: str, cfg: DomainConfig | None = None, tilted: set[str] | None = None) -> UrlPrior:
    cfg = cfg or config()
    tilted = tilted if tilted is not None else load_tilted_domains()
    host = normalize_domain(url)
    table = _load_table(table_path())
    if host is None:
        return UrlPrior(url, None, cfg.unknown_prior, "unknown", True)
    for cand in _parents(host):
        if cand in tilted:
            entry = table.get(cand)
            prior = entry[2] if entry else cfg.unknown_prior
            return UrlPrior(url, cand, prior, "tilt", True)
    for cand in _parents(host):
        entry = table.get(cand)
        if entry:
            return UrlPrior(url, cand, entry[2], "table", entry[2] < cfg.low_threshold)
    return UrlPrior(url, host, cfg.unknown_prior, "unknown", True)


@dataclass(frozen=True)
class NoteDomainScore:
    mean_prior: float      # 逐 URL 先验均值；无 URL 时 = unknown_prior
    low_share: float       # 低先验 URL 占比 0..1
    penalty: float         # 排序扣分 = low_share × low_penalty
    urls: tuple[UrlPrior, ...]

    def as_log(self) -> dict:
        return {"domain_prior": round(self.mean_prior, 4),
                "domain_low_share": round(self.low_share, 3),
                "domain_penalty": round(self.penalty, 3),
                "domains": [f"{u.domain}:{u.source}:{u.prior:.3f}" for u in self.urls]}


def score_note(note_text: str, cfg: DomainConfig | None = None,
               tilted: set[str] | None = None) -> NoteDomainScore:
    from note_writer.gate import URL_RE  # 与 gate/count_chars 同一份 URL 定义

    cfg = cfg or config()
    tilted = tilted if tilted is not None else load_tilted_domains()
    urls = URL_RE.findall(note_text or "")
    priors = tuple(url_prior(u, cfg, tilted) for u in urls)
    if not priors:
        return NoteDomainScore(cfg.unknown_prior, 1.0, cfg.low_penalty, ())
    low_share = sum(1 for p in priors if p.low) / len(priors)
    mean = sum(p.prior for p in priors) / len(priors)
    return NoteDomainScore(mean, low_share, low_share * cfg.low_penalty, priors)


def reset_caches() -> None:
    """测试/离线回放切换表路径后调用。"""
    _load_table.cache_clear()
    _load_meta.cache_clear()
