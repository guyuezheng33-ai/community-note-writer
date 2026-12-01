"""Independent acceptance for the offline ingestion layer.

Builds a tiny real `.zip`+TSV fixture at runtime (standard library only),
then checks the three public entry points agree on the same rows. No network,
no synthetic competition data - the fixture only tests the reader mechanics.
"""
import csv
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from offline.ingest import iter_tsv, load_data, read_header

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def make_fixture(path):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter="\t")
    w.writerow(["id", "text"])
    w.writerow(["p1", "hello world"])
    w.writerow(["p2", "a,b\tc"])
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("data.tsv", buf.getvalue())


def main():
    print("=== 离线入库独立验收 ===")
    with tempfile.TemporaryDirectory() as d:
        zp = os.path.join(d, "sample.zip")
        make_fixture(zp)

        rows = list(load_data(zp))
        check("load_data row count", len(rows) == 2)
        check("load_data header keys", list(rows[0].keys()) == ["id", "text"])
        check("load_data first values", rows[0] == {"id": "p1", "text": "hello world"})
        check("load_data quoted field", rows[1]["text"] == "a,b\tc")

        header, it = read_header(zp)
        pairs = [(header, r) for r in it]
        check("read_header header", header == ["id", "text"])
        check("read_header rows", next(p[1] for p in pairs) == ["p1", "hello world"])

        tri = list(iter_tsv(zp))
        check("iter_tsv contract (header,row)", all(len(x) == 2 for x in tri))
        check("iter_tsv agrees with load_data",
              [r["id"] for r in rows] == [r[1][0] for r in tri])

        empty = os.path.join(d, "empty.zip")
        with zipfile.ZipFile(empty, "w") as zf:
            zf.writestr("d.tsv", "id\ttext\n")
        check("empty data yields no rows", list(load_data(empty)) == [])

    print(f"\n总计 {PASS} PASS / {FAIL} FAIL")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
