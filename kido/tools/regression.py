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

from kido.tools.base import BaseTool
from kido.tools.commands import DEFAULT_TIMEOUT, MAX_TIMEOUT
from kido.tools.guard import is_test_file

OUTPUT_CHARS = 3000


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
        """Net changes as ``(path, original bytes or None)``, from the first journal entry of each path."""
        first = {}
        for entry in self.changes.journal:
            first.setdefault(entry["path"], entry)
        changed = []
        for path, entry in first.items():
            target = self.workspace.root / path
            now = target.read_bytes() if target.is_file() else None
            before = entry["before_bytes"] if entry["existed"] else None
            if now != before:
                changed.append((path, before))
        return changed

    def _run(self, command, timeout):
        result = self.executor(command, timeout)
        if not isinstance(result, dict) or result.get("rejected") or result.get("error") or "exit_code" not in result:
            reason = "declined by the user" if isinstance(result, dict) and result.get("rejected") else (
                (result or {}).get("error") if isinstance(result, dict) else None) or "no result"
            return None, str(reason)[:500]
        return result, None

    def execute(self, command=None, timeout=None):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be the test command, narrowed to your regression test")
        try:
            timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number of seconds") from None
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
        saved = []
        try:
            for path, before in sources:
                target = self.workspace.resolve(path)
                saved.append((target, target.read_bytes() if target.is_file() else None))
                if before is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(before)
            without_fix, error = self._run(command, timeout)
        finally:
            for target, data in reversed(saved):
                if data is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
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
        return {"status": "verified" if verified else "not_verified", "verdict": verdict,
                "with_fix": {"exit_code": with_fix["exit_code"],
                             "output": str(with_fix.get("output") or "")[-OUTPUT_CHARS:]},
                "without_fix": {"exit_code": without_fix["exit_code"],
                                "output": str(without_fix.get("output") or "")[-OUTPUT_CHARS:]},
                "note": "Check that the test fails without the fix for the reason the problem describes, not "
                        "because of something unrelated, such as calling a function only the fix adds."}
