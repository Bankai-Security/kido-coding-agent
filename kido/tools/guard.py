"""Reject change sets that make CI pass by weakening tests instead of fixing code."""

import difflib
import re
from pathlib import PurePosixPath

TEST_NAME_PATTERNS = (
    re.compile(r"^test_.*\.py$"), re.compile(r".*_test\.(py|go)$"),
    re.compile(r".*(Test|Tests|IT)\.(java|kt|scala|cs)$"),
    re.compile(r".*\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)$"),
    re.compile(r".*_spec\.rb$"),
)
TEST_DIRS = {"test", "tests", "__tests__", "spec"}

SKIP_PATTERNS = (
    (re.compile(r"@(Ignore|Disabled)\b"), "disables a test with an annotation"),
    (re.compile(r"@pytest\.mark\.(skip|skipif|xfail)\b|unittest\.skip|\bself\.skipTest\("), "skips a Python test"),
    (re.compile(r"\b(xit|xdescribe|xtest)\s*\(|\b(it|test|describe)\.(skip|todo)\s*\("), "skips a JavaScript test"),
    (re.compile(r"\bt\.Skip(Now|f)?\("), "skips a Go test"),
    (re.compile(r"-DskipTests|maven\.test\.skip|<skipTests>\s*true|-Dmaven\.test\.failure\.ignore|testFailureIgnore>\s*true"), "turns off Maven tests"),
    (re.compile(r"\bgradle\b.*-x\s+test\b|\btest\s*\{\s*enabled\s*=\s*false"), "turns off Gradle tests"),
    (re.compile(r"--passWithNoTests|\|\|\s*true\b|continue-on-error:\s*true|catchError\s*\("), "ignores test failures"),
)
ASSERT_PATTERN = re.compile(r"\b(assert\w*|expect|should|verify)\b")
COMMENTED_ASSERT = re.compile(r"^\s*(//|#|/\*|\*)\s*.*\b(assert\w*|expect)\s*[\(\.]")


def is_test_file(path):
    pure = PurePosixPath(path)
    if any(part.lower() in TEST_DIRS for part in pure.parts[:-1]):
        return True
    return any(pattern.match(pure.name) for pattern in TEST_NAME_PATTERNS)


def _line_changes(before, after):
    added, removed = [], []
    for line in difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(), lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
    return added, removed


def check_test_weakening(changes):
    """Return human-readable violations for a list of ``{path, op, before, after}`` dicts."""
    violations = []
    for change in changes:
        path, before, after = change["path"], change.get("before"), change.get("after")
        test_file = is_test_file(path)
        if test_file and change.get("op") == "delete":
            violations.append(f"{path}: deletes a test file")
            continue
        added, removed = _line_changes(before, after)
        for line in added:
            for pattern, reason in SKIP_PATTERNS:
                if pattern.search(line):
                    violations.append(f"{path}: {reason} ({line.strip()[:120]})")
                    break
        if test_file:
            if any(COMMENTED_ASSERT.search(line) for line in added):
                violations.append(f"{path}: comments out assertions")
            removed_asserts = sum(bool(ASSERT_PATTERN.search(line)) for line in removed)
            added_asserts = sum(bool(ASSERT_PATTERN.search(line)) for line in added)
            if removed_asserts > added_asserts:
                violations.append(f"{path}: removes {removed_asserts - added_asserts} assertion(s)")
    return violations
