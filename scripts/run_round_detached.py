"""scripts/run_round_detached.py — 以「没有控制台」的方式启动一轮 main.py。

为什么需要它：2026-12-16 20:09 / 21:09 / 22:09 连续三轮计划任务都在开跑后
几秒到几分钟以 3221225786（0xC000013A，STATUS_CONTROL_C_EXIT）结束。任务计划
程序的日志显示它只是「记录」了这个退出码，并没有主动终止任务；System 日志同
时段没有任何事件。这个组合说明是外部把 powershell 所在的控制台拆掉了：
main.py 与 powershell 共用同一个控制台（Start-Process -NoNewWindow），
控制台一关，父与子一起死。

对照实验：用 CREATE_NO_WINDOW 起一个完全不带控制台的 dry-run，
12 分钟以上没有被杀（同机同时段任务里的那一轮 4 分 43 秒就死了）。

所以本脚本做两件事：
  1. FreeConsole()：把自己从上层的控制台脱离，父进程（run_fill.ps1 的 powershell）
     被带走时本进程不受影响；
  2. 用 CREATE_NO_WINDOW|DETACHED_PROCESS 起 main.py：子进程完全没有控制台，
     控制台被关也与它无关。

这样即使 run_fill.ps1 的 powershell 又被外部拆掉，这一轮跑批仍会跑完并提交。
用法：
  python scripts\\run_round_detached.py --out <stdout日志> --err <stderr日志>
      --timeout <秒> -- <python可执行文件> <参数...>
退出码：子进程的退出码；超时强杀后返回 124（与 run_fill.ps1 原有约定一致）。
"""
import argparse
import contextlib
import ctypes
import os
import subprocess
import sys


def _free_console() -> None:
    """把自己从上层控制台脱离（Windows）；其它平台什么都不做。"""
    if os.name == "nt":
        with contextlib.suppress(Exception):
            ctypes.windll.kernel32.FreeConsole()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="子进程 stdout 落盘路径")
    ap.add_argument("--err", required=True, help="子进程 stderr 落盘路径")
    ap.add_argument("--timeout", type=int, default=0, help="墙钟看门狗，0 表示不限")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="-- 之后的真实命令行")
    args = ap.parse_args()

    cmd = [c for c in args.cmd if c != "--"]
    if not cmd:
        print("run_round_detached: empty command", file=sys.stderr)
        return 125

    _free_console()

    flags = 0
    if os.name == "nt":
        flags = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS

    try:
        with open(args.out, "wb") as out, open(args.err, "wb") as err:
            try:
                proc = subprocess.Popen(
                    cmd, stdout=out, stderr=err, creationflags=flags, cwd=os.getcwd()
                )
            except OSError as exc:
                err.write(f"spawn failed: {exc}\n".encode("utf-8", "replace"))
                return 125
            try:
                return proc.wait(timeout=args.timeout or None)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(Exception):
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                    )
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=20)
                return 124
    except OSError as exc:
        print(f"run_round_detached: cannot open log files: {exc}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    sys.exit(main())
