"""A reviewer's findings: the `findings.json` that a card review or a factory lens writes.

The file has three lists. `problems` are confirmed problems, `questions` are concerns that the reviewer
cannot prove, and `limits` say what the reviewer could not check. Empty lists mean no findings.

    {
      "version": 1,
      "problems": [{"severity": "high", "path": "src/x.py", "line": 42, "problem": "...", "fix": "..."}],
      "questions": [{"path": "src/x.py", "line": 42, "concern": "..."}],
      "limits": ["What the reviewer could not check, and why."]
    }

`herdboard decide` numbers the findings: the problems are 1 to P in file order, then the questions are
P+1 to P+Q. Limits have no number.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .files import open_regular
from .verification import load_json

NAME = "findings.json"
VERSION = 1
SEVERITIES = ("high", "medium", "low")
# A reviewer writes text, not a log: a file larger than this is not a findings file.
MAX_BYTES = 1024 * 1024
KEYS = ("version", "problems", "questions", "limits")
PROBLEM_KEYS = ("severity", "path", "line", "problem", "fix")
QUESTION_KEYS = ("path", "line", "concern")
NUMBERING = (
    "The findings are numbered: the problems are 1 to P in file order, "
    "then the questions continue from P+1. Limits have no number."
)
# The format, as the review requests show it.
EXAMPLE = """    {
      "version": 1,
      "problems": [
        {
          "severity": "high",
          "path": "src/app.py",
          "line": 42,
          "problem": "What fails, and the code path or observable failure that shows it.",
          "fix": "The suggested fix."
        }
      ],
      "questions": [
        {"path": "src/app.py", "line": 7, "concern": "A concern that you cannot prove."}
      ],
      "limits": ["What you could not check, and why."]
    }"""
RULES = """- `severity` is high, medium or low.
- `line` is a line number from 1, or null for a point about the whole file.
- `path` is the file's path in the repository, or the attachment's path.
- Use no other keys. Write `[]` for an empty list. With no findings, the three lists are empty."""


class FindingsError(ValueError):
    """An invalid findings file. `problems` lists every problem, so one repair can fix them all."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Findings:
    problems: tuple[dict, ...]
    questions: tuple[dict, ...]
    limits: tuple[str, ...]

    @property
    def confirmed(self) -> int:
        return len(self.problems)

    def numbered(self) -> list[tuple[int, str, dict]]:
        """The findings with the numbers of `herdboard decide`: (number, "problem" or "question", entry)."""
        entries = [("problem", entry) for entry in self.problems] + [("question", entry) for entry in self.questions]
        return [(number, kind, entry) for number, (kind, entry) in enumerate(entries, start=1)]

    def to_dict(self) -> dict:
        return {
            "version": VERSION,
            "problems": [dict(entry) for entry in self.problems],
            "questions": [dict(entry) for entry in self.questions],
            "limits": list(self.limits),
        }


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _entries(value, name: str, keys: tuple[str, ...], problems: list[str]) -> list[dict]:
    if not isinstance(value, list):
        problems.append(f"{name} must be a list.")
        return []
    entries = []
    for index, entry in enumerate(value):
        where = f"{name}[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be a JSON object.")
            continue
        found = len(problems)
        problems += [f"{where} has unknown key {key!r}." for key in entry if key not in keys]
        problems += [f"{where}.{key} is missing." for key in keys if key not in entry]
        if "severity" in keys and "severity" in entry and entry["severity"] not in SEVERITIES:
            problems.append(f"{where}.severity must be high, medium or low, not {entry['severity']!r}.")
        if "path" in entry and not _text(entry["path"]):
            problems.append(f"{where}.path must be text.")
        line = entry.get("line")
        if "line" in entry and line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            problems.append(f"{where}.line must be a line number from 1, or null, not {line!r}.")
        for key in ("problem", "fix", "concern"):
            if key in keys and key in entry and not _text(entry[key]):
                problems.append(f"{where}.{key} must be text.")
        if len(problems) == found:
            entries.append(entry)
    return entries


def parse(text: str) -> Findings:
    """The findings in `text`. Raises FindingsError with every problem."""
    try:
        value = load_json(text)
    except (ValueError, RecursionError) as error:
        # `load_json` refuses deep nesting before the decoder sees it: no RecursionError reaches here. A
        # decoder that still recurses makes the file invalid too.
        raise FindingsError([f"{NAME} is not valid JSON: {error}."]) from None
    if not isinstance(value, dict):
        raise FindingsError([f"{NAME} must be one JSON object."])
    problems = [f"{NAME} has unknown key {key!r}." for key in value if key not in KEYS]
    version = value.get("version")
    if isinstance(version, bool) or version != VERSION:
        problems.append(f"{NAME} version must be {VERSION}, not {version!r}.")
    found = _entries(value.get("problems"), "problems", PROBLEM_KEYS, problems)
    asked = _entries(value.get("questions"), "questions", QUESTION_KEYS, problems)
    limits = value.get("limits")
    if not isinstance(limits, list):
        problems.append("limits must be a list.")
        limits = []
    problems += [f"limits[{index}] must be text." for index, entry in enumerate(limits) if not _text(entry)]
    if problems:
        raise FindingsError(problems)
    return Findings(tuple(found), tuple(asked), tuple(limits))


def load(path: Path) -> Findings:
    """The findings in the file at `path`. Raises FindingsError for a missing, large or invalid file."""
    try:
        with open_regular(path) as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError as error:
        raise FindingsError([f"{path} cannot be read: {error}."]) from None
    if len(data) > MAX_BYTES:
        raise FindingsError([f"{path} is larger than {MAX_BYTES // 1024} KB."])
    try:
        # utf-8-sig drops a byte order mark, which an editor that writes "UTF-8 with BOM" puts first.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise FindingsError([f"{NAME} is not UTF-8: {error}."]) from None
    return parse(text)


def problems_of(path: Path) -> list[str]:
    """The problems of the findings file at `path`; empty for a valid file."""
    if not path.exists():
        return [f"{path} does not exist."]
    try:
        load(path)
    except FindingsError as error:
        return error.problems
    return []
