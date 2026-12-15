#!/usr/bin/env python
"""classify_invalid: sort the CHAT files that fail `chatter validate` by error type.

Companion to validate_corpus.sh (issue #70). The sweep report only says how
many files in each corpus are invalid; this script says why. For every corpus
in pipeline/validation/report.tsv with invalid > 0 (or for corpus directories
given on the command line) it runs `chatter validate --format json`, keeps the
per-file diagnostics, and writes:

  invalid_files.tsv   one row per invalid file: error count, the distinct
                      error codes, and (with --try-fix) whether chatter's own
                      catalog fixes make the file valid
  invalid_errors.tsv  one row per diagnostic: file, line, column, code,
                      severity, message, and a normalized message template
  invalid_summary.md  markdown tables: files and diagnostics by error code,
                      a per-corpus table (files checked, invalid now, and
                      the error codes with their file counts), code
                      combinations, the most common message templates, and
                      (with --try-fix) the list of catalog-fixable files

--try-fix copies each invalid file to a temporary directory, runs
`chatter fix --apply` on the copy, and re-validates it. Files that become
valid get a unified diff under <out>/fixes/. The mirrored .cha files are
never modified. `chatter fix` needs a newer chatter than the pinned 0.3.6;
when the subcommand is missing the script logs a warning, skips the fix step
and marks every file catalog_fix = "unsupported".

Only the standard library is used, so this runs without the pipeline's
pyarrow/scipy dependencies. Results depend on the chatter version (its rules
changed many times during 2026), so the version is recorded in the summary.

Usage:
  python pipeline/classify_invalid.py --report pipeline/validation/report.tsv \
      --work pipeline/work --out pipeline/validation
  python pipeline/classify_invalid.py --out /tmp/leo pipeline/work/childes/German/Leo
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter, defaultdict

log = logging.getLogger("classify_invalid")

CHATTER_DEFAULT = os.environ.get(
    "CHATTER", os.path.expanduser("~/.local/bin/chatter"))

QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`")
CODEPOINT_RE = re.compile(r"U\+[0-9A-Fa-f]{4,6}")
NUMBER_RE = re.compile(r"\b\d+\b")  # standalone numbers, not "@UTF8"
CHECKS_LINE_RE = re.compile(r"\[\s*([A-Za-z-]+)\s*\]\s+([EW]\d{3})\s+(\S+)")


# ---------------------------------------------------------------------------
# parsing chatter output
# ---------------------------------------------------------------------------

def message_template(message):
    """Collapse the variable parts of a chatter message so that the same
    failure in different places groups together.

    "Unparsable content: 'xx yy'" -> "Unparsable content: '…'"
    "Control character U+0001 ..." -> "Control character U+XXXX ..."
    "... 3 items ... 4 items"      -> "... N items ... N items"
    """
    t = QUOTED_RE.sub("'…'", message or "")
    t = CODEPOINT_RE.sub("U+XXXX", t)
    t = NUMBER_RE.sub("N", t)
    return " ".join(t.split())


def parse_validate_json(text):
    """Parse `chatter validate --format json` output (one JSON object per
    line) into (file_records, summary).

    file_records: list of {"file", "status", "errors": [...]}; summary: the
    "type": "summary" record or None. Lines that are not JSON objects (log
    noise, cache statistics) are ignored.
    """
    files, summary = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        kind = rec.get("type")
        if kind == "file":
            files.append({"file": rec.get("file"),
                          "status": rec.get("status"),
                          "errors": rec.get("errors") or []})
        elif kind == "summary":
            summary = rec
    return files, summary


def parse_checks_list(text):
    """{code: name} from `chatter checks list` text output."""
    names = {}
    for line in text.splitlines():
        m = CHECKS_LINE_RE.search(line)
        if m:
            names[m.group(2)] = m.group(3)
    return names


def read_report(report_tsv):
    """(bank, corpus_path, n_cha, invalid) for every sweep row with
    invalid > 0. Rows with NA counts are returned too (invalid=None) so a
    corpus chatter could not run on is not silently dropped."""
    rows = []
    with open(report_tsv, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            inv = row.get("invalid", "NA")
            if inv == "NA":
                rows.append((row["bank"], row["corpus_path"],
                             int(row["n_cha"]), None))
            elif int(inv) > 0:
                rows.append((row["bank"], row["corpus_path"],
                             int(row["n_cha"]), int(inv)))
    return rows


# ---------------------------------------------------------------------------
# running chatter
# ---------------------------------------------------------------------------

class Chatter:
    def __init__(self, binary=CHATTER_DEFAULT):
        self.binary = binary
        self._supports_fix = None

    def _run(self, *args):
        return subprocess.run([self.binary, *args], capture_output=True,
                              text=True)

    def version(self):
        res = self._run("--version")
        return res.stdout.strip() or res.stderr.strip()

    def supports_fix(self):
        """Whether this chatter has a `fix` subcommand (0.3.6 does not:
        "unrecognized subcommand 'fix'", exit 2). Checked once."""
        if self._supports_fix is None:
            self._supports_fix = self._run("fix", "--help").returncode == 0
        return self._supports_fix

    def code_names(self):
        res = self._run("checks", "list")
        return parse_checks_list(res.stdout) if res.returncode == 0 else {}

    def validate(self, path):
        # exit status 1 just means "some file is invalid"; >1 is a failure
        res = self._run("validate", "--tui-mode", "disable", "--format",
                        "json", path)
        if res.returncode > 1:
            raise RuntimeError("chatter validate failed on %s (exit %d): %s"
                               % (path, res.returncode, res.stderr[:500]))
        return parse_validate_json(res.stdout)

    def try_fix(self, path):
        """Apply chatter's catalog fixes to a temporary copy of path.

        Returns (now_valid, unified_diff, remaining_errors). The original
        file is never written."""
        with tempfile.TemporaryDirectory() as tmp:
            copy = os.path.join(tmp, os.path.basename(path))
            shutil.copyfile(path, copy)
            res = self._run("fix", "--apply", copy)
            if res.returncode > 1:
                raise RuntimeError("chatter fix failed on %s: %s"
                                   % (path, res.stderr[:500]))
            files, _ = self.validate(copy)
            with open(path, encoding="utf-8", errors="replace") as f:
                before = f.readlines()
            with open(copy, encoding="utf-8", errors="replace") as f:
                after = f.readlines()
        diff = "".join(difflib.unified_diff(before, after, path, path + " (fixed)"))
        rec = files[0] if files else {"status": "unknown", "errors": []}
        return rec["status"] == "valid", diff, rec["errors"]


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------

def collect(chatter, targets, try_fix=False, fix_dir=None):
    """Validate each (bank, corpus, corpus_dir) target.

    Returns (file_rows, error_rows, corpus_rows). With try_fix on a chatter
    that has no `fix` subcommand, the fix step is skipped and catalog_fix is
    "unsupported"."""
    file_rows, error_rows, corpus_rows = [], [], []
    fix_supported = try_fix and chatter.supports_fix()
    if try_fix and not fix_supported:
        log.warning("this chatter has no `fix` subcommand (it needs a newer "
                    "chatter than 0.3.6); continuing without --try-fix")
    for bank, corpus, corpus_dir in targets:
        if not os.path.isdir(corpus_dir):
            log.warning("missing corpus directory %s, skipping", corpus_dir)
            corpus_rows.append({"bank": bank, "corpus": corpus,
                                "n_files": 0, "invalid": None,
                                "note": "directory not found"})
            continue
        records, summary = chatter.validate(corpus_dir)
        invalid = [r for r in records if r["status"] != "valid"]
        corpus_rows.append({"bank": bank, "corpus": corpus,
                            "n_files": len(records), "invalid": len(invalid),
                            "note": "" if summary else "no summary record"})
        log.info("%s: %d/%d invalid", "/".join(filter(None, (bank, corpus))),
                 len(invalid), len(records))
        for rec in invalid:
            rel = os.path.relpath(rec["file"], corpus_dir)
            errs = [e for e in rec["errors"]
                    if (e.get("severity") or "Error") == "Error"]
            codes = sorted({e.get("code", "?") for e in errs})
            row = {"bank": bank, "corpus": corpus, "file": rel,
                   "status": rec["status"], "n_errors": len(errs),
                   "codes": ",".join(codes), "catalog_fix": ""}
            if try_fix and not fix_supported:
                row["catalog_fix"] = "unsupported"
            elif try_fix:
                ok, diff, _left = chatter.try_fix(rec["file"])
                row["catalog_fix"] = "valid" if ok else "no"
                if ok and fix_dir:
                    dest = os.path.join(fix_dir, bank, corpus, rel + ".diff")
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with open(dest, "w") as f:
                        f.write(diff)
            file_rows.append(row)
            for e in rec["errors"]:
                error_rows.append({
                    "bank": bank, "corpus": corpus, "file": rel,
                    "line": e.get("line", ""), "column": e.get("column", ""),
                    "code": e.get("code", "?"),
                    "severity": e.get("severity", ""),
                    "template": message_template(e.get("message", "")),
                    "message": " ".join((e.get("message") or "").split()),
                })
    return file_rows, error_rows, corpus_rows


def summarize(file_rows, error_rows):
    """Aggregate counts used by the markdown summary."""
    errors_only = [e for e in error_rows if e["severity"] in ("Error", "")]
    by_code_files = defaultdict(set)
    by_code_n = Counter()
    by_code_corpora = defaultdict(set)
    by_code_example = {}
    for e in errors_only:
        key = (e["bank"], e["corpus"], e["file"])
        by_code_files[e["code"]].add(key)
        by_code_n[e["code"]] += 1
        by_code_corpora[e["code"]].add(e["corpus"])
        by_code_example.setdefault(e["code"], e["template"])
    by_template = Counter((e["code"], e["template"]) for e in errors_only)
    by_template_files = defaultdict(set)
    for e in errors_only:
        by_template_files[(e["code"], e["template"])].add(
            (e["bank"], e["corpus"], e["file"]))
    corpus_code = defaultdict(Counter)  # (bank, corpus) -> code -> n files
    for code, keys in by_code_files.items():
        for bank, corpus, _f in keys:
            corpus_code[(bank, corpus)][code] += 1
    signatures = Counter(r["codes"] for r in file_rows)
    return {
        "codes": sorted(by_code_files, key=lambda c: (-len(by_code_files[c]), c)),
        "code_files": {c: len(v) for c, v in by_code_files.items()},
        "code_n": dict(by_code_n),
        "code_corpora": {c: sorted(v) for c, v in by_code_corpora.items()},
        "code_example": by_code_example,
        "templates": by_template.most_common(),
        "template_files": {k: len(v) for k, v in by_template_files.items()},
        "corpus_code": corpus_code,
        "signatures": signatures.most_common(),
    }


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

def write_tsv(path, rows, fields):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter="\t",
                           extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def render_markdown(file_rows, corpus_rows, summ, version, names,
                    try_fix=False, fix_supported=True):
    out = []
    n_inv = len(file_rows)
    out.append("# Invalid CHAT files by error type\n")
    out.append("chatter: `%s`\n" % version)
    out.append("Invalid files: %d, in corpora: %d. Counts below are files "
               "(a file with several codes counts once per code); "
               "\"diagnostics\" counts every reported error.\n"
               % (n_inv, sum(1 for c in corpus_rows if c["invalid"])))

    out.append("## By error code\n")
    out.append("| code | name | files | diagnostics | corpora | example message |")
    out.append("|---|---|---:|---:|---|---|")
    for c in summ["codes"]:
        out.append("| %s | %s | %d | %d | %s | %s |" % (
            c, names.get(c, ""), summ["code_files"][c], summ["code_n"][c],
            ", ".join(summ["code_corpora"][c]),
            summ["code_example"][c].replace("|", "\\|")))
    out.append("")

    out.append("## By corpus\n")
    out.append("| bank | corpus | files checked | invalid now | codes (files) |")
    out.append("|---|---|---:|---:|---|")
    for c in corpus_rows:
        cc = summ["corpus_code"].get((c["bank"], c["corpus"]), Counter())
        codes = ", ".join("%s (%d)" % (k, v) for k, v in
                          sorted(cc.items(), key=lambda kv: (-kv[1], kv[0])))
        inv = "NA" if c["invalid"] is None else str(c["invalid"])
        out.append("| %s | %s | %d | %s | %s |" % (
            c["bank"], c["corpus"], c["n_files"], inv,
            codes or c.get("note", "")))
    out.append("")

    out.append("## Code combinations\n")
    out.append("| codes in file | files |")
    out.append("|---|---:|")
    for sig, n in summ["signatures"]:
        out.append("| %s | %d |" % (sig, n))
    out.append("")

    out.append("## Most common messages\n")
    out.append("| code | message template | files | diagnostics |")
    out.append("|---|---|---:|---:|")
    for (code, tpl), n in summ["templates"][:30]:
        out.append("| %s | %s | %d | %d |" % (
            code, tpl.replace("|", "\\|"), summ["template_files"][(code, tpl)], n))
    out.append("")

    if try_fix and not fix_supported:
        out.append("## Fixable with `chatter fix`\n")
        out.append("Not tested: this chatter has no `fix` subcommand "
                   "(--try-fix needs a newer chatter).")
        out.append("")
    elif try_fix:
        fixed = [r for r in file_rows if r["catalog_fix"] == "valid"]
        out.append("## Fixable with `chatter fix`\n")
        out.append("%d of %d invalid files become valid after `chatter fix "
                   "--apply` on a copy (diffs under `fixes/`)."
                   % (len(fixed), n_inv))
        out.append("")
        for r in fixed:
            out.append("- %s/%s: %s (%s)" % (r["bank"], r["corpus"],
                                             r["file"], r["codes"]))
        out.append("")
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("corpus_dirs", nargs="*",
                    help="corpus directories (default: every corpus with "
                         "invalid > 0 in --report)")
    ap.add_argument("--report", default="pipeline/validation/report.tsv",
                    help="validation sweep TSV from validate_corpus.sh")
    ap.add_argument("--work", default="pipeline/work",
                    help="work root containing <bank>/<collection>/<corpus>")
    ap.add_argument("--out", default="pipeline/validation",
                    help="output directory")
    ap.add_argument("--chatter", default=CHATTER_DEFAULT,
                    help="path to the chatter binary (or set $CHATTER)")
    ap.add_argument("--try-fix", action="store_true",
                    help="test chatter's catalog fixes on temporary copies")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")

    if not shutil.which(args.chatter) and not os.path.exists(args.chatter):
        ap.error("chatter not found at %s (use --chatter or $CHATTER)"
                 % args.chatter)
    if args.corpus_dirs:
        targets = []
        work = os.path.abspath(args.work)
        for d in args.corpus_dirs:
            d = os.path.normpath(d)
            rel = os.path.relpath(os.path.abspath(d), work)
            if rel.startswith(os.pardir) or os.sep not in rel:
                targets.append(("", d, d))  # not under --work: label by path
            else:
                bank, corpus = rel.split(os.sep, 1)
                targets.append((bank, corpus, d))
    else:
        rows = read_report(args.report)
        targets = [(bank, corpus, os.path.join(args.work, bank, corpus))
                   for bank, corpus, _n, _inv in rows]
        log.info("%d corpora with invalid files in %s", len(targets),
                 args.report)

    os.makedirs(args.out, exist_ok=True)
    chatter = Chatter(args.chatter)
    file_rows, error_rows, corpus_rows = collect(
        chatter, targets, try_fix=args.try_fix,
        fix_dir=os.path.join(args.out, "fixes") if args.try_fix else None)
    write_tsv(os.path.join(args.out, "invalid_files.tsv"), file_rows,
              ["bank", "corpus", "file", "status", "n_errors", "codes",
               "catalog_fix"])
    write_tsv(os.path.join(args.out, "invalid_errors.tsv"), error_rows,
              ["bank", "corpus", "file", "line", "column", "code",
               "severity", "template", "message"])
    summ = summarize(file_rows, error_rows)
    md = render_markdown(file_rows, corpus_rows, summ, chatter.version(),
                         chatter.code_names(), try_fix=args.try_fix,
                         fix_supported=(not args.try_fix
                                        or chatter.supports_fix()))
    with open(os.path.join(args.out, "invalid_summary.md"), "w") as f:
        f.write(md)
    log.info("%d invalid files, %d diagnostics -> %s", len(file_rows),
             len(error_rows), args.out)
    return file_rows, error_rows, corpus_rows


if __name__ == "__main__":
    main()
