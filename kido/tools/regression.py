"""verify_regression_test: prove that a test Kido wrote fails without its fix and passes with it.

The tool runs one test command twice through the run's command executor: once as the workspace is, and once
with every non-test file Kido changed put back to its original bytes (created files removed). Test files
keep Kido's edits both times. The originals are restored before the tool returns, even when a run fails.

A test that passes either way does not exercise the fix; one that fails either way does not show the fix
works. Only "fails without, passes with" is reported as verified, and the result goes into the run result
and the pull request description. A test can still fail without the fix for the wrong reason (for example
because it calls a function the fix adds), so the output of both runs is returned for the model and the
reviewer to judge.
"""

import re
from contextlib import contextmanager

from kido.tools.base import BaseTool
from kido.tools.buildlog import analyze_build_log
from kido.tools.commands import DEFAULT_TIMEOUT, MAX_TIMEOUT
from kido.tools.guard import is_test_file

OUTPUT_CHARS = 3000
MAX_LISTED = 20
# Proof run against modules the agent wrote in place of the project's dependencies: a temporary directory put
# on an import path, or sys.modules entries replaced by hand.
_STAND_INS = re.compile(r"\b(PYTHONPATH|NODE_PATH|CLASSPATH|GOPATH|RUBYLIB|PERL5LIB)=\S*?(?<![\w])/(tmp|var/tmp)/"
                        r"|\bsys\.modules\s*\[[^\]]+\]\s*=(?!=)|\bsys\.modules\.(setdefault|update)\s*\(")
STAND_IN_NOTE = ("This ran against stand-in modules (a temporary directory on an import path, or sys.modules "
                 "replaced), so it shows the fix works with those, not with the project's real code and "
                 "dependencies, and the stand-ins may hide the failure the real ones would show. Use the real "
                 "ones where you can; if they cannot be used here, say so in your summary.")


def stand_ins(*texts):
    """Whether a proof command or script runs against stand-in modules (see ``STAND_IN_NOTE``)."""
    return any(_STAND_INS.search(str(text or "")) for text in texts)


def net_changes(changes, workspace):
    """``(path, original bytes or None)`` for every path whose content differs from before the run."""
    first = {}
    for entry in changes.journal:
        first.setdefault(entry["path"], entry)
    changed = []
    for path, entry in first.items():
        target = workspace.root / path
        now = target.read_bytes() if target.is_file() else None
        before = entry["before_bytes"] if entry["existed"] else None
        if now != before:
            changed.append((path, before))
    return changed


@contextmanager
def original_files(workspace, files):
    """Temporarily put ``files`` (``(path, original bytes or None)``) back to their original content.

    Restored on exit, even when the body raises."""
    saved = []
    try:
        for path, before in files:
            target = workspace.resolve(path)
            saved.append((target, target.read_bytes() if target.is_file() else None))
            if before is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(before)
        yield
    finally:
        for target, data in reversed(saved):
            if data is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)


def run_once(executor, command, timeout):
    """``(result, error)`` from one executor call."""
    result = executor(command, timeout)
    if not isinstance(result, dict) or result.get("rejected") or result.get("error") or "exit_code" not in result:
        reason = "declined by the user" if isinstance(result, dict) and result.get("rejected") else (
            (result or {}).get("error") if isinstance(result, dict) else None) or "no result"
        return None, str(reason)[:500]
    return result, None


def failing_tests(output):
    """Names of the failing tests a test run reports (pytest, Jest, Go, JUnit, cargo and others)."""
    names = set()
    for error in analyze_build_log(output or "")["errors"]:
        if error.get("kind") == "test":
            names.add(error.get("test") or error.get("file") or error.get("message", "")[:80])
    return names


def _timeout(timeout):
    try:
        return max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        raise ValueError("timeout must be a number of seconds") from None


class VerifyRegressionTestTool(BaseTool):
    name = "verify_regression_test"
    description = ("Prove your regression test: runs command (the test, narrowed to it) with your fix and again with "
                   "your non-test changes temporarily undone. Verified only if it fails without the fix and passes "
                   "with it. timeout: seconds per run, default 120")
    parameters = {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
                  "required": ["command"]}

    def __init__(self, executor, changes, workspace):
        self.executor, self.changes, self.workspace = executor, changes, workspace
        self.last = None  # the latest result, for the run result and pull request

    def _changed(self):
        return net_changes(self.changes, self.workspace)

    def _run(self, command, timeout):
        return run_once(self.executor, command, timeout)

    def execute(self, command=None, timeout=None):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be the test command, narrowed to your regression test")
        timeout = _timeout(timeout)
        changed = self._changed()
        tests = [path for path, _ in changed if is_test_file(path)]
        sources = [(path, before) for path, before in changed if not is_test_file(path)]
        if not tests:
            return {"status": "failed", "error": "No test file is changed. Add the regression test to the project's "
                                                 "test suite first"}
        if not sources:
            return {"status": "failed", "error": "No non-test file is changed, so there is no fix to test against"}

        with_fix, error = self._run(command, timeout)
        if error:
            return {"status": "failed", "error": f"The test did not run with the fix: {error}"}
        with original_files(self.workspace, sources):
            without_fix, error = self._run(command, timeout)
        if error:
            return {"status": "failed", "error": f"The test did not run without the fix: {error}"}

        passes_with = with_fix["exit_code"] == 0 and not with_fix.get("timed_out")
        fails_without = without_fix["exit_code"] != 0 and not without_fix.get("timed_out")
        verified = passes_with and fails_without
        if verified:
            verdict = "The test fails without your fix and passes with it."
        elif not passes_with:
            verdict = "The test does not pass with your fix: fix the code or the test."
        else:
            verdict = ("The test passes even without your fix, so it does not exercise the problem. Make it "
                       "reproduce the failure.")
        self.last = {"verified": verified, "command": command, "tests": tests,
                     "exit_with_fix": with_fix["exit_code"], "exit_without_fix": without_fix["exit_code"]}
        note = ("Check that the test fails without the fix for the reason the problem describes, not because of "
                "something unrelated, such as calling a function only the fix adds.")
        if stand_ins(command):
            self.last["stand_ins"] = True
            note += " " + STAND_IN_NOTE
        return {"status": "verified" if verified else "not_verified", "verdict": verdict,
                "with_fix": {"exit_code": with_fix["exit_code"],
                             "output": str(with_fix.get("output") or "")[-OUTPUT_CHARS:]},
                "without_fix": {"exit_code": without_fix["exit_code"],
                                "output": str(without_fix.get("output") or "")[-OUTPUT_CHARS:]},
                "note": note}


class CompareTestsTool(BaseTool):
    """Run a test command on the original code and on Kido's change, and report only the new failures."""

    name = "compare_tests"
    description = ("Check you broke nothing: runs command (the existing tests around the code you changed) on the "
                   "original code and on your change, and reports the tests that fail only with your change. "
                   "Tests that already failed before are listed apart. timeout: seconds per run, default 120")
    parameters = {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
                  "required": ["command"]}

    def __init__(self, executor, changes, workspace):
        self.executor, self.changes, self.workspace = executor, changes, workspace
        self.last = None

    def execute(self, command=None, timeout=None):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must run the existing tests around the code you changed")
        timeout = _timeout(timeout)
        changed = net_changes(self.changes, self.workspace)
        if not changed:
            return {"status": "failed", "error": "Nothing is changed yet, so there is nothing to compare"}
        after, error = run_once(self.executor, command, timeout)
        if error:
            return {"status": "failed", "error": f"The tests did not run with your change: {error}"}
        with original_files(self.workspace, changed):  # every change undone, added tests included
            before, error = run_once(self.executor, command, timeout)
        if error:
            return {"status": "failed", "error": f"The tests did not run on the original code: {error}"}

        failing_after, failing_before = failing_tests(after.get("output")), failing_tests(before.get("output"))
        broke = after["exit_code"] != 0 and not after.get("timed_out")
        was_broken = before["exit_code"] != 0 and not before.get("timed_out")
        new = sorted(failing_after - failing_before)
        if not (failing_after or failing_before):
            # The output names no tests: compare exit codes only.
            new = ["(the run as a whole: it passed on the original code)"] if broke and not was_broken else []
        if after.get("timed_out") and not before.get("timed_out"):
            new.append("(the run timed out with your change, not on the original code)")
        status = "new_failures" if new else "no_new_failures"
        self.last = {"status": status, "command": command, "new_failures": new[:MAX_LISTED],
                     "already_failing": sorted(failing_before)[:MAX_LISTED],
                     "exit_before": before["exit_code"], "exit_after": after["exit_code"]}
        response = {"status": status, **{k: v for k, v in self.last.items() if k != "status"},
                    "fixed": sorted(failing_before - failing_after)[:MAX_LISTED]}
        if new:
            response["output_with_change"] = str(after.get("output") or "")[-OUTPUT_CHARS:]
            response["note"] = "Fix these: they pass on the original code and fail with your change."
        elif was_broken and not failing_before:
            response["note"] = ("The tests fail on the original code too and the output names no tests, so this "
                                "cannot tell whether you broke anything. Narrow the command.")
        return response
