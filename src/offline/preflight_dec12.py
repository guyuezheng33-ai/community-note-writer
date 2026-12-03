"""12/12 计分期切换前的只读预检（preflight）。

目的：把 DEC12_GO_LIVE_CHECKLIST 里「能机器验证」的前置条件收敛成一键检查，
降低「切 live 当天一步错、8 周提交不计入排名」的人为失误风险。

严格纪律（可被本文件测试拒绝）：
  * 纯只读 —— 不修改任何 .env / 配置 / 状态 / 事件；不调用会提交的接口；
    不 import 主流程的写操作。
  * 不碰 gate / 阈值 / 排序 / selector / 注记文本 —— 本脚本不参与任何判据。
  * 人工项（真切换动作、第一周复查、官方额度）一律标 MANUAL，不伪造 PASS。
  * 「资格轮现状」与「切换当天动作」分开列：现状检查当前值是否正确；
    动作项提示切换当天要做什么，不替用户执行。
  * 每一项都有可判定标准；输出 PASS/FAIL/MANUAL/INFO。

用法：
    PYTHONPATH=src python src/offline/preflight_dec12.py
"""
import os
import sys
from pathlib import Path

import dotenv

ROOT = Path(__file__).resolve().parents[2]
dotenv.load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "src"))

from note_writer.model_size import SOURCES, from_env

PASS, FAIL, MANUAL = [], [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


def manual(name: str, why: str) -> None:
    MANUAL.append(name)
    print(f"[MANUAL] {name}  {why}")


def info(name: str, detail: str = "") -> None:
    print(f"[INFO] {name}  {detail}")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def main() -> int:
    print("=== 12/12 计分期切换预检（只读，不改任何配置）===\n")

    print("--- A. 资格轮现状：必须保持正确口径 ---")
    provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    model = os.getenv("OPENWEIGHT_MODEL", "").strip()
    test_mode = os.getenv("TEST_MODE", "").strip().lower()
    url = os.getenv("OPENWEIGHT_BASE_URL", "").strip().lower()
    check("provider=openweight", provider == "openweight", provider or "(unset)")
    check("模型=qwen3.8-27b", model == "qwen3.8-27b", model or "(unset)")
    check("资格轮 TEST_MODE=true（资格轮正确口径）", test_mode == "true",
          test_mode or "(unset)")
    check("OpenAI 兼容端点", url.endswith("/chat/completions"), url or "(unset)")
    check("百炼中国站端点", "dashscope.aliyuncs.com" in url, url or "(unset)")

    print("\n--- B. 模型尺寸 bonus 合规（复用已核声明）---")
    claim = from_env()
    d = claim.to_dict()
    check("配置尺寸双档合规(<=50B active & <=50B total)",
          claim.both_eligible is True, str(d))
    check("尺寸来源已核而非临时填写", claim.verified is True,
          f"total_source={claim.total_source} active_source={claim.active_source}")
    verified_sources = [s for s in SOURCES
                        if str(s.get("status", "")).startswith("VERIFIED")]
    check("存在 >=2 外部可核来源", len(verified_sources) >= 2,
          f"n={len(verified_sources)}")

    print("\n--- C. 切换所需凭据与工具就位（只看是否存在，不显示值/不发请求）---")
    for key in ("OPENWEIGHT_API_KEY", "X_API_KEY", "X_API_KEY_SECRET",
                "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"):
        check(f"凭据已配置: {key}", bool(os.getenv(key, "").strip()),
              "set" if os.getenv(key, "").strip() else "MISSING")
    xurl = os.getenv("XURL_BIN", "").strip()
    check("XURL_BIN 指向存在的原生 exe", bool(xurl) and Path(xurl).is_file(),
          xurl or "(unset)")

    print("\n--- D. 容量与时效配置（区分现状 / 切换动作）---")
    cap = _env_int("DAILY_NOTE_CAP", 10)
    check("DAILY_NOTE_CAP>=15（周资格线 105 条/周）", cap >= 15, str(cap))
    if cap < 15:
        manual("提升官方每日额度", "cap 已设但官方新 writer 起始 10/天，"
               "若上限未上调无法跑满 15/天；须人工确认额度")
    max_age = os.getenv("MAX_POST_AGE_HOURS", "").strip()
    info("MAX_POST_AGE_HOURS 现状", max_age or "(unset → 护栏关闭，默认 0)")
    info("切换当天动作 A", "设 TEST_MODE=false（步骤1）")
    info("切换当天动作 B", "设 MAX_POST_AGE_HOURS=8（步骤2，8小时时效护栏）")
    info("切换当天动作 C", "确认 DAILY_NOTE_CAP=15 且官方额度可用（步骤3）")
    info("切换当天动作 D", "确认 OPENWEIGHT_MODEL 未换成更大模型（步骤4）")

    print("\n--- E. 披露文件一致性 ---")
    disc_path = ROOT.parent / "AI_DISCLOSURE.md"
    disc = disc_path.read_text(encoding="utf-8") if disc_path.exists() else ""
    check("披露含模型名", "qwen3.8-27b" in disc or "27b" in disc.lower(),
          str(disc_path.exists()))
    check("披露含双档 bonus", "bonus" in disc.lower() and "50b" in disc.lower(),
          f"bonus={'bonus' in disc.lower()} 50b={'50b' in disc.lower()}")

    print("\n--- F. 人工项（程序不能验证，不伪造 PASS）---")
    manual("12/12 当天真实切 live", "改 .env 后须跑主程序看 RUN SUMMARY "
           "显示 live、events 中 submitted.test_mode=false")
    manual("8h 护栏生效复核", "切 live 后运行日志出现 "
           "'Post-age guard: dropped N posts older than 8h'（N=0 正常）")
    manual("第一周复查（步骤5）", "week 1/8 的 n/100；ClaimOpinion 准入 "
           ">=30% high 且 <=30% low；新通道样本累积后转可判定")

    print(f"\n=== 汇总：PASS={len(PASS)}  FAIL={len(FAIL)}  MANUAL={len(MANUAL)} ===")
    if FAIL:
        print("FAILED:", "; ".join(FAIL))
        print("判定：资格轮前置条件未齐，切换前必须修复上述 FAIL 项。")
        return 1
    print("判定：资格轮前置条件齐备；切换动作与人工项按清单当天执行。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
