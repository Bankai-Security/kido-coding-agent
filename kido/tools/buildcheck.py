"""check_build: compile and type-check the project around Kido's edits.

Tree-sitter catches broken syntax, not a wrong type, a missing import or a call to a method that does not
exist. Those fail the build, and the build is often the first thing a grader runs. This tool picks the cheap
compiler or type checker for the edited files (py_compile, node --check, go build, tsc --noEmit, cargo check,
Maven or Gradle test-compile, dotnet build, php -l, ruby -c) and runs it through the run's command executor.

A project that does not build here even without Kido's change (missing offline dependencies, for example)
must not be blamed on the change. So when the check fails, it runs again on the original files, and the
result is "broken" only when the change adds errors: the original builds, or the change's log has errors the
original's does not.
"""

import shlex
from pathlib import Path, PurePosixPath

from kido.tools.base import BaseTool
from kido.tools.buildlog import analyze_build_log
from kido.tools.regression import OUTPUT_CHARS, net_changes, original_files, run_once

BUILD_TIMEOUT = 600
MAX_ERRORS = 15


def _files(paths, suffixes):
    return [p for p in paths if p.lower().endswith(suffixes)]


def maven_command(root, paths):
    """Maven test-compile for the modules that hold ``paths``, or None outside a Maven project.

    The module is the nearest directory with a pom.xml; the build runs from the top one (the reactor), which
    may sit below the repository root. Only the edited modules and what they depend on are built (``-pl ... -am``):
    compiling every module of a large project offline is slow, and a module the change never touched failing
    must not hide what the change did."""
    root = Path(root)
    reactors = {}
    for path in paths:
        directory, poms = PurePosixPath(path).parent, []
        while True:
            if (root / directory / "pom.xml").is_file():
                poms.append(directory)
            if directory == PurePosixPath(".") or directory == directory.parent:
                break
            directory = directory.parent
        if poms:
            reactor, module = poms[-1], poms[0]
            reactors.setdefault(reactor, set()).add(module.relative_to(reactor).as_posix())
    commands = []
    for reactor, modules in sorted(reactors.items()):
        command = ("mvn -o -q -B test-compile" if "." in modules else
                   f"mvn -o -q -B -pl {','.join(sorted(modules))} -am test-compile")
        commands.append(command if reactor == PurePosixPath(".") else f"cd {shlex.quote(reactor.as_posix())} && {command}")
    return " && ".join(f"( {c} )" for c in commands) if len(commands) > 1 else (commands[0] if commands else None)


def build_commands(root, paths):
    """``[(label, command)]`` that compile or type-check the project for the edited ``paths``."""
    root = Path(root)
    paths = [p for p in paths if (root / p).is_file()]
    quote = lambda items: " ".join(shlex.quote(p) for p in items)  # noqa: E731
    commands = []
    python = _files(paths, (".py",))
    if python:
        commands.append(("python", f"python -m py_compile {quote(python)}"))
    javascript = _files(paths, (".js", ".mjs", ".cjs"))
    if javascript:
        commands.append(("node", " && ".join(f"node --check {shlex.quote(p)}" for p in javascript)))
    if _files(paths, (".ts", ".tsx", ".mts", ".cts")) and (root / "tsconfig.json").is_file():
        commands.append(("tsc", "npx --no-install tsc --noEmit -p ."))
    go = _files(paths, (".go",))
    if go and (root / "go.mod").is_file():
        packages = sorted({"./" + str(PurePosixPath(p).parent) if str(PurePosixPath(p).parent) != "." else "."
                           for p in go})
        commands.append(("go", f"go build ./... && go test -count=1 -run '^$' {quote(packages)}"))
    if _files(paths, (".rs",)) and (root / "Cargo.toml").is_file():
        commands.append(("cargo", "cargo check --offline --all-targets -q"))
    maven = maven_command(root, _files(paths, (".java", ".kt", ".scala", ".groovy")) +
                          [p for p in paths if PurePosixPath(p).name == "pom.xml"])
    if maven:
        commands.append(("maven", maven))
    elif _files(paths, (".java", ".kt", ".scala")):
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
            gradle = "./gradlew" if (root / "gradlew").is_file() else "gradle"
            commands.append(("gradle", f"{gradle} --offline -q testClasses"))
    if _files(paths, (".cs",)) and any(any(root.glob(pattern)) for pattern in ("*.sln", "*.csproj", "*/*.csproj",
                                                                           "*/*/*.csproj")):
        commands.append(("dotnet", "dotnet build --no-restore -nologo -v q"))
    php = _files(paths, (".php",))
    if php:
        commands.append(("php", " && ".join(f"php -l {shlex.quote(p)}" for p in php)))
    ruby = _files(paths, (".rb",))
    if ruby:
        commands.append(("ruby", " && ".join(f"ruby -c {shlex.quote(p)}" for p in ruby)))
    return commands


def _errors(output):
    """Comparable compiler errors from a build log: (file, message) without line numbers, which edits shift."""
    found = set()
    for error in analyze_build_log(output or "")["errors"]:
        if error.get("kind") != "test":
            found.add((error.get("file") or "", (error.get("message") or "")[:160]))
    return found


class CheckBuildTool(BaseTool):
    name = "check_build"
    description = ("Compile and type-check the project around your edits (py_compile, node --check, go build, tsc, "
                   "cargo check, Maven/Gradle test-compile, dotnet build, php -l, ruby -c). Reports only errors "
                   "your change causes")
    parameters = {"type": "object", "properties": {}}

    def __init__(self, executor, changes, workspace):
        self.executor, self.changes, self.workspace = executor, changes, workspace
        self.last = None

    def execute(self):
        changed = net_changes(self.changes, self.workspace)
        if not changed:
            return {"status": "failed", "error": "Nothing is changed yet, so there is nothing to build"}
        commands = build_commands(self.workspace.root, [path for path, _ in changed])
        if not commands:
            self.last = {"status": "unavailable", "reason": "no compiler or type checker for these files"}
            return {**self.last}
        results = []
        for label, command in commands:
            after, error = run_once(self.executor, command, BUILD_TIMEOUT)
            if error:
                results.append({"check": label, "status": "unavailable", "reason": error})
                continue
            if after["exit_code"] == 0 and not after.get("timed_out"):
                results.append({"check": label, "command": command, "status": "ok"})
                continue
            with original_files(self.workspace, changed):
                before, error = run_once(self.executor, command, BUILD_TIMEOUT)
            output = str(after.get("output") or "")
            if error or before is None:
                status, new = "unavailable", []
            elif before["exit_code"] == 0 and not before.get("timed_out"):
                status, new = "broken", sorted(_errors(output))
            else:
                new = sorted(_errors(output) - _errors(before.get("output")))
                status = "broken" if new else "unavailable"
            item = {"check": label, "command": command, "status": status}
            if status == "broken":
                item["new_errors"] = [f"{f}: {m}" if f else m for f, m in new[:MAX_ERRORS]]
                item["output"] = output[-OUTPUT_CHARS:]
            else:
                item["reason"] = "the project does not build here without your change either"
            results.append(item)
        status = ("broken" if any(r["status"] == "broken" for r in results) else
                  "ok" if all(r["status"] == "ok" for r in results) else "unavailable")
        self.last = {"status": status, "checks": [r["check"] for r in results],
                     "passed_commands": [r["command"] for r in results if r["status"] == "ok"]}
        response = {"status": status, "results": results}
        if status == "broken":
            response["note"] = "Your change breaks the build: fix these errors (types, imports, signatures)."
        return response
