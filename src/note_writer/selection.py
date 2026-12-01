"""L1 选贴：expected_crh = p_helpful × p_writeable（coverage-first）。

官方主指标（wsdmcup2027.github.io，本轮已核）：计分期 CRH **总数**，
"agents win by improving coverage"；「更少提交」只是 tie-break 1（总数打平才用）。
因此选贴目标从「宁缺毋滥」翻正为「在配额内最大化期望 CRH 产出」。

两个因子的证据等级（如实声明，不混用）：
  * p_helpful —— 经验校准：公开历史数据 holdout 缓存的 **train 段**（时间切分，
    无未来数据）按 suggestion 计数分桶的 CRH 率，Laplace 平滑向 train 基准率收缩。
    由 src/offline/build_expected_crh.py 生成 data/tables/expected_crh_calibration.json。
    这是**历史离线代理**，不是计分期实测；计分期须用真实 CRH 回执重校准。
  * p_writeable —— **未校准启发式先验（UNVERIFIED）**：仅用于排序，不对外声称
    任何概率含义。有来源链接/有引用上下文的可写性更高，纯媒体无正文更低。

降级路径：校准表缺失时 expected_crh 退化为 float(n_sugg)（旧 selection_score
的排序语义），主流程不中断，但会丢失来源/上下文信号——运行日志会提示。
"""
import json
import os
from functools import lru_cache

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CALIB_PATH = os.path.join(_PROJECT_ROOT, "data", "tables", "expected_crh_calibration.json")

# suggestion 计数分桶上限：4 表示 ">=4"。
MAX_BUCKET = 4


def bucket(n_sugg: int) -> str:
    return str(min(max(int(n_sugg), 0), MAX_BUCKET))


@lru_cache(maxsize=4)
def load_calibration(path: str | None = None) -> dict | None:
    """读取校准表；缺失/损坏返回 None（调用方走降级排序，不编造概率）。"""
    p = path or CALIB_PATH
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data.get("buckets"), dict) or not data["buckets"]:
        return None
    return data


def p_helpful(n_sugg: int, calib: dict | None) -> float | None:
    """该帖历史上（train 段代理）产生 CRH note 的平滑率；无校准返回 None。"""
    if not calib:
        return None
    entry = (calib.get("buckets") or {}).get(bucket(n_sugg))
    if entry is None:
        return float(calib.get("base_rate", 0.0))
    return float(entry["rate"])


def p_writeable(has_source: bool, has_context: bool = False,
                text_empty: bool = False) -> float:
    """可写性先验（UNVERIFIED，仅排序用）。

    base 0.6；有建议来源 +0.2（写作者有可引材料）；有引用/被回复上下文 +0.1；
    正文为空（纯媒体帖）-0.3（数字接地与事实核查都缺材料）。夹在 [0.05, 0.95]。
    """
    v = 0.6 + (0.2 if has_source else 0.0) + (0.1 if has_context else 0.0) \
        - (0.3 if text_empty else 0.0)
    return min(0.95, max(0.05, v))


def expected_crh(n_sugg: int, has_source: bool, has_context: bool = False,
                 text_empty: bool = False, calib: dict | None = None) -> float:
    """期望 CRH 产出分。calib=None 时自动加载；仍缺失则退化为 n_sugg 排序。"""
    if calib is None:
        calib = load_calibration()
    ph = p_helpful(n_sugg, calib)
    if ph is None:
        return float(n_sugg)
    return ph * p_writeable(has_source, has_context, text_empty)