"""Independent acceptance for the human-readable run log (ops.runlog).

Checks with a temporary log path (no network, no real credentials):
  1. emit() creates the file and writes the event.
  2. written line contains the event fields.
  3. get_logger() is idempotent (no duplicate handlers on repeat calls).
  4. a suspicious credential value never reaches the log in plaintext; the
     event is retained with a _redacted marker (audit-integrity rule).
  5. two emits append two lines, both flushed to disk.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import runlog, telemetry

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def main():
    print("=== 日志层独立验收 ===")
    with tempfile.TemporaryDirectory() as d:
        lp = os.path.join(d, "run.log")
        logger1 = runlog.get_logger(lp)
        logger2 = runlog.get_logger(lp)
        check("idempotent handlers", len(logger1.handlers) == len(logger2.handlers) == 1)

        ev = {"run_id": "r1", "ts": 1.0, "stage": "llm", "post_id": "p1",
              "provider": "xai", "model": "grok-4.3", "decision": "gated"}
        runlog.emit(ev, lp)
        data = Path(lp).read_text(encoding="utf-8")
        check("file created", os.path.isfile(lp))
        check("event fields present", "r1" in data and "grok-4.3" in data and "gated" in data)

        runlog.emit(dict(ev, post_id="p2"), lp)
        lines = [x for x in Path(lp).read_text(encoding="utf-8").splitlines() if x.strip()]
        check("two lines appended", len(lines) == 2)
        check("second event present", '"post_id": "p2"' in lines[1] or "'post_id': 'p2'" in lines[1])

        jp = os.path.join(d, "events.jsonl")
        # 设计口径（telemetry._redact_secrets docstring）：凭据绝不明文入日志，
        # 但事件保留并打 _redacted 标记，避免审计链因"帖子恰好讨论 API key"而空洞。
        # 判据比旧的"整条丢弃"更严：既要求不泄漏，又要求事件不丢。
        ev = telemetry.log_event(jp, run_id="r", stage="s", post_id="p",
                                 provider="x", model="m", api_key="sk-abcdefghijklmnop")
        disk = Path(jp).read_text(encoding="utf-8")
        check("credential not in plaintext", "sk-abcdefghijklmnop" not in disk)
        check("event retained with redaction marker",
              ev.get("_redacted") is True and "[REDACTED]" in disk)

        # Windows 下 FileHandler 持有句柄会阻止临时目录清理；显式关闭。
        for handler in list(logger1.handlers):
            handler.close()
            logger1.removeHandler(handler)

    print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
