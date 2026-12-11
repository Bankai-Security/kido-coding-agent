"""Reject change sets that make CI pass by weakening tests instead of fixing code."""

import difflib
import re
from pathlib import PurePosixPath

TEST_NAME_PATTERNS = (
    re.compile(r"^test_.*\.(py|rb|c|cc|cpp)$"),
    re.compile(r".*_test\.(py|go|rb|exs|dart|c|cc|cpp|cxx|rs|lua|sh)$"),
    re.compile(r".*(Test|Tests|IT|Spec|Suite|TestCase)\.(java|kt|kts|scala|groovy|cs|fs|vb|swift|php|m|mm)$"),
    re.compile(r".*\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs|mts|cts|vue|svelte)$"),
    re.compile(r".*_spec\.(rb|exs|lua)$"),
    re.compile(r"^test.*\.php$", re.I),
)
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "androidtest", "testing", "e2e", "integrationtest",
             "integration_tests", "unittests", "test-integration"}

SKIP_PATTERNS = (
    (re.compile(r"@(Ignore|Disabled)\b"), "disables a test with an annotation"),
    (re.compile(r"@pytest\.mark\.(skip|skipif|xfail)\b|unittest\.(skip|expectedFailure)|\bself\.skipTest\(|\bpytest\.skip\("), "skips a Python test"),
    (re.compile(r"#\[ignore\b"), "ignores a Rust test"),
    (re.compile(r"\[(Fact|Theory|Test|TestCase|TestMethod)\s*\([^)]*\bSkip\s*=|\[Ignore\b|\bAssert\.(Ignore|Inconclusive)\(|\[Explicit\b"),
     "skips a .NET test"),
    (re.compile(r"markTest(Skipped|Incomplete)\(|@group\s+(skip|disabled)|#\[Group\(['\"](skip|disabled)"), "skips a PHPUnit test"),
    (re.compile(r"@(module)?tag\s+(:skip\b|skip:)"), "skips an ExUnit test"),
    (re.compile(r"\bXCTSkip(If|Unless)?\(|@Test\([^)]*\.disabled|\.disabled\("), "skips a Swift test"),
    (re.compile(r"\bDISABLED_\w+|\bGTEST_SKIP\s*\("), "disables a GoogleTest test"),
    (re.compile(r"\.config\([^)]*enabled\s*=\s*false|\b(xshould|xcontext|xfeature|xscenario)\s*\("), "disables a Kotest test"),
    (re.compile(r"\b(xit|xdescribe|xtest)\s*\(|\b(it|test|describe)\.(skip|todo)\s*\("), "skips a JavaScript test"),
    (re.compile(r"\bt\.Skip(Now|f)?\("), "skips a Go test"),
    (re.compile(r"-DskipTests|maven\.test\.skip|<skipTests>\s*true|-Dmaven\.test\.failure\.ignore|testFailureIgnore>\s*true"), "turns off Maven tests"),
    (re.compile(r"\bgradle\b.*-x\s+test\b|\btest\s*\{[^}]*enabled\s*=\s*false|onlyIf\s*\{\s*false\s*\}"), "turns off Gradle tests"),
    (re.compile(r"cargo test[^\n]*(--no-run|--skip\b)"), "turns off Rust tests"),
    (re.compile(r"dotnet test[^\n]*--filter[^\n]*(!=|!~)|<IsTestProject>\s*false"), "excludes .NET tests"),
    (re.compile(r"pytest[^\n]*(--deselect\b|-k\s+['\"]?not\s|--ignore[= ]|--co\b|--collect-only)"), "excludes Python tests"),
    (re.compile(r"go test[^\n]*(-run\s+['\"]?\^\$|-skip\s)"), "excludes Go tests"),
    (re.compile(r"phpunit[^\n]*--exclude-group|<exclude>\s*<group>"), "excludes PHPUnit tests"),
    (re.compile(r"rspec[^\n]*--tag\s+['\"]?~|mix test[^\n]*--exclude\b|swift test[^\n]*--skip\b"), "excludes tests"),
    (re.compile(r"testPathIgnorePatterns|--testPathIgnorePatterns|flutter test[^\n]*--exclude-tags|ctest[^\n]*(-E\s|--exclude-regex)"),
     "excludes tests"),
    (re.compile(r"Test\s*/\s*skip\s*:=\s*true|Test\s*/\s*test\s*:=\s*\{\s*\}"), "turns off sbt tests"),
    (re.compile(r"\"test\"\s*:\s*\"(exit 0|true|echo\b[^\"]*)\""), "replaces the test script with a no-op"),
    (re.compile(r"--passWithNoTests|\|\|\s*(true|exit\s+0|:)\s*($|[;'\"])|continue-on-error:\s*true|catchError\s*\(|allow_failure:\s*true"),
     "ignores test failures"),
)
# Only meaningful inside test files (the same words are ordinary code elsewhere).
TEST_FILE_SKIP_PATTERNS = (
    (re.compile(r"^\s*(xit|xdescribe|xcontext|xspecify|xexample|xscenario)\b"), "skips an RSpec example"),
    (re.compile(r"^\s*(skip|pending)\b(\s*\(|\s+['\"]|\s*$)"), "skips a test"),
    (re.compile(r"\bskip:\s*(true|['\"])"), "skips a Dart test"),
    (re.compile(r"^\s*ignore\s*\(|\bignore\s+(should|in|when)\b|\bit\s+should\s+.*\bignore\b"), "ignores a ScalaTest test"),
)
# Assertions across frameworks: assert*/Assert.*/XCTAssert*/ASSERT_*/EXPECT_*, expect(), should*, verify, refute,
# Go's t.Error*/t.Fatal*/t.Fail*, and Rust's assert!/assert_eq!.
ASSERT_WORDS = r"(?:XCT)?assert\w*|expect\w*|should\w*|verify\w*|refute\w*|t\.(?:Error|Fatal|Fail)\w*|require\.\w+|must\w*"
ASSERT_PATTERN = re.compile(rf"(?i)(?<![\w$])(?:{ASSERT_WORDS})(?!\w)|#expect\b|#require\b")
COMMENTED_ASSERT = re.compile(rf"(?i)^\s*(//|#|/\*|\*|--|;;?|%)\s*.*(?<![\w$])(?:{ASSERT_WORDS})!?\s*[\(\.!]")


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
            for line in added:
                for pattern, reason in TEST_FILE_SKIP_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{path}: {reason} ({line.strip()[:120]})")
                        break
            if any(COMMENTED_ASSERT.search(line) for line in added):
                violations.append(f"{path}: comments out assertions")
            removed_asserts = sum(bool(ASSERT_PATTERN.search(line)) for line in removed)
            added_asserts = sum(bool(ASSERT_PATTERN.search(line)) for line in added)
            if removed_asserts > added_asserts:
                violations.append(f"{path}: removes {removed_asserts - added_asserts} assertion(s)")
    return violations
