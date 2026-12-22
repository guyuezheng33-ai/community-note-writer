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


def _xurl_timeout() -> float:
    """单次 xurl 子进程硬超时（秒）。

    2026-12-12：真实 dry-run 里整批卡死 25 分钟无任何事件——subprocess.run 原来
    没有 timeout，xurl 一旦网络停顿就永久阻塞，挂机跑批会被一条命令吃掉整个
    时间预算。这里给默认 45s 的硬上限；超时按一次失败处理，交给上层的重试/退避
    或 research 的异常隔离，绝不静默成功。
    """
    raw = os.getenv("XURL_TIMEOUT_SEC", "45").strip()
    try:
        return max(5.0, float(raw))
    except ValueError:
        return 45.0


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
    # 2026-12-23 OAuth2 迁移预留：X 将于 2027-01-31 停用 OAuth 1.0a（官方公告 12-05），
    # 且 GET /2/notes/quota 与 POST /2/notes/evaluate 只接受 OAuth2 用户 token。
    # 配了 XURL_APP 就按该 app 走 `xurl --app <name>`；不配则行为与迁移前完全一致，
    # 回滚只需删掉这个环境变量。
    app = (os.getenv("XURL_APP") or "").strip()
    if app and "--app" not in resolved:
        resolved = [resolved[0], "--app", app] + resolved[1:]
    attempts = max(1, retries + 1)
    last_exc: subprocess.CalledProcessError | None = None
    for attempt in range(attempts):
        try:
            # 2026-12-14 事故根因修复：Windows GBK locale 下 text=True 用 locale 解码
            # xurl 的 UTF-8 输出，遇 0xa2 等字节抛 UnicodeDecodeError → stdout=None →
            # json.loads(None) 崩溃 → 整批 0 提交。显式 encoding="utf-8", errors="replace"
            # 保证永远拿到字符串；再对空 stdout / 非 JSON 显式转 CalledProcessError，
            # 交给上层既有重试/退避与"失败即报错"语义，绝不静默成功。
            completed = subprocess.run(resolved, check=True, text=True, capture_output=True,
                                       timeout=_xurl_timeout(), encoding="utf-8", errors="replace")
            stdout = completed.stdout
            if not stdout or not stdout.strip():
                raise subprocess.CalledProcessError(
                    returncode=-10, cmd=resolved, output="",
                    stderr="xurl 返回空 stdout（无输出/解码失败），按失败处理",
                )
            try:
                return json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise subprocess.CalledProcessError(
                    returncode=-11, cmd=resolved, output=stdout[:2000],
                    stderr=f"xurl stdout 非合法 JSON：{exc}",
                ) from exc
        except subprocess.TimeoutExpired as exc:
            # 转成 CalledProcessError：上层既有的重试/退避与"失败即报错"语义保持不变。
            last_exc = subprocess.CalledProcessError(
                returncode=-9, cmd=resolved,
                output=(exc.stdout or b"").decode("utf-8", "ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr=f"xurl 子进程超时（>{_xurl_timeout():.0f}s），按失败处理",
            )
            if verbose_if_failed:
                print(last_exc.stderr, flush=True)
            if attempt + 1 < attempts:
                time.sleep(backoff * (2 ** attempt))
                continue
            raise last_exc from exc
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
