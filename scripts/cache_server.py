"""本地检索缓存服务器：接收浏览器里抽出来的搜索结果，落盘成 pipeline 能读的缓存。

2026-12-23：自动检索全被封（ddg 按 IP 挑战、Bing 拆词、Harnyx 欠费），唯一稳定且
零成本的证据来源是"真实浏览器里的 Bing 结果页"。这个服务器只做一件事：
页面 JS 把 (url,title,snippet) POST 过来，按 query 的 sha1 写成
data/ops/search_cache/<key>.json，`research.cache_sources()` 再读回去。

只监听 127.0.0.1，只写 search_cache 目录，不接受任意路径。
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.getenv("CACHE_SERVER_PORT", "8777"))
ROOT = Path(os.getenv("SEARCH_CACHE_DIR", "data/ops/search_cache")).resolve()
MAX_BODY = 512 * 1024


class Handler(BaseHTTPRequestHandler):
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "content-type")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        n = len(list(ROOT.glob("*.json"))) if ROOT.exists() else 0
        self.wfile.write(json.dumps({"ok": True, "cached": n, "dir": str(ROOT)}).encode())

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/put":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            self.send_error(400)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self.send_error(400)
            return
        key = str(payload.get("key") or "").strip()
        if not key.isalnum() or len(key) > 40:
            self.send_error(400)
            return
        rows = [r for r in (payload.get("sources") or [])
                if isinstance(r, dict) and str(r.get("url") or "").startswith("http")]
        ROOT.mkdir(parents=True, exist_ok=True)
        out = {"query": str(payload.get("query") or "")[:400], "sources": rows}
        (ROOT / f"{key}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "key": key, "n": len(rows)}).encode())

    def log_message(self, *args) -> None:  # 静默
        return


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    print(f"cache server on 127.0.0.1:{PORT} -> {ROOT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
