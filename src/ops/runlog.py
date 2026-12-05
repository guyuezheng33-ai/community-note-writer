"""Human-readable run log via the standard library `logging` facade.

The JSONL telemetry (ops.telemetry) is the machine-readable audit trail.
This module mirrors the same objective events into a plain-text `run.log`
under data/ops/ so an operator can inspect a run without parsing JSONL.
It records only quantities already present in the telemetry event - never
credentials, never invented numbers.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

# Anchor to the project root so the log lands in the same place no matter which
# working directory the command was launched from (src/, note-writer/, repo root).
_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
DEFAULT_LOG_PATH = os.path.join(_PROJECT_ROOT, "data", "ops", "run.log")


def get_logger(path: str = DEFAULT_LOG_PATH) -> logging.Logger:
    """Return a logger writing JSON lines to `path` (one handler, idempotent)."""
    logger = logging.getLogger("note_writer.runlog")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    target = os.path.abspath(path)
    if not any(getattr(h, "_note_writer_path", None) == target for h in logger.handlers):
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        handler = logging.FileHandler(target, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        handler._note_writer_path = target  # type: ignore[attr-defined]
        logger.handlers = [h for h in logger.handlers
                           if getattr(h, "_note_writer_path", None) != target]
        logger.addHandler(handler)
    return logger


def append(event: dict[str, Any], path: str = DEFAULT_LOG_PATH) -> None:
    """与 emit 同一行格式（"%(asctime)s event <json>"），但每次打开-追加-关闭文件。

    main.py 用它把事件镜像到与 events.jsonl 同目录的 run.log（2026-12-05）：
    不持有文件句柄（Windows 临时目录可清理），也不会因为 logger 上挂着多个
    路径的 handler 而把一条事件写进多份 run.log。
    """
    import time

    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    now = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f",{int((now % 1) * 1000):03d}"
    line = f"{stamp} event {json.dumps(event, ensure_ascii=False, default=str, sort_keys=True)}\n"
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(line)


def emit(event: dict[str, Any], path: str = DEFAULT_LOG_PATH) -> None:
    """Mirror one telemetry event into the human-readable run log."""
    logger = get_logger(path)
    logger.info("event %s", json.dumps(event, ensure_ascii=False, default=str, sort_keys=True))
    for handler in list(logger.handlers):
        handler.flush()
