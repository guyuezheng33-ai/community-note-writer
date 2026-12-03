"""xurl 调用封装。

Windows 兼容性：npm 全局安装的 xurl 是 `xurl.cmd` shim，Python 的
subprocess（shell=False）无法直接执行 .cmd，会抛 WinError 2。真正的
可执行文件是包内 `binary/xurl.exe`。这里用 XURL_BIN 环境变量显式指定，
并保留其他平台的默认行为。绝不使用 shell=True（URL 含 & ? 会被 shell 解释）。
"""
import json
import os
import shutil
import subprocess
import time
from typing import Any


def resolve_xurl() -> str:
    """返回可被 subprocess 直接执行的 xurl 路径。"""
    override = os.getenv("XURL_BIN")
    if override:
        return override
    found = shutil.which("xurl")
    if found and not found.lower().endswith((".cmd", ".bat", ".ps1")):
        return found
    # Windows: npm shim 是 .cmd；推导同包内的原生二进制。
    if found:
        pkg_bin = os.path.join(
            os.path.dirname(found), "node_modules", "@xdevplatform", "xurl",
            "binary", "xurl.exe",
        )
        if os.path.isfile(pkg_bin):
            return pkg_bin
    return found or "xurl"


def run_xurl(
    cmd: list[str],
    verbose_if_failed: bool = False,
    retries: int = 0,
    backoff: float = 0.5,
) -> dict[str, Any]:
    """
    Run `xurl` and return its JSON stdout as a Python dict.
    On Windows the leading "xurl" is resolved to a native executable.

    ``retries`` only retries on ``CalledProcessError`` (transient API/network
    failures). Default 0 keeps every existing call site's behaviour identical.
    Callers MUST only pass retries>0 for idempotent GET requests — never for
    note submission or withdrawal, where a retry could duplicate a write.
    ``backoff`` is injectable so tests never sleep in real time.
    """
    resolved = list(cmd)
    if resolved and resolved[0] == "xurl":
        resolved[0] = resolve_xurl()
    attempts = max(1, retries + 1)
    last_exc: subprocess.CalledProcessError | None = None
    for attempt in range(attempts):
        try:
            completed = subprocess.run(resolved, check=True, text=True, capture_output=True)
            return json.loads(completed.stdout)
        except subprocess.CalledProcessError as exc:
            last_exc = exc
            if verbose_if_failed:
                print(exc.stderr)
                print(f"\n[ xurl failed with exit code {exc.returncode} "
                      f"(attempt {attempt + 1}/{attempts}) ]", flush=True)
                if exc.stdout:
                    print("── stdout ──")
                    print(exc.stdout, end="", flush=True)
                if exc.stderr:
                    print("── stderr ──")
                    print(exc.stderr, end="", flush=True)
            if attempt + 1 < attempts:
                time.sleep(backoff * (2 ** attempt))
                continue
            raise
    assert last_exc is not None  # unreachable; keeps type checkers happy
    raise last_exc
