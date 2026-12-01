"""Independent acceptance for the real CSV table export (no network, no real data needed).

Verifies: row counts equal the source JSON entries; every numeric cell round-trips
from the real aggregate value; output is deterministic; missing fields are
rejected (never fabricated); sorting never drops or duplicates an entry.
"""
import csv
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from offline.export_tables import (
    CALIB_HEADER,
    DOMAIN_HEADER,
    TOPIC_HEADER,
    domain_rows,
    export_tables,
    topic_rows,
)

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")


def _read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as fh:
        r = csv.reader(fh)
        header = next(r)
        return header, list(r)


SIGNALS = {
    "S1_domain_whitelist": {
        "b.com": {"n": 10, "crh": 3, "smoothed_rate": 0.3},
        "a.com": {"n": 100, "crh": 40, "smoothed_rate": 0.4},
        "c.com": {"n": 5, "crh": 1, "smoothed_rate": 0.2},
    },
    "S2_topic_priors": {
        "t1": {"crh": 2, "total": 10, "rate": 0.2},
        "t2": {"crh": 9, "total": 10, "rate": 0.9},
    },
}
RATINGS = {
    "S5_rating_calibration": {
        "helpful_rate": {"n": 100, "mean": 0.6, "p25": 0.4, "median": 0.6, "p75": 0.8},
        "interpretation": "a sentence, not a distribution",
    }
}

print("=== 真实表导出验收 ===")

with tempfile.TemporaryDirectory() as td:
    out = Path(td)
    paths = export_tables(SIGNALS, RATINGS, out)

    h, d = _read_csv(paths["domain_whitelist"])
    check("domain 表头逐字正确", tuple(h) == DOMAIN_HEADER)
    check("domain 行数=JSON 条数(3)", len(d) == 3)
    check("domain 按 smoothed_rate 降序", [r[0] for r in d] == ["a.com", "b.com", "c.com"])
    check("domain 数值逐条来自真实 JSON 不失真",
          d[0] == ["a.com", "100", "40", "0.4"] and d[1] == ["b.com", "10", "3", "0.3"])
    check("domain 无重复无丢失", {r[0] for r in d} == {"a.com", "b.com", "c.com"})

    h, t = _read_csv(paths["topic_priors"])
    check("topic 表头逐字正确", tuple(h) == TOPIC_HEADER)
    check("topic 行数=JSON 条数(2)", len(t) == 2)
    check("topic 数值来自真实 JSON", t[0] == ["t2", "9", "10", "0.9"])

    h, c = _read_csv(paths["rating_calibration"])
    check("rating 表头逐字正确", tuple(h) == CALIB_HEADER)
    check("rating 只导出分布条目(跳过解释句)", len(c) == 1)
    check("rating 数值逐格来自真实 JSON",
          c[0] == ["helpful_rate", "100", "0.6", "0.4", "0.6", "0.8"])

    # 确定性：两次导出逐字节一致
    paths2 = export_tables(SIGNALS, RATINGS, out / "again")
    check("确定性：两次导出逐字节一致",
          all(paths[k].read_bytes() == paths2[k].read_bytes() for k in paths))

    # 反例：缺字段必须拒绝，不能补零
    bad = {"S1_domain_whitelist": {"x.com": {"n": 1, "crh": 0}}}
    try:
        domain_rows(bad)
        check("反例：domain 缺 smoothed_rate 被拒绝", False)
    except ValueError:
        check("反例：domain 缺 smoothed_rate 被拒绝", True)

    bad2 = {"S2_topic_priors": {"x": {"crh": 1, "total": 2}}}
    try:
        topic_rows(bad2)
        check("反例：topic 缺 rate 被拒绝", False)
    except ValueError:
        check("反例：topic 缺 rate 被拒绝", True)

    # 反例：空输入产出只有表头，不编造行
    empty = export_tables({}, {}, out / "empty")
    _, ed = _read_csv(empty["domain_whitelist"])
    check("反例：空输入只出表头不编造行", len(ed) == 0)

print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
sys.exit(1 if FAIL else 0)
