"""Tests for pipeline/classify_invalid.py.

Run from the repo root:
  python -m unittest discover -s pipeline/tests -v

The parsing/aggregation tests need only the standard library. The tests in
ChatterIntegrationTest run the real `chatter` binary on three tiny
hand-written fixtures and are skipped when chatter is not installed (set
$CHATTER to its path if it is not at ~/.local/bin/chatter). The --try-fix
end-to-end test is also skipped when chatter has no `fix` subcommand (0.3.6).
"""

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import classify_invalid as ci  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")
WORK = os.path.join(FIXTURES, "work")
MINI = os.path.join(WORK, "childes", "Test", "Mini")

VALIDATE_OUTPUT = "\n".join([
    "Cache hits: 0",  # non-JSON noise must be ignored
    '{"type":"file","status":"valid","file":"/c/a.cha","cache_hit":false}',
    '{"type":"file","status":"invalid","file":"/c/b.cha","error_count":2,'
    '"errors":[{"code":"E316","severity":"Error","message":"Unparsable '
    'content: \'[: world\'","line":6,"column":12},{"code":"E258",'
    '"severity":"Error","message":"Consecutive commas in utterance",'
    '"line":7,"column":15}]}',
    '{"type":"file","status":"invalid","file":"/c/c.cha","error_count":1,'
    '"errors":[{"code":"E316","severity":"Error","message":"Unparsable '
    'content: \'xx\'","line":9,"column":1}]}',
    '{"type":"summary","outcome":"complete","total_files":3,"valid":1,'
    '"invalid":2}',
    "{not json",
])


class MessageTemplateTest(unittest.TestCase):
    def test_quoted_content_is_collapsed(self):
        self.assertEqual(ci.message_template("Unparsable content: '[: world'"),
                         "Unparsable content: '…'")
        self.assertEqual(ci.message_template("Unparsable content: 'xx'"),
                         ci.message_template("Unparsable content: '[: y'"))

    def test_numbers_and_codepoints(self):
        self.assertEqual(
            ci.message_template("Control character U+0001 at 3 of 12"),
            "Control character U+XXXX at N of N")
        # digits inside a word are content, not a count
        self.assertEqual(ci.message_template("Missing @UTF8 header on line 3"),
                         "Missing @UTF8 header on line N")

    def test_whitespace_and_none(self):
        self.assertEqual(ci.message_template("  a \n b "), "a b")
        self.assertEqual(ci.message_template(None), "")


class ParseTest(unittest.TestCase):
    def test_parse_validate_json(self):
        files, summary = ci.parse_validate_json(VALIDATE_OUTPUT)
        self.assertEqual([f["status"] for f in files],
                         ["valid", "invalid", "invalid"])
        self.assertEqual(len(files[1]["errors"]), 2)
        self.assertEqual(files[0]["errors"], [])
        self.assertEqual(summary["invalid"], 2)

    def test_parse_checks_list(self):
        text = ("Validation checks (Active / Opt-in / Planned):\n\n"
                "  [Active]   E258  ConsecutiveCommas  (Active)\n"
                "  [Planned]  E003  EmptyString  (Planned)\n")
        self.assertEqual(ci.parse_checks_list(text),
                         {"E258": "ConsecutiveCommas", "E003": "EmptyString"})

    def test_read_report_keeps_invalid_and_na_rows(self):
        rows = ci.read_report(os.path.join(FIXTURES, "report.tsv"))
        self.assertEqual(rows, [("childes", "Test/Mini", 3, 2),
                                ("phon", "Test/Broken", 4, None)])


class FakeChatter:
    """Stands in for ci.Chatter with canned validate output."""

    def __init__(self, text, fix=False):
        self.text = text
        self.fix = fix

    def supports_fix(self):
        return self.fix

    def try_fix(self, path):
        raise AssertionError("try_fix called on a chatter without fix")

    def validate(self, path):
        files, summary = ci.parse_validate_json(self.text)
        for f in files:
            f["file"] = os.path.join(path, os.path.basename(f["file"]))
        return files, summary


class AggregateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_collect_and_summarize(self):
        files, errors, corpora = ci.collect(
            FakeChatter(VALIDATE_OUTPUT),
            [("childes", "X/Y", self.tmp),
             ("phon", "X/Missing", os.path.join(self.tmp, "nope"))])
        self.assertEqual([f["file"] for f in files], ["b.cha", "c.cha"])
        self.assertEqual(files[0]["codes"], "E258,E316")
        self.assertEqual(files[0]["n_errors"], 2)
        self.assertEqual(len(errors), 3)
        self.assertEqual(corpora[0]["invalid"], 2)
        self.assertEqual(corpora[0]["n_files"], 3)
        self.assertIsNone(corpora[1]["invalid"])  # missing dir is reported

        summ = ci.summarize(files, errors)
        self.assertEqual(summ["codes"], ["E316", "E258"])  # by files desc
        self.assertEqual(summ["code_files"], {"E316": 2, "E258": 1})
        self.assertEqual(summ["code_n"], {"E316": 2, "E258": 1})
        # both E316 messages collapse into one template
        self.assertEqual(summ["templates"][0],
                         (("E316", "Unparsable content: '…'"), 2))
        self.assertEqual(summ["corpus_code"][("childes", "X/Y")],
                         {"E316": 2, "E258": 1})

        md = ci.render_markdown(files, corpora, summ, "chatter 0.0",
                                {"E316": "UnparsableContent"})
        self.assertIn("| E316 | UnparsableContent | 2 | 2 | X/Y |", md)
        self.assertIn("| childes | X/Y | 3 | 2 | E316 (2), E258 (1) |", md)
        self.assertIn("| phon | X/Missing | 0 | NA | directory not found |",
                      md)
        self.assertIn("| E258,E316 | 1 |", md)

    def test_try_fix_without_fix_subcommand(self):
        # chatter 0.3.6 has no `fix`: warn once, skip the step, keep going
        with self.assertLogs("classify_invalid", "WARNING") as logs:
            files, errors, corpora = ci.collect(
                FakeChatter(VALIDATE_OUTPUT), [("childes", "X/Y", self.tmp)],
                try_fix=True, fix_dir=os.path.join(self.tmp, "fixes"))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual([f["catalog_fix"] for f in files],
                         ["unsupported", "unsupported"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "fixes")))
        md = ci.render_markdown(files, corpora, ci.summarize(files, errors),
                                "chatter 0.3.6", {}, try_fix=True,
                                fix_supported=False)
        self.assertIn("Not tested: this chatter has no `fix` subcommand", md)


def _read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def find_chatter():
    path = ci.CHATTER_DEFAULT
    return path if (shutil.which(path) or os.path.exists(path)) else None


CHATTER = find_chatter()


@unittest.skipUnless(CHATTER, "chatter binary not found")
class ChatterIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.out)

    @unittest.skipUnless(CHATTER and ci.Chatter(CHATTER).supports_fix(),
                         "chatter has no `fix` subcommand (0.3.6)")
    def test_end_to_end_with_try_fix(self):
        before = {f: _read(os.path.join(MINI, f), "rb")
                  for f in os.listdir(MINI)}
        files, errors, corpora = ci.main([
            "--report", os.path.join(FIXTURES, "report.tsv"),
            "--work", WORK, "--out", self.out, "--try-fix"])
        by_file = {f["file"]: f for f in files}
        self.assertEqual(sorted(by_file), ["commas.cha", "unclosed.cha"])
        self.assertEqual(by_file["commas.cha"]["codes"], "E258")
        self.assertEqual(by_file["commas.cha"]["catalog_fix"], "valid")
        self.assertEqual(by_file["unclosed.cha"]["catalog_fix"], "no")
        self.assertEqual(corpora[0]["invalid"], 2)
        # fixtures are never modified; the fix is written as a diff
        after = {f: _read(os.path.join(MINI, f), "rb")
                 for f in os.listdir(MINI)}
        self.assertEqual(before, after)
        diff = _read(os.path.join(self.out, "fixes", "childes", "Test",
                                  "Mini", "commas.cha.diff"))
        self.assertIn("-*CHI:\thello , , world .", diff)
        for name in ("invalid_files.tsv", "invalid_errors.tsv",
                     "invalid_summary.md"):
            self.assertTrue(os.path.exists(os.path.join(self.out, name)))
        md = _read(os.path.join(self.out, "invalid_summary.md"))
        self.assertIn("1 of 2 invalid files become valid", md)

    def test_corpus_dir_argument(self):
        files, _e, corpora = ci.main(["--work", WORK, "--out", self.out,
                                      MINI])
        self.assertEqual(corpora[0]["bank"], "childes")
        self.assertEqual(corpora[0]["corpus"], os.path.join("Test", "Mini"))
        self.assertEqual(len(files), 2)


if __name__ == "__main__":
    unittest.main()
