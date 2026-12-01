"""L0 信号加载器：读取离线构建的 signals.json，供在线各层使用。"""
import json
import os
from functools import lru_cache

_SIGNALS_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "signals.json"
)
_RATING_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "rating_signals.json"
)


@lru_cache(maxsize=1)
def get_signals():
    """加载并合并 L0 信号（notes 派生 + ratings 派生）。

    任一文件缺失时优雅降级：返回已加载的部分，不影响主流程运行。
    """
    merged = {}
    # 先加载 ratings 信号，再加载主信号；主信号的 meta 必须保留
    # （它记录合规声明/真实表头/CRH 数量，被 verify 用于验收）。
    for path, meta_key in ((_RATING_PATH, "rating_meta"), (_SIGNALS_PATH, "meta")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                part = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if meta_key == "rating_meta" and "meta" in part:
            merged["rating_meta"] = part.pop("meta")
        merged.update(part)
    return merged


def domain_rate(url):
    """查询单个域名在历史上的 CRH 平滑率；未收录返回 None。"""
    signals = get_signals()
    if not url or not signals:
        return None
    from urllib.parse import urlparse
    try:
        d = urlparse(url).netloc.lower().removeprefix("www.")
    except Exception:  # noqa: BLE001 - 域名解析外围兜底，异常返回 None
        return None
    entry = signals.get("S1_domain_whitelist", {}).get(d)
    return entry["smoothed_rate"] if entry else None
