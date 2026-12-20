"""A reviewer's findings.json: its schema, its problems and the decide numbering."""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from herdboard import findings

VALID = {
    "version": 1,
    "problems": [
        {"severity": "high", "path": "src/a.py", "line": 42, "problem": "It fails.", "fix": "Check it."},
        {"severity": "low", "path": "src/b.py", "line": None, "problem": "Style.", "fix": "Rename it."},
    ],
    "questions": [{"path": "src/a.py", "line": 7, "concern": "Why?"}],
    "limits": ["The tests could not run."],
}


def changed(**changes):
    value = copy.deepcopy(VALID)
    value.update(changes)
    return value


class ParseTests(unittest.TestCase):
    def problems(self, text):
        with self.assertRaises(findings.FindingsError) as raised:
            findings.parse(text)
        return raised.exception.problems

    def test_a_valid_file_parses(self):
        parsed = findings.parse(json.dumps(VALID))
        self.assertEqual(parsed.confirmed, 2)
        self.assertEqual(len(parsed.questions), 1)
        self.assertEqual(parsed.limits, ("The tests could not run.",))
        self.assertEqual(parsed.to_dict(), VALID)

    def test_empty_lists_mean_no_findings(self):
        parsed = findings.parse(json.dumps(changed(problems=[], questions=[], limits=[])))
        self.assertEqual((parsed.confirmed, len(parsed.questions), parsed.numbered()), (0, 0, []))

    def test_invalid_files_name_their_problem(self):
        problem = VALID["problems"][0]
        question = VALID["questions"][0]
        for text, expected in (
            ("## Confirmed problems\n- a.py:1: bug.\n", "findings.json is not valid JSON"),
            ('{"version": 1, "version": 1, "problems": [], "questions": [], "limits": []}', "duplicate key 'version'"),
            ("[]", "findings.json must be one JSON object"),
            (json.dumps(changed(notes="x")), "unknown key 'notes'"),
            (json.dumps(changed(version=2)), "version must be 1"),
            (json.dumps(changed(version=True)), "version must be 1"),
            (json.dumps({"version": 1, "questions": [], "limits": []}), "problems must be a list"),
            (json.dumps(changed(questions={})), "questions must be a list"),
            (json.dumps(changed(problems=[{**problem, "severity": "critical"}])), "problems[0].severity"),
            (json.dumps(changed(problems=[{**problem, "line": 0}])), "problems[0].line"),
            (json.dumps(changed(problems=[{**problem, "line": "42"}])), "problems[0].line"),
            (json.dumps(changed(problems=[{**problem, "line": True}])), "problems[0].line"),
            (json.dumps(changed(problems=[{**problem, "path": 3}])), "problems[0].path"),
            (json.dumps(changed(problems=[{**problem, "fix": ""}])), "problems[0].fix"),
            (json.dumps(changed(problems=[{**problem, "extra": 1}])), "problems[0] has unknown key 'extra'"),
            (json.dumps(changed(problems=["a.py:1: bug"])), "problems[0] must be a JSON object"),
            (json.dumps(changed(questions=[{k: v for k, v in question.items() if k != "concern"}])), "concern"),
            (json.dumps(changed(limits=[3])), "limits[0] must be text"),
        ):
            with self.subTest(expected=expected):
                found = self.problems(text)
                self.assertTrue(any(expected in entry for entry in found), found)

    def test_deep_nesting_is_a_problem_not_a_crash(self):
        found = self.problems("[" * 100000 + "]" * 100000)
        self.assertTrue(any("not valid JSON" in entry for entry in found), found)
        self.assertTrue(any("nests deeper than" in entry for entry in found), found)

    def test_a_value_that_nests_too_deeply_is_a_problem_not_a_crash(self):
        # The guard, not the decoder, must name the problem: newer Python decodes deep nesting without
        # a RecursionError, and the problem message shows the value.
        deep = "[" * 100000 + "]" * 100000
        text = (
            '{"version": 1, "problems": [{"severity": "high", "path": "src/a.py", "line": '
            + deep
            + ', "problem": "It fails.", "fix": "Check it."}], "questions": [], "limits": []}'
        )
        self.assertTrue(any("nests deeper than" in entry for entry in self.problems(text)))

    def test_an_unknown_key_is_named_with_its_control_characters_escaped(self):
        found = self.problems(json.dumps(changed(**{"a\u0000b\nc": 1})))
        self.assertIn("unknown key 'a\\x00b\\nc'", " ".join(found))
        self.assertFalse(any("\x00" in entry or "\n" in entry for entry in found))

    def test_every_problem_is_reported_at_once(self):
        value = changed(version=2, limits="none")
        self.assertEqual(len(self.problems(json.dumps(value))), 2)

    def test_numbering_is_problems_then_questions(self):
        parsed = findings.parse(json.dumps(VALID))
        self.assertEqual(
            [(number, kind, entry.get("problem") or entry.get("concern")) for number, kind, entry in parsed.numbered()],
            [(1, "problem", "It fails."), (2, "problem", "Style."), (3, "question", "Why?")],
        )


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "findings.json"

    def test_load_reads_a_file_with_a_byte_order_mark(self):
        self.path.write_text("﻿" + json.dumps(VALID), encoding="utf-8")
        self.assertEqual(findings.load(self.path).confirmed, 2)

    def test_problems_of_lists_the_problems_or_none(self):
        self.path.write_text(json.dumps(VALID))
        self.assertEqual(findings.problems_of(self.path), [])
        self.path.write_bytes(b'{"version": 1, "problems": [\xff]}')
        self.assertTrue(findings.problems_of(self.path))
        self.path.unlink()
        self.assertEqual(findings.problems_of(self.path), [f"{self.path} does not exist."])

    def test_a_file_too_large_is_invalid(self):
        self.path.write_text(" " * (findings.MAX_BYTES + 1))
        self.assertIn("larger than", findings.problems_of(self.path)[0])

    def test_a_fifo_or_symlink_is_refused_not_read(self):
        os.mkfifo(self.path)
        with self.assertRaises(findings.FindingsError) as raised:
            findings.load(self.path)
        self.assertIn("not a regular file", str(raised.exception))
        self.assertTrue(any("not a regular file" in problem for problem in findings.problems_of(self.path)))
        self.path.unlink()
        real = self.root / "real.json"
        real.write_text(json.dumps(VALID))
        self.path.symlink_to(real)
        with self.assertRaises(findings.FindingsError) as raised:
            findings.load(self.path)
        self.assertIn("not a regular file", str(raised.exception))
        self.assertTrue(any("not a regular file" in problem for problem in findings.problems_of(self.path)))


if __name__ == "__main__":
    unittest.main()
