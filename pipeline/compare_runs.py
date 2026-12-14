#!/usr/bin/env python
"""compare_runs: per-corpus diff of two full-run parquet directories.

A point release should change only the corpora it means to change. For every
corpus part in every per-corpus table this reports whether the two runs are
identical (same bytes, or failing that the same rows) and, where they differ,
the row counts on each side.

Usage:
  python pipeline/compare_runs.py pipeline/parquet_full pipeline/parquet_2026_2
Exit status 0; the caller decides which differences are expected.
"""

import hashlib
import os
import sys
from collections import defaultdict

import pyarrow.parquet as pq

from chatter_parse import PER_CORPUS_TABLES


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.digest()


def compare(old_dir, new_dir):
    """{corpus_id: {table: (old_rows, new_rows)}} for every part that differs."""
    diffs = defaultdict(dict)
    for table in PER_CORPUS_TABLES:
        parts = set()
        for d in (old_dir, new_dir):
            tdir = os.path.join(d, table)
            if os.path.isdir(tdir):
                parts.update(f for f in os.listdir(tdir) if f.endswith(".parquet"))
        for part in sorted(parts):
            a, b = (os.path.join(d, table, part) for d in (old_dir, new_dir))
            corpus_id = int(part.split("-")[1].split(".")[0]) + 1
            if not (os.path.exists(a) and os.path.exists(b)):
                diffs[corpus_id][table] = tuple(
                    pq.read_metadata(p).num_rows if os.path.exists(p) else None
                    for p in (a, b))
            elif _sha(a) != _sha(b):
                ta, tb = pq.read_table(a), pq.read_table(b)
                if not ta.equals(tb):
                    diffs[corpus_id][table] = (ta.num_rows, tb.num_rows)
    return dict(diffs)


def main(old_dir, new_dir):
    corpora = {r["id"]: "%s/%s (%s)" % (r["collection_name"], r["name"],
                                        r["data_source"])
               for r in pq.read_table(os.path.join(new_dir, "corpus.parquet")).to_pylist()}
    diffs = compare(old_dir, new_dir)
    print("corpora: %d | identical in every table: %d | differing: %d"
          % (len(corpora), len(corpora) - len(diffs), len(diffs)))
    for cid in sorted(diffs):
        print("%s" % corpora.get(cid, "corpus %d" % cid))
        for table, (n_old, n_new) in sorted(diffs[cid].items()):
            print("    %-22s %s -> %s" % (table, n_old, n_new))
    return diffs


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
