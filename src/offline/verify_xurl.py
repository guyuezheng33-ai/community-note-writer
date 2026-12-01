"""独立验证 xurl Windows 路径解析（不发起真实网络请求）。

判定标准：
- resolve_xurl 在 Windows 上必须指向真实存在的原生 .exe，而非 .cmd shim
- 有 XURL_BIN 时优先用它
- run_xurl 把 cmd[0] 替换成解析结果，且完整保留其余参数（URL 中的 & ? 不被改写）
- 绝不使用 shell=True
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")


class Completed:
    def __init__(self):
        self.stdout = '{"data": []}'
        self.stderr = ""


def main():
    # 1) 当前 .env 配置下解析到真实存在的 exe
    from dotenv import load_dotenv

    import cnapi.xurl_util as xu
    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), ".env"))
    resolved = xu.resolve_xurl()
    check("解析到 Windows 原生 exe", resolved.lower().endswith(".exe"), f"path={resolved}")
    check("解析结果真实存在", os.path.isfile(resolved), f"exists={os.path.isfile(resolved)}")
    check("不是 .cmd shim", not resolved.lower().endswith((".cmd", ".bat", ".ps1")))

    # 2) 无 XURL_BIN 时也能自动推导（模拟 PATH 只有 npm-global）
    with mock.patch.dict(os.environ, {"XURL_BIN": ""}, clear=False):
        os.environ.pop("XURL_BIN", None)
        with mock.patch.object(xu.shutil, "which",
                               return_value=r"D:\OpenClaw\npm-global\xurl.CMD"):
            auto = xu.resolve_xurl()
        check("自动从 .cmd 推导出同包 exe", auto.lower().endswith("xurl.exe"),
              f"auto={auto}")
        check("自动推导结果真实存在", os.path.isfile(auto))

    # 3) run_xurl 参数不被改写、且不用 shell=True
    url_path = ("/2/notes/search/posts_eligible_for_notes?test_mode=true"
                "&max_results=5&tweet.fields=author_id,created_at")
    with mock.patch.object(xu.subprocess, "run", return_value=Completed()) as run:
        out = xu.run_xurl(["xurl", url_path])
    called_cmd = run.call_args.args[0]
    check("cmd[0] 被替换为解析出的 exe", called_cmd[0].lower().endswith("xurl.exe"),
          f"cmd0={called_cmd[0]}")
    check("URL 参数原样保留（& ? 未被改写）", called_cmd[1] == url_path)
    check("未使用 shell=True", "shell" not in run.call_args.kwargs
          or run.call_args.kwargs.get("shell") is False)
    check("返回解析后的 dict", out == {"data": []})

    print(f"\nPASS={len(PASS)}  FAIL={len(FAIL)}")
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
