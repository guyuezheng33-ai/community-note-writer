"""Offline data ingestion: one implementation for reading the official zipped TSVs.

The competition ships data as `.zip` archives containing a single TSV. Three
scripts previously re-implemented the same zip->TextIOWrapper->csv reader.
This module is that single ingestion path: it is the real `load_data()` used by
the signal builders and the backtest, and it is a pure generator over rows.

Design rules:
  * Read from the official archive path, no network, no synthetic rows.
  * Yield dict rows keyed by the TSV header; preserve values as strings so
    callers decide their own coercions (old behaviour preserved).
  * `read_header()` supports signal builders that need a header + rows stream.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import zipfile
from collections.abc import Iterator


def digest_snapshot(zpath: str) -> dict[str, object]:
    """Data-version stamp for one official archive (sha256 + size + basename).

    This is the evidence-package fingerprint: a reader can verify that the
    signals/report were produced from exactly this input file, not a different
    snapshot. Computed from the file bytes only; no network, no synthesis.
    """
    h = hashlib.sha256()
    with open(zpath, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return {
        "file": os.path.basename(zpath),
        "sha256": h.hexdigest(),
        "size_bytes": os.path.getsize(zpath),
    }


def _open_tsv(zpath: str):
    """Open the first TSV member of a zip archive as a text stream."""
    zf = zipfile.ZipFile(zpath)
    name = zf.namelist()[0]
    fh = zf.open(name)
    return zf, fh, io.TextIOWrapper(fh, encoding="utf-8", errors="replace")


def load_data(zpath: str, delimiter: str = "\t") -> Iterator[dict[str, str]]:
    """Ingest a zipped TSV into dict rows (one dict per official data row)."""
    zf, fh, text = _open_tsv(zpath)
    try:
        with zf, fh, text:
            reader = csv.DictReader(text, delimiter=delimiter)
            yield from reader
    finally:
        text.close()
        fh.close()
        zf.close()


def read_header(zpath: str, delimiter: str = "\t") -> tuple[str, Iterator[list]]:
    """Return (header, rows) for callers that stream positional rows."""
    zf, fh, text = _open_tsv(zpath)

    def gen():
        try:
            with zf, fh, text:
                reader = csv.reader(text, delimiter=delimiter)
                header = next(reader)
                yield header
                yield from reader
        finally:
            text.close()
            fh.close()
            zf.close()

    g = gen()
    header = next(g)
    return header, g


def iter_tsv(zpath: str, delimiter: str = "\t") -> Iterator[tuple[list, list]]:
    """Yield (header, row) for every data row - keeps the signal builders' contract."""
    header, rows = read_header(zpath, delimiter)
    for row in rows:
        yield header, row
