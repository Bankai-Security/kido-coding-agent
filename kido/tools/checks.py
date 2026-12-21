"""add_check: standalone scripts that judge a fix, kept outside the repository.

A regression test lives in the project's suite and is graded by nobody but Kido. A check is a script the
agent writes to show the problem from outside: a reproduction that fails while the problem exists and passes
once it is fixed, or, for a security fix, a bypass check that tries variants of the attack (other encodings,
paths and payloads) the fix must also stop. Each check is run with the fix and with the non-test changes
undone, like verify_regression_test, and is saved only if it fails without the fix and passes with it. For a
bypass check that proves it attacks the actual problem: a check that only looks for one fix's error message
would pass on the original code no more than it passes on another, correct fix, and it would sink that fix.

The point is several attempts: every attempt's checks are run against every other attempt's fix (see
``kido.api.pooled_tests``). A fix that another attempt's bypass check gets through ranks below the fixes it
does not, which catches the usual failure of security fixes: stopping the reported exploit but not a variant.

The script travels inside the command (a heredoc into /tmp/kido-checks), so a check runs the same anywhere the
executor runs, with nothing written to the workspace.
"""

import re

from kido.tools.base import BaseTool
from kido.tools.guard import is_test_file
from kido.tools.regression import (OUTPUT_CHARS, STAND_IN_NOTE, _timeout, net_changes, original_files, run_once,
                                   stand_ins)

CHECK_DIR = "/tmp/kido-checks"
MAX_CHECKS = 4
EOF_MARK = "KIDO_CHECK_EOF"
KINDS = ("reproduction", "bypass")


def check_command(script, run, filename):
    """One shell command that writes ``script`` to a file under CHECK_DIR and runs ``run`` on it."""
    path = f"{CHECK_DIR}/{filename}"
    return f"mkdir -p {CHECK_DIR} && cat > {path} <<'{EOF_MARK}'\n{script.rstrip()}\n{EOF_MARK}\n" + run.replace(
        "{script}", path)


class AddCheckTool(BaseTool):
    name = "add_check"
    description = ("Save a standalone check script that judges a fix (it stays outside the repository). kind "
                   "'reproduction': fails while the problem exists, passes once fixed. kind 'bypass' (security "
                   "fixes): tries variants of the attack your fix must also stop, and passes only if all are "
                   "stopped. Both kinds must fail without your fix, so test what the attack achieves (for example that "
                   "no file outside the base directory was read), never the wording of an error. script: the file's content; run: the command, with {script} where its path goes "
                   "(e.g. 'python {script}'), run from the project root; filename: e.g. repro.py. It runs with "
                   "your fix and with your changes undone. Checks from other attempts judge your fix too")
    parameters = {"type": "object", "properties": {
        "kind": {"type": "string", "enum": list(KINDS)}, "script": {"type": "string"}, "run": {"type": "string"},
        "filename": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["kind", "script", "run"]}

    def __init__(self, executor, changes, workspace):
        self.executor, self.changes, self.workspace = executor, changes, workspace
        self.checks = []  # the checks saved in this run, newest last

    def verified(self, kind=None):
        return [c for c in self.checks if c["verified"] and (kind is None or c["kind"] == kind)]

    def execute(self, kind=None, script=None, run=None, filename=None, timeout=None):
        if kind not in KINDS:
            raise ValueError("kind must be 'reproduction' or 'bypass'")
        if not isinstance(script, str) or not script.strip():
            raise ValueError("script must be the check's file content")
        if not isinstance(run, str) or "{script}" not in run:
            raise ValueError("run must be the command that runs the script, with {script} where its path goes")
        if re.search(rf"(?m)^{EOF_MARK}$", script):
            raise ValueError(f"script must not contain a line '{EOF_MARK}'")
        filename = str(filename or f"{kind}.check").strip()
        if not re.fullmatch(r"[\w.-]{1,64}", filename):
            raise ValueError("filename must be a plain file name such as repro.py")
        timeout = _timeout(timeout)
        sources = [(p, before) for p, before in net_changes(self.changes, self.workspace) if not is_test_file(p)]
        if not sources:
            return {"status": "failed", "error": "No non-test file is changed yet: make your fix first, so the check "
                                                 "can be run with it and without it"}
        command = check_command(script, run, f"{len(self.checks) + 1}-{filename}")
        with_fix, error = run_once(self.executor, command, timeout)
        if error:
            return {"status": "failed", "error": f"The check did not run with the fix: {error}"}
        with original_files(self.workspace, sources):
            without_fix, error = run_once(self.executor, command, timeout)
        if error:
            return {"status": "failed", "error": f"The check did not run without the fix: {error}"}
        passes_with = with_fix["exit_code"] == 0 and not with_fix.get("timed_out")
        fails_without = without_fix["exit_code"] != 0 and not without_fix.get("timed_out")
        verified = passes_with and fails_without
        if kind == "reproduction":
            verdict = ("It fails without your fix and passes with it." if verified else
                       "It does not pass with your fix." if not passes_with else
                       "It passes without your fix too, so it does not reproduce the problem.")
        else:
            verdict = ("It gets through the original code, and your fix stops every variant it tries." if verified else
                       "A variant gets through your fix: extend the fix, then save the check again." if not passes_with
                       else "It passes on the original code too, so it does not show the attack working. Make it "
                            "check what the attack achieves (the file read, the command run, the query changed), "
                            "not the wording of an error.")
        entry = {"kind": kind, "command": command, "verified": verified, "exit_with_fix": with_fix["exit_code"],
                 "exit_without_fix": without_fix["exit_code"]}
        notes = [] if verified else ["Not saved. Fix the check or the code and call add_check again."]
        if stand_ins(script, run):
            entry["stand_ins"] = True
            notes.append(STAND_IN_NOTE)
        if verified:
            # Keep the newest MAX_CHECKS; a saved check is what other attempts are judged by.
            self.checks = [c for c in self.checks if c["verified"]][-(MAX_CHECKS - 1):]
            self.checks.append(entry)
        return {"status": "verified" if verified else "not_verified", "kind": kind, "verdict": verdict,
                "with_fix": {"exit_code": with_fix["exit_code"],
                             "output": str(with_fix.get("output") or "")[-OUTPUT_CHARS:]},
                "without_fix": {"exit_code": without_fix["exit_code"],
                                "output": str(without_fix.get("output") or "")[-OUTPUT_CHARS:]},
                **({"note": " ".join(notes)} if notes else {})}
