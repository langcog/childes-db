"""Tests for the chatter version pin and invalid-file recovery in
pipeline/chatter_parse.py (issue #70).

Run from the repo root with the pipeline environment:
  .venv/bin/python -m unittest discover -s pipeline/tests -v

Most tests use a fake `chatter` script. RealChatterTest runs the real binary
and is skipped unless chatter CHATTER_VERSION is installed.
"""

import json
import os
import stat
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import chatter_parse as cp  # noqa: E402

FAKE_CHATTER = '''#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
VERSION, CODES = %r, %r
if args[0] == "--version":
    print("chatter %%s (build fake)" %% VERSION)
elif args[0] == "validate":
    print(json.dumps({"type": "file", "status": "invalid", "errors": [
        {"code": c, "severity": "Error"} for c in CODES]}))
    sys.exit(1)
elif args[0] == "to-json":
    if "--skip-validation" in args:
        print(json.dumps({"lines": [], "via": "skip-validation"}))
    else:
        sys.stderr.write("validation errors found")
        sys.exit(1)
'''

# a timing bullet with no @Media header: E752 and nothing else
BULLET_NO_MEDIA = (
    "@UTF8\n@Begin\n@Languages:\teng\n@Participants:\tCHI Target_Child\n"
    "@ID:\teng|test|CHI|||||Target_Child|||\n"
    "*CHI:\thello world . \x151000_2000\x15\n@End\n")
UNCLOSED = BULLET_NO_MEDIA.replace("hello world .", "hello [: world .")


class FakeChatterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def fake(self, version=cp.CHATTER_VERSION, codes=("E752",)):
        path = os.path.join(self.tmp.name, "chatter-%d" % len(os.listdir(self.tmp.name)))
        with open(path, "w") as f:
            f.write(FAKE_CHATTER % (version, list(codes)))
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path


class VersionPinTest(FakeChatterCase):
    def test_pinned_version_passes(self):
        cp.check_chatter_version(self.fake())

    def test_other_version_fails_loudly(self):
        with self.assertRaisesRegex(RuntimeError, r"0\.3\.6 required.*0\.39\.0"):
            cp.check_chatter_version(self.fake(version="0.39.0"))


class RecoveryTest(FakeChatterCase):
    def run_chatter(self, codes):
        proc = cp.Processor(None, chatter_bin=self.fake(codes=codes))
        return proc, proc.run_chatter("x.cha")

    def test_file_with_only_recoverable_codes_is_converted(self):
        proc, doc = self.run_chatter(["E752"])
        self.assertEqual(doc["via"], "skip-validation")
        self.assertEqual(proc.stats["recovered_invalid"], 1)
        _, doc = self.run_chatter(["E726", "E727", "E728"])
        self.assertEqual(doc["via"], "skip-validation")

    def test_any_other_code_still_fails(self):
        for codes in (["E316"], ["E752", "E316"], []):
            proc = cp.Processor(None, chatter_bin=self.fake(codes=codes))
            with self.assertRaises(RuntimeError):
                proc.run_chatter("x.cha")
            self.assertEqual(proc.stats["recovered_invalid"], 0)


def real_chatter():
    try:
        cp.check_chatter_version(cp.CHATTER_DEFAULT)
        return cp.CHATTER_DEFAULT
    except (OSError, RuntimeError):
        return None


@unittest.skipUnless(real_chatter(), "chatter %s not installed" % cp.CHATTER_VERSION)
class RealChatterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, text):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_bullets_without_media_header_are_recovered(self):
        path = self.write("bullet.cha", BULLET_NO_MEDIA)
        self.assertEqual(cp.validation_codes(cp.CHATTER_DEFAULT, path), {"E752"})
        proc = cp.Processor(None)
        doc = proc.run_chatter(path)
        self.assertEqual(sum(l.get("line_type") == "utterance"
                             for l in doc["lines"]), 1)
        self.assertEqual(proc.stats["recovered_invalid"], 1)

    def test_structural_error_is_not_recovered(self):
        proc = cp.Processor(None)
        with self.assertRaises(RuntimeError):
            proc.run_chatter(self.write("unclosed.cha", UNCLOSED))


if __name__ == "__main__":
    unittest.main()
