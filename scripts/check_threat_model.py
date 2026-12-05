"""Fail if docs/threat-model.md names a test that does not exist, or leaves a row without a
property.

Looks for `tests/...py::test_name` (a function) and bare `tests/...` or `ui/tests/...` paths
(a file). Since M35 it also checks the "Three properties" table: every threat row (`| T<n> |`)
is under at least one property, and the table names no row that doesn't exist. Run by
`make check-docs` and in CI so the threat model cannot drift from the tests.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "threat-model.md"
REF = re.compile(r"`((?:ui/)?tests/[\w/.\-]+?)(?:::(\w+))?`")
ROW = re.compile(r"^\| (T\d+) \|", re.M)
PROPERTY = re.compile(r"^\| ([AIC]) \| ([^|]*) \|$", re.M)
PROPERTIES = "## Three properties"


def reference_problems(text: str, root: Path = ROOT) -> tuple[int, list[str]]:
    problems: list[str] = []
    refs = REF.findall(text)
    for path, function in refs:
        file = root / path
        if not file.is_file():
            problems.append(f"missing file: {path}")
        elif function and not re.search(rf"^(?:async )?def {function}\b", file.read_text(), re.M):
            problems.append(f"missing test: {path}::{function}")
    return len(refs), problems


def property_problems(text: str) -> list[str]:
    if PROPERTIES not in text:
        return ["no 'Three properties' section"]
    start = text.index(PROPERTIES)
    end = text.find("\n## ", start + 1)
    section = text[start : end if end != -1 else None]
    tagged: dict[str, set[str]] = {}
    for prop, listed in PROPERTY.findall(section):
        for row in re.findall(r"T\d+", listed):
            tagged.setdefault(row, set()).add(prop)
    rows = set(ROW.findall(text))
    problems = [f"row without a property: {r}" for r in rows - tagged.keys()]
    problems += [f"property table names a missing row: {r}" for r in tagged.keys() - rows]
    return sorted(problems)


def main() -> int:
    text = DOC.read_text(encoding="utf-8")
    count, problems = reference_problems(text)
    problems += property_problems(text)
    for problem in sorted(set(problems)):
        print(problem, file=sys.stderr)
    print(f"checked {count} references, {len(set(problems))} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
