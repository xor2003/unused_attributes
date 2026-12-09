"""Require docstrings on Python modules, classes, and every explicit function."""

import ast
import os
import subprocess
import sys
import tokenize
from collections.abc import Iterator
from pathlib import Path


def python_sources() -> Iterator[Path]:
    """Find tracked and new Python files while honoring Git ignore rules."""
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.py"]
    )
    for filename in sorted(set(paths.split(b"\0")) - {b""}):
        yield Path(os.fsdecode(filename))


def missing_docstrings(path: Path) -> Iterator[str]:
    """Describe definitions without a nonempty docstring."""
    with tokenize.open(path) as source:
        module = ast.parse(source.read(), filename=str(path))
    if not ast.get_docstring(module):
        yield f"{path}:1: module is missing a docstring"
    for definition in ast.walk(module):
        if (isinstance(definition, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and not ast.get_docstring(definition)):
            kind = "class" if isinstance(definition, ast.ClassDef) else "function"
            yield f"{path}:{definition.lineno}: {kind} {definition.name} is missing a docstring"


def main() -> int:
    """Fail the check when any Python definition lacks documentation."""
    violations = [issue for path in python_sources() for issue in missing_docstrings(path)]
    for issue in violations:
        print(issue, file=sys.stderr)
    return int(bool(violations))


if __name__ == "__main__":
    raise SystemExit(main())
