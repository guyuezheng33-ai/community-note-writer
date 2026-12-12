"""作者画像取数：一次批量拉取候选帖作者的公开资料。

设计约束（2026-12-12，RUNBOOK §6.1）：
  * 只读、fail-open：任何失败都返回空 dict，绝不阻断 run。
  * 成本可控：`/2/users?ids=` 单次最多 100 个 id，整个候选短名单一次调用即可，
    属 §6.1「作者画像」预算项（~$0.1/天），不是 feed 扫描。
  * 只提供观察信号，不参与 gate / selection_score 的任何判据；是否据此过滤由
    `ops/author_signal.py` 的 tier 决定，且需先离线验证收益。
"""
from __future__ import annotations

import os

from cnapi.xurl_util import run_xurl

FIELDS = ("created_at,description,public_metrics,verified,verified_type,"
          "protected,username,name,url")
BATCH = 100


def enabled() -> bool:
    """默认关闭。2026-12-12 实测 `/2/users` 被 `client-not-enrolled` 拒绝
    （App 未挂在 Project 下），只有 notes 端点可用；开启只会每天多一次失败调用，
    因此改为显式 `AUTHOR_PROFILE=1` 才启用，待 App 接入 Project 后再评估。"""
    return os.getenv("AUTHOR_PROFILE", "0").strip().lower() in ("1", "true", "yes")


def max_profiles_from_env() -> int:
    try:
        return max(0, int(os.getenv("AUTHOR_PROFILE_MAX", "10")))
    except ValueError:
        return 10


def parse_users(payload: dict | None) -> dict[str, dict]:
    """纯函数：把 /2/users 响应解析成 {author_id: user}。异常结构一律忽略。"""
    out: dict[str, dict] = {}
    if not isinstance(payload, dict):
        return out
    for user in payload.get("data") or []:
        if isinstance(user, dict) and user.get("id"):
            out[str(user["id"])] = user
    return out


def build_path(ids: list[str]) -> str:
    joined = ",".join(ids)
    return f"/2/users?ids={joined}&user.fields={FIELDS}"


def fetch_users(ids: list[str], retries: int = 1) -> dict[str, dict]:
    """按 id 批量取作者资料；任何异常都降级为空结果（不阻断 run）。"""
    clean = [str(i) for i in ids if i]
    out: dict[str, dict] = {}
    for start in range(0, len(clean), BATCH):
        chunk = clean[start:start + BATCH]
        try:
            payload = run_xurl(["xurl", build_path(chunk)], retries=retries)
        except Exception as exc:  # noqa: BLE001 - 画像属附加观察，失败不影响主流程
            detail = str(exc)
            if "client-not-enrolled" in detail or "Client Forbidden" in detail:
                print("[warn] author profile unavailable: app not enrolled in a Project "
                      "(`client-not-enrolled`); only notes endpoints are usable — RUNBOOK §6.1")
            else:
                print(f"[warn] author profile fetch failed ({type(exc).__name__}); continuing")
            continue
        out.update(parse_users(payload))
    return out