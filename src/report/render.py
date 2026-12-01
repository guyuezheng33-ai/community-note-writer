"""Presentation layer: render run telemetry and measured evidence into a report.

Design rules (same as the rest of the product):
  * Pure functions: fixed input -> fixed output, so a test can pin the structure.
  * No invented money figures: when provider unit prices are not configured,
    the rendered cost line says so explicitly instead of quoting a dollar value.
  * Only report quantities that were actually measured (telemetry.summarize /
    offline holdout results); never fabricate evidence.
"""
from __future__ import annotations

from collections import Counter
from html import escape as _html_escape
from typing import Any


def render_cost_lines(stats: dict[str, Any]) -> str:
    """Cost/latency section. Never invent a price when unit prices are unset."""
    lines = [
        "## Cost & telemetry",
        f"- events: {stats.get('events', 0)}",
        f"- tokens in/out: {stats.get('input_tokens', 0)}/{stats.get('output_tokens', 0)}",
        f"- mean latency ms: {stats.get('mean_latency_ms')}",
    ]
    if stats.get("unit_prices_configured") and stats.get("estimated_cost_usd") is not None:
        lines.append(f"- estimated cost USD: {stats['estimated_cost_usd']} (unit prices configured)")
    else:
        lines.append("- estimated cost USD: NOT QUOTED - unit prices unverified")
    return "\n".join(lines)


def render_snapshots(snapshots: list | None = None) -> str:
    """Data-version section: fingerprints of the exact inputs used."""
    lines = ["## Data snapshots"]
    if not snapshots:
        lines.append("- none recorded")
        return "\n".join(lines)
    for s in snapshots:
        lines.append(f"- {s.get('file', '?')}: sha256={s.get('sha256', '?')} "
                     f"size={s.get('size_bytes', '?')}")
    return "\n".join(lines)


def render_run_report(
    stats: dict[str, Any],
    outcomes: Counter,
    meta: dict[str, Any] | None = None,
    snapshots: list | None = None,
) -> str:
    """Render a structured Markdown run report from measured quantities."""
    meta = meta or {}
    lines = [
        "# CN note writer - run report",
        "",
        "## Run",
        f"- run_id: {meta.get('run_id', 'unknown')}",
        f"- fetched_utc: {meta.get('fetched_utc', 'unknown')}",
        "",
        "## Outcomes",
    ]
    for key, value in sorted((outcomes or {}).items()):
        lines.append(f"- {key}: {value}")
    lines += ["", render_cost_lines(stats), "", render_snapshots(snapshots), ""]
    log_path = str(meta.get("log_path", "")).strip()
    lines += [
        "## Evidence",
        f"- audit log: {log_path or 'not configured'}",
        f"- events recorded: {stats.get('events', 0)}",
        "",
        "## Boundary",
        "- Metrics describe this run only; no projection to future runs.",
        "- Run-level numbers do not change the offline note-selection verdict.",
        "- No dollar figure is claimed unless provider unit prices were configured.",
        "",
    ]
    return "\n".join(lines)


def render_report_html(report_md: str) -> str:
    """Wrap a rendered Markdown report into a minimal, escaped HTML page."""
    body = _html_escape(report_md)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<title>CN note writer run report</title></head>"
        f"<body><pre>{body}</pre></body></html>"
    )
