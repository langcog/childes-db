#!/usr/bin/env python3
"""Compact a full-run parquet directory (one part per corpus) into a few
large files per table, ready for upload_release.py.

Uploading thousands of per-corpus parts costs seconds of API overhead each.
min_rows_per_group matters: without it write_dataset keeps every small input
batch as its own row group and files exceed parquet's 32,767 row-group limit,
which Redivis rejects.

Usage: python3 redivis/compact_parquet.py pipeline/parquet_2026_2 pipeline/parquet_2026_2_compact
"""

import shutil
import sys
from pathlib import Path

import pyarrow.dataset as pads
import pyarrow.parquet as pq


def compact(src, dst):
    """Returns {table: rows}. Raises if any table's row count changes."""
    src, dst = Path(src), Path(dst)
    rows = {}
    tables = sorted({p.stem if p.is_file() else p.name for p in src.iterdir()
                     if p.suffix == ".parquet" or
                     (p.is_dir() and any(p.glob("*.parquet")))})
    for t in tables:
        out = dst / t
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        single = src / f"{t}.parquet"
        source = pads.dataset(single if single.exists() else src / t,
                              format="parquet")
        pads.write_dataset(
            source, out, format="parquet", max_rows_per_file=15_000_000,
            min_rows_per_group=250_000, max_rows_per_group=500_000,
            basename_template="part-{i}.parquet",
            file_options=pads.ParquetFileFormat().make_write_options(
                compression="zstd"))
        rows[t] = sum(pq.read_metadata(f).num_rows for f in out.glob("*.parquet"))
        if rows[t] != source.count_rows():
            raise RuntimeError(f"{t}: {rows[t]} rows written, "
                               f"{source.count_rows()} in source")
    return rows


if __name__ == "__main__":
    for table, n in compact(sys.argv[1], sys.argv[2]).items():
        print(f"{table}: {n:,} rows")
