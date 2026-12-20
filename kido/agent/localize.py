"""Find the code a problem points at, from the evidence itself rather than from words alone.

Two signals go into the repository brief, ahead of the keyword ranking:
- stack frames (Python, Java/Kotlin, JavaScript/TypeScript, Go, Ruby, PHP, C#, Rust and plain ``file:line``)
  that resolve to a file in the workspace; frames in dependencies or the standard library are dropped;
- failing tests, mapped to the source files they import (Python and JavaScript imports, Java and Go naming
  conventions).

Evidence is untrusted text: only paths that exist in the workspace and line numbers come out of it.
"""

import ast
import posixpath
import re
from pathlib import PurePosixPath as Path

from kido.tools.buildlog import _short_path, analyze_build_log, looks_like_build_log, resolve_paths

JS_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")
MAX_LOCATIONS = 8
MAX_TESTS = 4

FRAMES = (
    # Python: File "app/views.py", line 42, in handler
    ("python", re.compile(r'File "(?P<file>[^"]+\.py)", line (?P<line>\d+)(?:, in (?P<func>[\w<>.]+))?')),
    # Java, Kotlin, Scala: at com.example.Parser.parse(Parser.java:42)
    ("java", re.compile(r"\bat (?P<func>[\w$.<>]+)\((?P<file>[\w$]+\.(?:java|kt|scala|groovy)):(?P<line>\d+)\)")),
    # JavaScript, TypeScript: at parse (/app/src/parse.js:42:7) or at /app/src/parse.js:42:7
    ("js", re.compile(r"\bat (?:(?P<func>[^\s(]+) \()?(?:file://)?(?P<file>[^\s()]+\.(?:js|jsx|mjs|cjs|ts|tsx))"
                      r":(?P<line>\d+):\d+\)?")),
    # C#: at Ns.Type.Method() in /src/Type.cs:line 42
    ("csharp", re.compile(r"\bat (?P<func>[\w.<>`]+)\(.*?\) in (?P<file>.+?\.cs):line (?P<line>\d+)")),
    # Go panics: <tab>/go/src/app/parse.go:42 +0x1d; Go tests: <spaces>parse_test.go:42: message
    ("go", re.compile(r"^\s+(?P<file>\S+\.go):(?P<line>\d+)(?: \+0x[0-9a-f]+|:)", re.M)),
    # Ruby: app/models/user.rb:42:in `save'
    ("ruby", re.compile(r"(?P<file>[\w./-]+\.rb):(?P<line>\d+):in [`'](?P<func>[^'`]+)")),
    # Rust panics, PHP, C and anything else: path/file.ext:42
    ("plain", re.compile(r"(?P<file>[\w./-]*[\w-]+\.(?:rs|php|c|cc|cpp|h|hpp|swift|dart|ex|exs)):(?P<line>\d+)")),
)
FAILING_TESTS = (
    re.compile(r"^(?:FAILED|ERROR) (?P<file>[\w./-]+\.py)::", re.M),                  # pytest summary
    re.compile(r"^\s*FAIL (?P<file>[\w./-]+\.(?:test|spec)\.[jt]sx?)\b", re.M),        # Jest, Vitest
    re.compile(r"^\s*(?:✕|×|\d+\)) .*\((?P<file>[\w./-]+\.(?:test|spec)\.[jt]sx?)\)", re.M),
)


def ordinary_test(path):
    """A Python or JavaScript test file by the usual naming conventions (``path`` is a PurePosixPath)."""
    if path.suffix == ".py":
        return path.name.startswith("test_") or path.name.endswith("_test.py")
    return (path.suffix in JS_EXTENSIONS and
            (".test." in path.name or ".spec." in path.name or
             bool({"test", "tests", "__tests__"}.intersection(path.parts[:-1]))))


def source_imports(path, text):
    """The module specifiers a Python or JavaScript test file imports."""
    if path.suffix == ".py":
        if not ordinary_test(path):
            return ()
        try:
            tree = ast.parse(text)
        except (ValueError, SyntaxError, RecursionError):
            return ()
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = "." * node.level + (node.module or "")
                names.add(prefix)
                separator = "." if node.module else ""
                names.update(prefix + separator + alias.name for alias in node.names)
        return sorted(names)
    if not ordinary_test(path):
        return ()
    return re.findall(r"""(?:\bfrom\s*|\b(?:require|import)\s*\(\s*|\bimport\s*)["']([^"']+)["']""", text)


def import_matches(test, spec, source, root):
    """Whether import ``spec`` in ``test`` names ``source`` (all PurePosixPaths under ``root``)."""
    if test.suffix == ".py" and source.suffix == ".py":
        if spec.startswith("."):
            level = len(spec) - len(spec.lstrip("."))
            base = test.parent
            for _ in range(level - 1):
                base = base.parent
            targets = [base / spec[level:].replace(".", "/")]
        else:
            targets = [base / spec.replace(".", "/") for base in (root, root / "src")]
        module = source.parent if source.name == "__init__.py" else source.with_suffix("")
        return module in targets
    if source.suffix in JS_EXTENSIONS and test.suffix in JS_EXTENSIONS and spec.startswith("."):
        base = Path(posixpath.normpath(str(test.parent / spec)))
        module = source.with_suffix("")
        return base == source or base == module or (module.name == "index" and base == source.parent) or (
            base.suffix in JS_EXTENSIONS and base.with_suffix("") == module)
    return False


def is_test_path(path):
    path = Path(path)
    return (ordinary_test(path) or path.name.endswith("_test.go")
            or (path.suffix in {".java", ".kt", ".scala"} and re.search(r"(Test|Tests|IT|Spec)$|^Test", path.stem))
            or "src/test/" in path.as_posix())


def tested_sources(test, known_paths, read):
    """Source files a test exercises: what it imports (Python, JavaScript), or its namesake (Java, Go)."""
    test = Path(test)
    root = Path(".")
    sources = [Path(p) for p in known_paths if not is_test_path(p)]
    if test.suffix == ".py" or test.suffix in JS_EXTENSIONS:
        try:
            specs = source_imports(test, read(test.as_posix()))
        except (OSError, UnicodeError):
            return []
        return [s.as_posix() for s in sources if s.suffix == test.suffix or
                (s.suffix in JS_EXTENSIONS and test.suffix in JS_EXTENSIONS)
                if any(import_matches(test, spec, s, root) for spec in specs)][:4]
    if test.suffix == ".go":
        stem = test.name[:-len("_test.go")]
        same = [s for s in sources if s.parent == test.parent and s.suffix == ".go"]
        return [s.as_posix() for s in sorted(same, key=lambda s: (s.stem != stem, s.name))][:3]
    if test.suffix in {".java", ".kt", ".scala"}:
        name = re.sub(r"^Test|(Tests?|IT|Spec)$", "", test.stem)
        return [s.as_posix() for s in sources if s.stem == name and s.suffix == test.suffix][:3]
    return []


def _frames(text, known):
    """``(path, line, function)`` for every frame that resolves to a workspace file, deepest first."""
    found = []
    for kind, pattern in FRAMES:
        matches = list(pattern.finditer(text))
        if kind == "python":
            matches.reverse()  # Python prints the innermost frame last
        for match in matches:
            raw = match.group("file")
            if kind == "java":
                func = match.group("func")
                package = func.rsplit(".", 2)[0].replace(".", "/") if func.count(".") >= 2 else ""
                raw = f"{package}/{raw}" if package else raw
            entry = {"file": _short_path(raw), "line": int(match.group("line"))}
            resolve_paths([entry], known)
            if entry["file"] in known:
                found.append((entry["file"], entry["line"], (match.groupdict().get("func") or "")[:80]))
    return list(dict.fromkeys(found))


def evidence_locations(evidence, known_paths, read):
    """Lines for the repository brief: project stack frames, then failing tests and the code they import.

    ``known_paths`` are workspace-relative files; ``read(path)`` returns a file's text."""
    text = str(evidence or "")[:400_000]
    if not text.strip() or not known_paths:
        return []
    known = set(known_paths)
    frames = _frames(text, known)
    tests = [path for path, _, _ in frames if is_test_path(path)]
    for pattern in FAILING_TESTS:
        for match in pattern.finditer(text):
            entry = {"file": _short_path(match.group("file"))}
            resolve_paths([entry], known)
            if entry["file"] in known:
                tests.append(entry["file"])
    if looks_like_build_log(text):
        for error in resolve_paths(analyze_build_log(text)["errors"], known):
            if error.get("file") in known and (error.get("kind") == "test" or is_test_path(error["file"])):
                tests.append(error["file"])
    lines = []
    for path, line, func in [f for f in frames if not is_test_path(f[0])][:MAX_LOCATIONS]:
        try:
            code = read(path).splitlines()[line - 1].strip()[:100]
        except (OSError, UnicodeError, IndexError):
            code = ""
        where = f" in {func}" if func else ""
        lines.append(f"{path}:{line}{where} (stack frame)" + (f": {code}" if code else ""))
    for test in list(dict.fromkeys(tests))[:MAX_TESTS]:
        sources = tested_sources(test, known_paths, read)
        lines.append(f"{test} fails" + (f"; it exercises {', '.join(sources)}" if sources else ""))
    return lines
