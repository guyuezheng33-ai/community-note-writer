"""Structured run/cost audit for the mandatory system write-up.

Official rule (wsdmcup2027.github.io, re-fetched this round)::

    Write-ups must also report the cost of development and operation, including
    any hardware used and any token, tool-use or X API costs.

Design rules:
  * Record only objective quantities: token counts, call counts, latency,
    decisions, gate scores, note ids.
  * NEVER hard-code a price. Provider unit prices are UNVERIFIED until read
    from the billing page; configure them via NOTE_USD_PER_1K_INPUT /
    NOTE_USD_PER_1K_OUTPUT. When unset, estimated_cost_usd is None.
  * NEVER log a credential. log_event rejects suspicious values so a leak is
    a hard failure rather than a silent one.
  * Append-only JSONL under data/ops/ (gitignored).
"""
import json
import os
import re
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

DEFAULT_LOG_PATH = os.path.join("data", "ops", "events.jsonl")

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}", re.I),
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|consumer[_-]?secret)\s*[:=]\s*\S+"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{16,}", re.I),
)

REQUIRED_FIELDS = ("run_id", "ts", "stage", "post_id", "provider", "model")


def new_run_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]


def _assert_no_secret(event: Dict[str, Any]) -> None:
    blob = json.dumps(event, ensure_ascii=False, default=str)
    for pattern in _SECRET_PATTERNS:
        if pattern.search(blob):
            raise ValueError("refusing to log an event that looks like a credential")


def usd_cost(input_tokens: Optional[int], output_tokens: Optional[int]) -> Optional[float]:
    """None when unit prices are not configured - never invent a price."""
    pin = os.getenv("NOTE_USD_PER_1K_INPUT", "").strip()
    pout = os.getenv("NOTE_USD_PER_1K_OUTPUT", "").strip()
    if not pin or not pout or input_tokens is None or output_tokens is None:
        return None
    return round((input_tokens / 1000.0) * float(pin)
                 + (output_tokens / 1000.0) * float(pout), 6)


def log_event(path: str, **fields: Any) -> Dict[str, Any]:
    event = dict(fields)
    event.setdefault("ts", time.time())
    missing = [k for k in REQUIRED_FIELDS if k not in event]
    if missing:
        raise ValueError(f"telemetry event missing required fields: {missing}")
    _assert_no_secret(event)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    return event


def read_events(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def summarize(events: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate objective quantities for the cost section of the write-up."""
    items = list(events)
    stages: Dict[str, int] = {}
    decisions: Dict[str, int] = {}
    total_in = total_out = 0
    latencies: List[float] = []
    for e in items:
        stages[e.get("stage", "?")] = stages.get(e.get("stage", "?"), 0) + 1
        if e.get("decision"):
            decisions[str(e["decision"])] = decisions.get(str(e["decision"]), 0) + 1
        total_in += int(e.get("input_tokens") or 0)
        total_out += int(e.get("output_tokens") or 0)
        if e.get("latency_ms") is not None:
            latencies.append(float(e["latency_ms"]))
    return {
        "events": len(items),
        "stages": stages,
        "decisions": decisions,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "estimated_cost_usd": usd_cost(total_in, total_out),
        "unit_prices_configured": bool(
            os.getenv("NOTE_USD_PER_1K_INPUT") and os.getenv("NOTE_USD_PER_1K_OUTPUT")
        ),
        "mean_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "note": "Set NOTE_USD_PER_1K_* from the provider billing page before quoting any dollar figure.",
    }
