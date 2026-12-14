"""Tests for compare_runs.py and redivis/compact_parquet.py.

Run from the repo root: .venv/bin/python -m unittest discover -s pipeline/tests
"""

import os
import sys
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "redivis"))

import compact_parquet  # noqa: E402
import compare_runs  # noqa: E402


def write_part(root, table, idx, rows):
    os.makedirs(os.path.join(root, table), exist_ok=True)
    pq.write_table(pa.table({"id": rows}),
                   os.path.join(root, table, "part-%04d.parquet" % idx))


class CompareRunsTest(unittest.TestCase):
    def test_reports_only_the_parts_that_differ(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = os.path.join(tmp, "old"), os.path.join(tmp, "new")
            for root in (old, new):
                write_part(root, "token", 0, [1, 2, 3])        # identical
            write_part(old, "utterance", 1, [1, 2])
            write_part(new, "utterance", 1, [1, 2, 3])         # grew
            write_part(new, "transcript", 2, [1])              # only in new
            self.assertEqual(compare_runs.compare(old, new),
                             {2: {"utterance": (2, 3)},
                              3: {"transcript": (None, 1)}})


class CompactTest(unittest.TestCase):
    def test_rows_are_kept_and_small_parts_merge_into_one_row_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src"), os.path.join(tmp, "dst")
            for i in range(5):
                write_part(src, "token", i, list(range(i * 10, i * 10 + 10)))
            pq.write_table(pa.table({"id": [1, 2]}),
                           os.path.join(src, "corpus.parquet"))
            os.makedirs(os.path.join(src, "markers"))          # not a table
            self.assertEqual(compact_parquet.compact(src, dst),
                             {"corpus": 2, "token": 50})
            out = os.listdir(os.path.join(dst, "token"))
            self.assertEqual(out, ["part-0.parquet"])
            meta = pq.read_metadata(os.path.join(dst, "token", out[0]))
            self.assertEqual((meta.num_rows, meta.num_row_groups), (50, 1))


if __name__ == "__main__":
    unittest.main()
