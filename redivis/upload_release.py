#!/usr/bin/env python3
"""Upload a compacted full-run parquet directory to the datapages.childes-db
Redivis dataset as the next version, and optionally release it.

- reads <src>/<table>/part-*.parquet (from compact_parquet.py)
- creates tables that do not exist yet, with descriptions
- synthesizes the admin row (childes-db version + release date)
- skips uploads that already completed, so an interrupted run resumes cheaply
- after release, verifies Redivis row counts against the parquet metadata

Two-phase by design: run without --release to stage the draft, check it, then
run again with --release after sign-off. Releases cannot be undone.

Usage:
  python3 redivis/upload_release.py --version 2026.2 --src pipeline/parquet_2026_2_compact
  python3 redivis/upload_release.py --version 2026.2 --src ... --release --notes-file notes.txt
Reads REDIVIS_API_TOKEN from .secrets.
"""

import argparse
import datetime
import os
import re
import sys
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.dataset as pads
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = None  # set in main() from --src

with open(REPO_ROOT / ".secrets") as f:
    for line in f:
        if "=" in line:
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v)

import redivis  # noqa: E402

TABLES = [
    "collection", "corpus", "participant", "transcript", "utterance",
    "token", "token_morpheme", "token_frequency", "transcript_by_speaker",
    "admin",
]

NEW_TABLE_DESCRIPTIONS = {
    "token_morpheme": (
        "One row per morpheme (new in 2026.1): token_id FK, morpheme_order, "
        "type (stem/clitic), UD lemma, pos, and features (JSON-array string), "
        "with the standard denormalized keys. Populated from Batchalign-era "
        "%mor tiers via the chatter parser."
    ),
}


def table_files(name):
    single = SRC / f"{name}.parquet"
    if single.exists():
        return [single]
    d = SRC / name
    if d.is_dir():
        return sorted(d.glob("part-*.parquet"))
    return []


def make_admin_file(version):
    path = SRC / "admin.parquet"
    schema = pa.schema([
        pa.field("id", pa.int64()), pa.field("date", pa.date32()),
        pa.field("version", pa.string()),
    ])
    pq.write_table(pa.Table.from_pylist(
        [{"id": 1, "date": datetime.date.today(), "version": version}],
        schema=schema), path, compression="zstd")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True,
                    help="childes-db version string, e.g. 2026.2")
    ap.add_argument("--src", required=True,
                    help="compacted parquet directory")
    ap.add_argument("--release", action="store_true")
    ap.add_argument("--notes-file",
                    help="release notes text file (required with --release)")
    args = ap.parse_args()
    if args.release and not args.notes_file:
        ap.error("--release requires --notes-file")

    global SRC
    SRC = Path(args.src)
    make_admin_file(args.version)

    expected = {}
    for t in TABLES:
        files = table_files(t)
        if not files:
            sys.exit(f"no parquet found for table {t}")
        expected[t] = sum(pq.read_metadata(f).num_rows for f in files)
        print(f"{t}: {expected[t]:,} rows in {len(files)} file(s)")

    ds = redivis.organization("datapages").dataset("childes-db")
    ds = ds.create_next_version(if_not_exists=True)

    norm = lambda s: re.sub(r"[^A-Za-z0-9]", "", s)
    for t in TABLES:
        tb = ds.table(t)
        if not tb.exists():
            tb.create(description=NEW_TABLE_DESCRIPTIONS.get(t))
        tb.update(upload_merge_strategy="replace")
        done_uploads = set()
        for u in tb.list_uploads():
            props = getattr(u, "properties", {}) or {}
            if props.get("status") in ("completed", "succeeded"):
                done_uploads.add(norm(props.get("name", "")))
        files = table_files(t)
        print(f"uploading {t}: {expected[t]:,} rows, {len(files)} file(s) "
              f"({len(done_uploads)} already up)")
        for p in files:
            upload_name = f"{t}-{p.name}"
            if norm(upload_name) in done_uploads:
                continue
            for attempt in range(4):
                try:
                    tb.upload(upload_name).create(
                        content=str(p), type="parquet",
                        replace_on_conflict=True)
                    break
                except Exception as e:
                    if attempt == 3:
                        raise
                    print(f"  {upload_name}: {type(e).__name__}, retry in "
                          f"{60 * (attempt + 1)}s", flush=True)
                    time.sleep(60 * (attempt + 1))

    if not args.release:
        print("uploaded to draft next version (NOT released)")
        return
    print("releasing...")
    ds.release(release_notes=Path(args.notes_file).read_text().strip())
    released = redivis.organization("datapages").dataset("childes-db")
    print(f"released as "
          f"{released.get().properties.get('version', {}).get('tag')}")
    for t, n in expected.items():
        got = int(released.table(t).get().properties.get("numRows", -1))
        print(f"  {t}: expected {n:,}, redivis has {got:,} "
              f"[{'OK' if got == n else 'MISMATCH'}]")


if __name__ == "__main__":
    main()
