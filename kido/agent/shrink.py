"""Drop the parts of a finished fix that its own proofs do not need.

Agents leave extra edits behind: a debugging tweak, a refactor next to the fix, a defensive check elsewhere.
They break unrelated tests (SWE-bench's PASS_TO_PASS) and make the diff harder to review. Here each changed
hunk of the non-test files is undone in turn, and stays undone if every proof still passes: the verified
regression test and the verified reproduction and bypass checks, each of which failed on the original code
and passed with the fix. A hunk whose removal breaks one of them is part of the fix and goes back.

No model calls; only the proofs are rerun, within a fixed number of command runs. Without a verified proof
nothing is removed, since nothing could show the smaller fix still works. Test files are never touched.
"""

import difflib
import time

from kido.tools.guard import is_test_file
from kido.tools.regression import DEFAULT_TIMEOUT, run_once
from kido.tools.syntax import check_syntax

MAX_SHRINK_RUNS = 24
MAX_SHRINK_SECONDS = 900  # Java proofs take minutes each; the fix is already done


def hunks(before, after):
    """The changed regions between two texts, as difflib opcodes over lines."""
    old, new = before.splitlines(True), after.splitlines(True)
    return old, new, [op for op in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
                      if op[0] != "equal"]


def without_hunk(before, after, index):
    """``after`` with its ``index``-th changed region put back as in ``before``."""
    old, new, changed = hunks(before, after)
    target = changed[index]
    out = []
    for op in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        tag, i1, i2, j1, j2 = op
        out.extend(old[i1:i2] if op == target else new[j1:j2])
    return "".join(out)


def proofs(regression=None, checks=None):
    """Commands that showed the problem and its fix: the verified regression test and checks."""
    commands = []
    if regression and regression.get("verified") and regression.get("command"):
        commands.append(regression["command"])
    for check in checks or []:
        if check.get("verified") and check.get("command"):
            commands.append(check["command"])
    return list(dict.fromkeys(commands))


def _passes(executor, commands, budget):
    for command in commands:
        if budget["runs"] <= 0 or time.monotonic() > budget["deadline"]:
            return None
        budget["runs"] -= 1
        result, error = run_once(executor, command, DEFAULT_TIMEOUT)
        if error or result["exit_code"] != 0 or result.get("timed_out"):
            return False
    return True


def shrink_patch(workspace, changes, executor, commands, max_runs=MAX_SHRINK_RUNS, max_seconds=MAX_SHRINK_SECONDS):
    """Undo every hunk the proofs do not need. ``changes`` is ``collect_changes`` output.

    Returns ``{"removed": [{"path", "lines"}], "runs", "status"}``; the files on disk are the shrunk fix.
    status: ``shrunk``, ``unchanged``, ``no_proof`` or ``proof_failed`` (the proofs fail on the fix as it is,
    so nothing is judged by them)."""
    if not commands:
        return {"status": "no_proof", "removed": [], "runs": 0}
    budget = {"runs": max_runs, "deadline": time.monotonic() + max_seconds}
    if not _passes(executor, commands, budget):
        return {"status": "proof_failed", "removed": [], "runs": max_runs - budget["runs"]}
    removed = []
    editable = [c for c in changes if c.get("op") == "modify" and c.get("before") is not None
                and not is_test_file(c["path"])]
    if sum(len(hunks(c["before"], c.get("after") or "")[2]) for c in editable) <= 1:
        return {"status": "unchanged", "removed": [], "runs": max_runs - budget["runs"]}  # one hunk is the fix
    for change in editable:
        path, before = change["path"], change["before"]
        target = workspace.resolve(path)
        try:
            current = target.read_bytes().decode("utf-8")  # bytes, so line endings stay as they are
        except (OSError, UnicodeError):
            continue
        index = len(hunks(before, current)[2]) - 1
        while index >= 0 and budget["runs"] > 0:
            first, last = hunks(before, current)[2][index][3:5]
            candidate = without_hunk(before, current, index)
            if check_syntax(path, candidate)["ok"]:
                target.write_bytes(candidate.encode("utf-8"))
                verdict = _passes(executor, commands, budget)
                if verdict:
                    removed.append({"path": path, "lines": f"{first + 1}-{max(last, first + 1)}"})
                    current = candidate
                else:
                    target.write_bytes(current.encode("utf-8"))
                    if verdict is None:
                        break
            index -= 1
    return {"status": "shrunk" if removed else "unchanged", "removed": removed,
            "runs": max_runs - budget["runs"]}
