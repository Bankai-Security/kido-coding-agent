"""Turn CI and build logs into a short list of actionable errors.

Logs are untrusted text: this only extracts locations and messages, and every
field is length-capped before it reaches the model.
"""

import re
import xml.etree.ElementTree as ElementTree
from pathlib import PurePosixPath

from kido.tools.base import BaseTool

MAX_ERRORS = 25
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TIMESTAMP = re.compile(r"^\[?\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?\]?\s*")


def _clean(text):
    lines = []
    for raw in ANSI.sub("", text or "").splitlines():
        lines.append(TIMESTAMP.sub("", raw).rstrip())
    return lines


CI_PREFIXES = (re.compile(r"^.*?/workspace/[^/]+/"),            # Jenkins: /var/jenkins/workspace/<job>/
               re.compile(r"^/home/runner/work/[^/]+/[^/]+/"),  # GitHub Actions
               re.compile(r"^/github/workspace/"),
               re.compile(r"^/builds/[^/]+/[^/]+/"),            # GitLab
               re.compile(r"^/(?:workspace|code|usr/src/app|opt/app)/"))
SOURCE_ROOTS = ("/src/", "/test/", "/tests/", "/spec/", "/lib/", "/app/", "/Sources/", "/Tests/", "/pkg/", "/cmd/",
                "/internal/", "/main/")


def _short_path(path):
    """Workspace-relative guess. Relative paths are kept; absolute ones lose their CI workspace prefix.
    ``resolve_paths`` then maps the guess onto a real workspace file when the file list is known."""
    path = path.replace("\\", "/")
    if path.startswith("file://"):
        path = path[7:]
    if path.startswith("./"):
        return path[2:]
    if not re.match(r"^(/|[A-Za-z]:/)", path):
        return path
    for prefix in CI_PREFIXES:
        match = prefix.match(path)
        if match:
            return path[match.end():]
    for marker in SOURCE_ROOTS:
        position = path.find(marker)
        if position > 0:
            return path[position + 1:]
    return path.lstrip("/")


def resolve_paths(errors, known_paths):
    """Replace guessed paths with real workspace paths by longest matching path suffix."""
    if not known_paths:
        return errors
    by_name = {}
    for known in known_paths:
        by_name.setdefault(known.rsplit("/", 1)[-1], []).append(known)
    for error in errors:
        guess = error.get("file")
        if not guess or guess in by_name.get(guess.rsplit("/", 1)[-1], []):
            continue
        candidates = [k for k in by_name.get(guess.rsplit("/", 1)[-1], [])
                      if guess.endswith("/" + k) or k.endswith("/" + guess)]
        if len(candidates) == 1:
            error["file"] = candidates[0]
        elif candidates:
            # Prefer the candidate that shares the most trailing path segments with the guess.
            def shared(candidate):
                a, b = guess.split("/")[::-1], candidate.split("/")[::-1]
                return next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            best = sorted(candidates, key=shared, reverse=True)
            if shared(best[0]) > shared(best[1]):
                error["file"] = best[0]
    return errors


def detect_tool(lines):
    joined = "\n".join(lines[:4000])
    for tool, pattern in (("maven", r"\[INFO\] (BUILD|Building|---)|\[ERROR\] Failed to execute goal|maven"),
                          ("cargo", r"^\s*Compiling \S+ v\d|error\[E\d{4}\]|^test result: |^running \d+ tests?$"),
                          ("dotnet", r"error (CS|NU|MSB|FS)\d+|Microsoft \(R\) Build Engine|^\s*Failed!\s+- Failed:|Test Run Failed|dotnet "),
                          ("sbt", r"^\[(info|error)\] .*(sbt|scala|Compiling \d+ Scala)|\*\*\* FAILED \*\*\*"),
                          ("gradle", r"> Task :|BUILD FAILED|FAILURE: Build failed"),
                          ("pytest", r"=+ (FAILURES|short test summary|\d+ (failed|passed))|^FAILED .*::"),
                          ("jest", r"FAIL .*\.(test|spec)\.|Tests:\s+\d+ failed|● "),
                          ("npm", r"npm ERR!|npm error"),
                          ("tsc", r"error TS\d+"),
                          ("go", r"^--- FAIL|^FAIL\s+\S+|go: "),
                          ("eslint", r"✖ \d+ problems?|> eslint|^\s+\d+:\d+\s+error\s"),
                          ("python-lint", r"^\S+\.pyi?:\d+(:\d+)?: (error|[A-Z]{1,3}\d{3})|^Found \d+ errors? in \d+ files?|\b(ruff|mypy|flake8|pylint)\b"),
                          ("docker", r"failed to solve|^#\d+ \[|docker (build|buildx)|^Step \d+/\d+ :"),
                          ("rspec", r"^rspec \./|^Finished in .* seconds|Minitest|\.rb:\d+:in [`']|Bundler|bundle (install|exec)"),
                          ("phpunit", r"PHPUnit \d|phpunit|PHP (Fatal|Parse) error|^composer |Your requirements could not be resolved"),
                          ("dart", r"\.dart:\d+:\d+: Error|flutter (test|build)|dart (test|analyze)|Some tests failed\."),
                          ("elixir", r"\(CompileError\)|ExUnit|mix (test|compile)|\.exs?:\d+"),
                          ("swift", r"swift (build|test)|\.swift:\d+:\d+: error|Test Case '-\["),
                          ("cmake", r"CMake Error|^-- (Configuring|Build files)|ninja: build stopped|make(\[\d+\])?: \*\*\*"),
                          ("gcc", r"\.(c|cc|cpp|cxx|h|hpp):\d+:\d+: (fatal )?error:|undefined reference to|collect2: error")):
        if re.search(pattern, joined, re.M):
            return tool
    return "unknown"


def _add(errors, seen, **entry):
    key = (entry.get("kind"), entry.get("file"), entry.get("line"), entry.get("test"), (entry.get("message") or "")[:80])
    if key in seen or len(errors) >= MAX_ERRORS:
        return
    seen.add(key)
    entry["message"] = (entry.get("message") or "").strip()[:300]
    errors.append({k: v for k, v in entry.items() if v not in (None, "")})


def analyze_build_log(text):
    lines = _clean(text)
    tool = detect_tool(lines)
    errors, seen = [], set()
    pending_rust, lint_file = None, None
    for index, line in enumerate(lines):
        # javac / kotlinc via Maven or Gradle: [ERROR] /path/X.java:[12,5] message   |   X.kt:12:5 message
        m = (re.search(r"(?:\[ERROR\]|\[error\]|e:)\s+(?:file://)?(\S+\.(?:java|kt|scala|groovy)):\[?(\d+)[,:](\d+)\]?:?\s*(.*)", line)
             # older kotlinc: e: /path/App.kt: (12, 5): message
             or re.search(r"e:\s+(?:file://)?(\S+\.kts?): \((\d+), (\d+)\): (.*)", line))
        if m:
            detail = next((l.strip() for l in lines[index + 1:index + 3] if l.strip().startswith(("symbol:", "location:"))), "")
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)),
                 message=f"{m.group(4)} ({detail})" if detail else m.group(4))
            continue
        m = re.search(r"^(\S+\.java):(\d+): error: (.*)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=m.group(3))
            continue
        # TypeScript
        m = re.search(r"(\S+\.tsx?)\((\d+),(\d+)\): error (TS\d+: .*)", line) or re.search(r"(\S+\.tsx?):(\d+):(\d+) - error (TS\d+: .*)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=m.group(4))
            continue
        # Maven surefire summary: [ERROR]   ClassTest.method:42 expected:<1> but was:<2>
        m = re.search(r"\[ERROR\]\s+(?:Tests run:.*<<< (?:FAILURE|ERROR)!\s*)?([\w.$]+)\.(\w+):(\d+)\s+(.*)", line)
        if m and not line.strip().endswith("Time elapsed"):
            _add(errors, seen, kind="test", test=f"{m.group(1)}.{m.group(2)}", line=int(m.group(3)), message=m.group(4))
            continue
        m = re.search(r"Tests run:.*<<< (FAILURE|ERROR)!.*-- in ([\w.$]+)|Tests run:.*<<< (FAILURE|ERROR)! - in ([\w.$]+)", line)
        if m:
            _add(errors, seen, kind="test", test=m.group(2) or m.group(4), message="test class failed")
            continue
        # Maven dependency / plugin problems
        m = re.search(r"Could not (?:resolve dependencies|find artifact|transfer artifact) (.*)", line)
        if m:
            _add(errors, seen, kind="dependency", message=m.group(0))
            continue
        m = re.search(r"\[ERROR\] Failed to execute goal ([\w.:-]+)(?: \([^)]*\))?(?: on project [\w.-]+)?: (.*)", line)
        if m:
            _add(errors, seen, kind="plugin", message=f"{m.group(1)}: {m.group(2)}")
            continue
        # Gradle task failures
        m = re.search(r"Execution failed for task '([^']+)'", line)
        if m:
            detail = next((l.strip() for l in lines[index + 1:index + 4] if l.strip().startswith(">")), "")
            _add(errors, seen, kind="plugin", message=f"{m.group(1)} {detail}".strip())
            continue
        m = re.search(r"^([\w.$]+) > (\w.*) FAILED$", line.strip())
        if m:
            _add(errors, seen, kind="test", test=f"{m.group(1)}.{m.group(2)}", message="FAILED")
            continue
        # pytest
        m = re.search(r"^FAILED ([^\s:]+\.py)::(\S+)(?: - (.*))?", line.strip())
        if m:
            _add(errors, seen, kind="test", file=m.group(1), test=m.group(2), message=m.group(3) or "FAILED")
            continue
        m = re.search(r"^([^\s:]+\.py):(\d+): (\w*Error.*)", line.strip())
        if m:
            _add(errors, seen, kind="test", file=m.group(1), line=int(m.group(2)), message=m.group(3))
            continue
        m = re.search(r"^E\s+(\w+Error: .*)", line)
        if m and errors and errors[-1].get("kind") == "test" and "Error" not in errors[-1]["message"]:
            errors[-1]["message"] = m.group(1)[:300]
            continue
        # Jest
        m = re.search(r"^\s*FAIL\s+(\S+\.(?:test|spec)\.[jt]sx?)", line)
        if m:
            _add(errors, seen, kind="test", file=_short_path(m.group(1)), message="test file failed")
            continue
        m = re.search(r"^\s*● (.+ › .+)$", line)
        if m:
            _add(errors, seen, kind="test", test=m.group(1), message=next((l.strip() for l in lines[index + 1:index + 6] if l.strip()), ""))
            continue
        m = re.search(r"\((\S+\.[jt]sx?):(\d+):(\d+)\)", line)
        if m and errors and errors[-1].get("kind") == "test" and "file" not in errors[-1] and "node_modules" not in m.group(1):
            errors[-1]["file"], errors[-1]["line"] = _short_path(m.group(1)), int(m.group(2))
            continue
        # npm
        m = re.search(r"npm (?:ERR!|error) (code \w+|ERESOLVE.*|404 .*|notarget .*)", line)
        if m:
            _add(errors, seen, kind="dependency", message=m.group(0))
            continue
        # Go
        m = re.search(r"^--- FAIL: (\S+)", line.strip())
        if m:
            _add(errors, seen, kind="test", test=m.group(1), message=next((l.strip() for l in lines[index + 1:index + 3] if l.strip()), "FAIL"))
            continue
        m = re.search(r"^(\S+\.go):(\d+):(\d+): (.*)", line.strip())
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=m.group(4))
            continue
        # Rust: "error[E0425]: message" then "  --> src/main.rs:3:5"
        m = re.search(r"^error(?:\[(E\d+)\])?: (.*)", line)
        if m and (m.group(1) or tool == "cargo") and not line.startswith(("error: could not compile", "error: test failed")):
            pending_rust = f"{m.group(1) + ': ' if m.group(1) else ''}{m.group(2)}"
            continue
        m = re.search(r"^\s*--> (\S+\.rs):(\d+):(\d+)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)),
                 message=pending_rust or "compile error")
            pending_rust = None
            continue
        m = re.search(r"^test (\S+) \.\.\. FAILED$", line.strip())
        if m:
            _add(errors, seen, kind="test", test=m.group(1), message="FAILED")
            continue
        m = re.search(r"thread '([^']+)' panicked at (?:'(.*)', )?(\S+\.rs):(\d+):\d+:?", line)
        if m:
            message = m.group(2) or next((l.strip() for l in lines[index + 1:index + 2] if l.strip()), "panicked")
            _add(errors, seen, kind="test", test=m.group(1), file=_short_path(m.group(3)), line=int(m.group(4)), message=message)
            continue
        # .NET: Foo.cs(12,5): error CS0103: message [App.csproj]; NuGet/MSBuild errors; failed tests
        m = re.search(r"(\S+\.(?:cs|fs|vb|razor|cshtml|xaml))\((\d+),(\d+)\): error (\w+\d+): ([^\[]*)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)),
                 message=f"{m.group(4)}: {m.group(5).strip()}")
            continue
        m = re.search(r"error (NU\d+|MSB\d+|NETSDK\d+): ([^\[]*)", line)
        if m:
            _add(errors, seen, kind="dependency" if m.group(1).startswith("NU") else "plugin",
                 message=f"{m.group(1)}: {m.group(2).strip()}")
            continue
        m = re.search(r"^\s*Failed ([\w.`+<>]+(?:\(.*\))?) \[[\d.,]+ ?m?s\]$", line)
        if m:
            message = next((l.strip() for l in lines[index + 2:index + 4] if l.strip()), "Failed") \
                if index + 1 < len(lines) and "Error Message" in lines[index + 1] else "Failed"
            _add(errors, seen, kind="test", test=m.group(1), message=message)
            continue
        m = re.search(r"^\s*at .+ in (\S+\.(?:cs|fs|vb)):line (\d+)", line)
        if m and errors and errors[-1].get("kind") == "test" and "file" not in errors[-1]:
            errors[-1]["file"], errors[-1]["line"] = _short_path(m.group(1)), int(m.group(2))
            continue
        # C, C++, Objective-C, Swift, Haskell, Zig and others: path:line:col: error: message
        m = re.search(r"^(\S+\.(?:c|cc|cpp|cxx|c\+\+|h|hh|hpp|hxx|m|mm|swift|hs|zig|nim|ml|d|f90|cr|v)):(\d+):(\d+): (?:fatal error|error): (.*)", line.strip())
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=m.group(4))
            continue
        m = re.search(r"undefined reference to [`']([^'`]+)'|ld: symbol\(s\) not found|Undefined symbols for architecture", line)
        if m:
            _add(errors, seen, kind="compile", message=m.group(0))
            continue
        m = re.search(r"CMake Error at (\S+):(\d+) \(([^)]*)\)", line)
        if m:
            detail = next((l.strip() for l in lines[index + 1:index + 4] if l.strip()), "")
            _add(errors, seen, kind="plugin", file=m.group(1), line=int(m.group(2)), message=f"{m.group(3)}: {detail}")
            continue
        # Swift XCTest / swift-testing
        m = re.search(r"(\S+\.swift):(\d+): error: -\[([\w.]+) (\w+)\] : (.*)", line)
        if m:
            _add(errors, seen, kind="test", file=_short_path(m.group(1)), line=int(m.group(2)),
                 test=f"{m.group(3)}.{m.group(4)}", message=m.group(5))
            continue
        m = re.search(r"✘ Test (\S+) recorded an issue at (\S+\.swift):(\d+):\d+: (.*)", line)
        if m:
            _add(errors, seen, kind="test", test=m.group(1), file=_short_path(m.group(2)), line=int(m.group(3)), message=m.group(4))
            continue
        # Ruby: RSpec re-run lines, Minitest failures, Bundler
        m = re.search(r"^rspec (\./\S+\.rb):(\d+) # (.*)", line.strip())
        if m:
            _add(errors, seen, kind="test", file=_short_path(m.group(1)), line=int(m.group(2)), test=m.group(3), message="failed")
            continue
        m = re.search(r"^([\w:]+#\w+) \[(\S+\.rb):(\d+)\]:", line.strip())
        if m:
            _add(errors, seen, kind="test", test=m.group(1), file=_short_path(m.group(2)), line=int(m.group(3)),
                 message=next((l.strip() for l in lines[index + 1:index + 3] if l.strip()), "failed"))
            continue
        m = re.search(r"Could not find gem '([^']+)'|Bundler could not find compatible versions for gem \"([^\"]+)\"", line)
        if m:
            _add(errors, seen, kind="dependency", message=m.group(0))
            continue
        # PHP: PHPUnit numbered failures, parse/fatal errors, Composer resolution
        m = re.search(r"^\d+\) ([\w\\]+::\w+)", line.strip())
        if m:
            location = next((re.search(r"(\S+\.php):(\d+)$", l.strip()) for l in lines[index + 1:index + 12]
                             if re.search(r"\.php:\d+$", l.strip())), None)
            message = next((l.strip() for l in lines[index + 1:index + 3] if l.strip()), "failed")
            _add(errors, seen, kind="test", test=m.group(1), message=message,
                 **({"file": _short_path(location.group(1)), "line": int(location.group(2))} if location else {}))
            continue
        m = re.search(r"PHP (?:Parse|Fatal) error:\s+(.*?) in (\S+\.php)(?: on line |:)(\d+)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(2)), line=int(m.group(3)), message=m.group(1))
            continue
        m = re.search(r"Your requirements could not be resolved to an installable set of packages|Problem \d+$", line.strip())
        if m:
            detail = next((l.strip() for l in lines[index + 1:index + 3] if l.strip().startswith("-")), "")
            _add(errors, seen, kind="dependency", message=f"{m.group(0)} {detail}".strip())
            continue
        # Dart / Flutter
        m = re.search(r"^(\S+\.dart):(\d+):(\d+): Error: (.*)", line.strip())
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=m.group(4))
            continue
        m = re.search(r"^\d\d:\d\d \+\d+(?: ~\d+)? -\d+: (\S+\.dart): (.*) \[E\]$", line.strip())
        if m:
            _add(errors, seen, kind="test", file=_short_path(m.group(1)), test=m.group(2), message="failed")
            continue
        # Elixir
        m = re.search(r"\*\* \((\w+Error)\) (\S+\.exs?):(\d+)(?::\d+)?: (.*)", line)
        if m:
            _add(errors, seen, kind="compile", file=_short_path(m.group(2)), line=int(m.group(3)), message=f"{m.group(1)}: {m.group(4)}")
            continue
        m = re.search(r"^\s*└─ (\S+\.exs?):(\d+)", line)
        if m and index > 0:
            message = next((l.strip() for l in reversed(lines[max(0, index - 4):index]) if l.strip().startswith(("error:", "** ("))), "error")
            _add(errors, seen, kind="compile", file=_short_path(m.group(1)), line=int(m.group(2)), message=message)
            continue
        m = re.search(r"^\s*\d+\) test (.+) \(([\w.]+)\)$", line)
        if m:
            location = next((re.search(r"(\S+\.exs):(\d+)", l) for l in lines[index + 1:index + 3] if ".exs:" in l), None)
            message = next((l.strip() for l in lines[index + 2:index + 5] if l.strip() and ".exs:" not in l), "failed")
            _add(errors, seen, kind="test", test=f"{m.group(2)} {m.group(1)}", message=message,
                 **({"file": _short_path(location.group(1)), "line": int(location.group(2))} if location else {}))
            continue
        # sbt / ScalaTest
        m = re.search(r"^\[info\] - (.*) \*\*\* FAILED \*\*\*", line)
        if m:
            _add(errors, seen, kind="test", test=m.group(1), message=next((l.split("]", 1)[-1].strip() for l in lines[index + 1:index + 2]), "FAILED"))
            continue
        # Linters: ESLint (file header then "line:col error message rule"), mypy, ruff/flake8
        if re.match(r"^(/|[A-Za-z]:\\|\./)?\S+\.(?:[cm]?[jt]sx?|vue|svelte)$", line.strip()):
            lint_file = _short_path(line.strip())
            continue
        m = re.search(r"^\s+(\d+):(\d+)\s+error\s+(.+?)\s{2,}(\S+)$", line)
        if m and lint_file:
            _add(errors, seen, kind="lint", file=lint_file, line=int(m.group(1)), message=f"{m.group(3)} ({m.group(4)})")
            continue
        m = re.search(r"^(\S+\.pyi?):(\d+):(?:\d+:)? error: (.*)", line.strip())
        if m:
            _add(errors, seen, kind="compile", file=m.group(1), line=int(m.group(2)), message=m.group(3))
            continue
        m = re.search(r"^(\S+\.py):(\d+):(\d+): ([A-Z]{1,3}\d{3,4}) (.*)", line.strip())
        if m:
            _add(errors, seen, kind="lint", file=m.group(1), line=int(m.group(2)), message=f"{m.group(4)} {m.group(5)}")
            continue
        # Docker / generic
        m = re.search(r"(ERROR: failed to solve: .*|error: failed to solve: .*|COPY failed: .*|returned a non-zero code: \d+)", line)
        if m:
            _add(errors, seen, kind="runtime", message=m.group(1))
    counts = {}
    for error in errors:
        counts[error["kind"]] = counts.get(error["kind"], 0) + 1
    summary = ", ".join(f"{n} {k}" for k, n in counts.items()) or "no recognised errors"
    return {"tool": tool, "errors": errors, "summary": f"{tool}: {summary}"}


def parse_junit_xml(text, path=""):
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        return {"error": f"Invalid JUnit XML: {error}"}
    suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
    errors, total, failed = [], 0, 0
    for suite in suites:
        for case in suite.findall("testcase"):
            total += 1
            problem = case.find("failure") if case.find("failure") is not None else case.find("error")
            if problem is None:
                continue
            failed += 1
            body = (problem.text or "").strip().splitlines()
            location = next((m for m in (SOURCE_FRAME.search(l) for l in body) if m), None)
            entry = {"kind": "test", "test": f"{case.get('classname')}.{case.get('name')}",
                     "message": (problem.get("message") or (body[0] if body else problem.tag))[:300]}
            if location:
                entry["source"] = f"{location.group(1)}:{location.group(2)}"
            errors.append(entry)
            if len(errors) >= MAX_ERRORS:
                break
    return {"tool": "junit", "report": path, "tests": total, "failed": failed, "errors": errors,
            "summary": f"junit: {failed} of {total} tests failed"}


# A stack frame or diagnostic pointing at source: Foo.java:42, foo_test.go:12, app.rb:10, Test.cs:line 7, a.py", line 3
SOURCE_FRAME = re.compile(r"([\w./\\-]+\.(?:java|kt|scala|groovy|cs|fs|vb|go|rs|py|rb|php|js|jsx|ts|tsx|swift|dart|exs?|c|cc|cpp))"
                          r"(?:\)?:line |\", line |:)(\d+)")


def parse_trx(text, path=""):
    """Visual Studio / dotnet test TRX reports."""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        return {"error": f"Invalid TRX: {error}"}
    strip = lambda tag: tag.split("}", 1)[-1]
    errors, total, failed = [], 0, 0
    for result in root.iter():
        if strip(result.tag) != "UnitTestResult":
            continue
        total += 1
        if result.get("outcome") != "Failed":
            continue
        failed += 1
        message = next((("".join(e.itertext())).strip() for e in result.iter() if strip(e.tag) == "Message"), "Failed")
        trace = next((("".join(e.itertext())).strip() for e in result.iter() if strip(e.tag) == "StackTrace"), "")
        entry = {"kind": "test", "test": result.get("testName"), "message": message[:300]}
        location = SOURCE_FRAME.search(trace)
        if location:
            entry["source"] = f"{location.group(1).replace(chr(92), '/').split('/')[-1]}:{location.group(2)}"
        if len(errors) < MAX_ERRORS:
            errors.append(entry)
    return {"tool": "trx", "report": path, "tests": total, "failed": failed, "errors": errors,
            "summary": f"trx: {failed} of {total} tests failed"}


def looks_like_build_log(text):
    if not text or len(text) < 200:
        return False
    return detect_tool(_clean(text[:200_000])) != "unknown" or bool(re.search(r"\b(ERROR|FAILED|FAILURE)\b", text))


def digest_evidence(evidence, tail_lines=60, tail_chars=4000, known_paths=None):
    """Structured errors first, then a bounded raw tail for context. ``known_paths`` (workspace-relative
    files) lets reported paths be mapped onto real files."""
    text = str(evidence)
    if len(text) <= 2500:
        return text
    if not looks_like_build_log(text):
        return text if len(text) <= 12000 else text[:6000] + "\n… [middle omitted] …\n" + text[-6000:]
    analysis = analyze_build_log(text)
    resolve_paths(analysis["errors"], known_paths)
    rows = []
    for error in analysis["errors"]:
        where = ":".join(str(error[k]) for k in ("file", "line") if error.get(k))
        label = " ".join(x for x in (error["kind"], error.get("test", ""), where) if x)
        rows.append(f"- {label}: {error['message']}")
    tail = "\n".join(_clean(text)[-tail_lines:])[-tail_chars:]
    return (f"Build log digest ({analysis['summary']}):\n" + ("\n".join(rows) or "- none recognised; see tail")
            + f"\n\nLast lines of the log:\n{tail}")


class AnalyzeBuildLogTool(BaseTool):
    name = "analyze_build_log"
    description = ("Extract errors (file, line, failing test, message) from a build or CI log in any common toolchain, "
                   "or a JUnit XML / TRX test report (or a directory of them). Pass path for a workspace file, or text.")
    parameters = {"type": "object", "properties": {"path": {"type": "string"}, "text": {"type": "string"}}}

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, path=None, text=None):
        if path:
            target = self.workspace.resolve(path)
            if target.is_dir():
                reports = sorted(r for r in target.rglob("*") if r.suffix.lower() in {".xml", ".trx"} and r.is_file()
                                 and r.stat().st_size < 5_000_000)[:60]
                reports = [r for r in reports if r.suffix.lower() == ".trx"
                           or "<testsuite" in r.read_text(encoding="utf-8", errors="replace")[:4000]][:30]
                if not reports:
                    raise FileNotFoundError(f"No JUnit or TRX reports under {path}")
                merged = {"tool": "junit", "errors": [], "tests": 0, "failed": 0}
                for report in reports:
                    content = report.read_text(encoding="utf-8", errors="replace")
                    parse = parse_trx if report.suffix.lower() == ".trx" else parse_junit_xml
                    part = parse(content, self.workspace.relative(report))
                    merged["tests"] += part.get("tests", 0)
                    merged["failed"] += part.get("failed", 0)
                    merged["errors"].extend(part.get("errors", [])[:MAX_ERRORS - len(merged["errors"])])
                merged["summary"] = f"junit: {merged['failed']} of {merged['tests']} tests failed"
                return merged
            if not target.is_file():
                raise FileNotFoundError(path)
            content = target.read_bytes()[:5_000_000].decode("utf-8", errors="replace")
            if PurePosixPath(path).suffix.lower() == ".xml" and "<testsuite" in content[:4000]:
                return parse_junit_xml(content, path)
            if PurePosixPath(path).suffix.lower() == ".trx":
                return parse_trx(content, path)
            return self._resolved(analyze_build_log(content))
        if not text:
            raise ValueError("Pass path or text")
        return self._resolved(analyze_build_log(text))

    def _resolved(self, report):
        from kido.tools.search import walk_files
        known = []
        for file in walk_files(self.workspace):
            known.append(self.workspace.relative(file))
            if len(known) >= 50_000:
                break
        resolve_paths(report["errors"], known)
        return report
