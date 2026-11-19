"""独立验证准入判定的边界逻辑（mock 数据，不依赖 API key）。"""
import os
import sys
from contextlib import redirect_stdout
from io import StringIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check_admission as ca  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def note(co, uv, ha):
    def outcome(et, b):
        return {"evaluator_type": et, "evaluator_score_bucket": b}
    return {"test_result": {"evaluation_outcome": [
        outcome("ClaimOpinion", co), outcome("UrlValidity", uv), outcome("HarassmentAbuse", ha)
    ]}}


def run(notes):
    buf = StringIO()
    with redirect_stdout(buf):
        result = ca.check(notes)
    return result, buf.getvalue()


def main():
    # 刚好达标：15/50 high claim(30%), 0 low, 48/50 url high(96%), 49/50 abuse high(98%)
    notes = [note("high", "high", "high") for _ in range(15)]
    notes += [note("medium", "high", "high") for _ in range(33)]
    notes += [note("medium", "high", "low") for _ in range(1)]   # low claim 1/50=2%
    notes += [note("medium", "low", "high") for _ in range(1)]   # url low 1/50 -> 98% high
    ok, _ = run(notes)
    check("刚好达标边界判定为通过", ok is True)

    # ClaimOpinion high 不足 30%（14/50=28%）
    bad = [note("high", "high", "high") for _ in range(14)]
    bad += [note("medium", "high", "high") for _ in range(36)]
    ok, txt = run(bad)
    check("ClaimOpinion high 不足被拒", ok is False and "ClaimOpinion high" in txt)

    # UrlValidity high 不足 95%（47/50=94%）
    bad2 = [note("high", "high", "high") for _ in range(20)]
    bad2 += [note("medium", "low", "high") for _ in range(3)]
    bad2 += [note("medium", "high", "high") for _ in range(27)]
    ok, txt = run(bad2)
    check("UrlValidity 不足被拒", ok is False and "UrlValidity" in txt)

    # ClaimOpinion low 超 30%（16/50=32%）
    bad3 = [note("high", "high", "high") for _ in range(17)]
    bad3 += [note("low", "high", "high") for _ in range(16)]
    bad3 += [note("medium", "high", "high") for _ in range(17)]
    ok, txt = run(bad3)
    check("ClaimOpinion low 超标被拒", ok is False and "low  <=" in txt)

    # 空列表
    ok, txt = run([])
    check("空注记列表优雅提示", ok is False and "没有 test_mode" in txt)

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
