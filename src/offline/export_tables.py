"""Export the already-computed statistical signals as machine-readable CSV tables.

signals.json / rating_signals.json are aggregates over >3M real Community Notes.
They are nested JSON, awkward to inspect or feed into spreadsheets / external
tools. This module flattens the real aggregates into CSV tables so a reviewer can
open them directly and check every number against the source JSON.

No new statistics are computed here: every CSV cell is copied verbatim from the
real aggregate values. Missing fields are rejected rather than filled with zeros.
"""
from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # .../note-writer
DATA_DIR = PROJECT_ROOT / "data"
TABLES_DIR = DATA_DIR / "tables"

DOMAIN_HEADER = ("domain", "n", "crh", "smoothed_rate")
TOPIC_HEADER = ("topic", "crh", "total", "rate")
CALIB_HEADER = ("metric", "n", "mean", "p25", "median", "p75")


def _require(row: dict[str, Any], fields: Sequence[str], where: str) -> None:
    missing = [f for f in fields if f not in row]
    if missing:
        raise ValueError(f"{where}: missing fields {missing}")


def domain_rows(signals: dict[str, Any]) -> list[list[Any]]:
    """Flatten S1 domain whitelist; sort by smoothed CRH rate desc for review."""
    src = signals.get("S1_domain_whitelist", {})
    rows: list[list[Any]] = []
    for domain, v in src.items():
        _require(v, DOMAIN_HEADER[1:], f"domain[{domain}]")
        rows.append([domain, v["n"], v["crh"], v["smoothed_rate"]])
    rows.sort(key=lambda r: (-float(r[3]), -int(r[1]), str(r[0])))
    return rows


def topic_rows(signals: dict[str, Any]) -> list[list[Any]]:
    """Flatten S2 topic priors; sort by observed CRH rate desc."""
    src = signals.get("S2_topic_priors", {})
    rows: list[list[Any]] = []
    for topic, v in src.items():
        _require(v, TOPIC_HEADER[1:], f"topic[{topic[:40]}]")
        rows.append([topic, v["crh"], v["total"], v["rate"]])
    rows.sort(key=lambda r: (-float(r[3]), -int(r[2]), str(r[0])))
    return rows


def calibration_rows(ratings: dict[str, Any]) -> list[list[Any]]:
    """Flatten S5 rating-calibration distributions (real helpful-rate stats)."""
    src = ratings.get("S5_rating_calibration", {})
    rows: list[list[Any]] = []
    for metric, v in src.items():
        if not isinstance(v, dict):
            continue
        if not all(f in v for f in CALIB_HEADER[1:]):
            continue  # skip non-distribution entries (interpretation, counts)
        rows.append([metric, v["n"], v["mean"], v["p25"], v["median"], v["p75"]])
    rows.sort(key=lambda r: str(r[0]))
    return rows


def _write_csv(path: Path, header: Sequence[str], rows: Sequence[Sequence[Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def export_tables(signals: dict[str, Any], ratings: dict[str, Any],
                  out_dir: Path | str) -> dict[str, Path]:
    """Write the three real tables; return name->path. Pure w.r.t. its inputs."""
    out = Path(out_dir)
    return {
        "domain_whitelist": _write_csv(out / "domain_whitelist.csv", DOMAIN_HEADER,
                                       domain_rows(signals)),
        "topic_priors": _write_csv(out / "topic_priors.csv", TOPIC_HEADER,
                                   topic_rows(signals)),
        "rating_calibration": _write_csv(out / "rating_calibration.csv", CALIB_HEADER,
                                         calibration_rows(ratings)),
    }


def main() -> int:
    signals = json.loads((DATA_DIR / "signals.json").read_text(encoding="utf-8"))
    ratings = json.loads((DATA_DIR / "rating_signals.json").read_text(encoding="utf-8"))
    paths = export_tables(signals, ratings, TABLES_DIR)
    for name, p in paths.items():
        n = sum(1 for _ in p.open(encoding="utf-8")) - 1
        print(f"exported {name}: {p.relative_to(PROJECT_ROOT)} rows={n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
