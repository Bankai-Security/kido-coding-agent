"""Why a task passed or failed, beyond the grader's verdict: localization, reproduction and failure modes.

Computed on the host after grading, from data the agent never sees (the reference fix), so they measure Kido
without helping it:

- Localization: did Kido change the files the reference fix changes, and the same region of them (the
  dataset's vulnerable function for PatchEval; lines near the reference's changed lines for SWE-bench)?
- Reproduction: did a check run, and fail, before Kido's first edit (``diagnostics`` in each record)?
- Failure mode of each failed task: no patch, out of budget, compile error, wrong spot or wrong fix.
"""

import re

from kido.tools.guard import is_test_file

# SWE-bench has no function ranges; a change within this many lines of a reference change counts as the
# same region.
NEAR_LINES = 8
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def touched_lines(diff):
    """``{path: set of original line numbers}`` that a unified diff removes, or inserts before."""
    touched, path, old, header, replacing = {}, None, 0, True, False
    for line in (diff or "").splitlines():
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("--- "):
            continue
        elif header and line.startswith("+++ "):
            target = line[4:].strip()
            path = None if target == "/dev/null" else re.sub(r"^b/", "", target)
            if path is not None:
                touched.setdefault(path, set())
        elif line.startswith("@@"):
            header, replacing = False, False
            match = HUNK.match(line)
            old = int(match.group(1)) if match else 0
        elif path is None:
            continue
        elif line.startswith("-"):
            touched[path].add(old)
            old += 1
            replacing = True
        elif line.startswith("+"):
            if not replacing:  # a pure insertion: it goes before the next original line
                touched[path].add(max(old, 1))
        elif not line.startswith("\\"):
            old += 1
            replacing = False
    return touched


def reference_from_functions(functions):
    """``{path: [(start, end)]}`` from PatchEval's ``vul_func`` entries."""
    regions = {}
    for item in functions or []:
        if item.get("file_path") and item.get("start_line"):
            regions.setdefault(item["file_path"], []).append((int(item["start_line"]),
                                                               int(item.get("end_line") or item["start_line"])))
    return regions


def reference_from_patch(patch):
    """``{path: [(line - NEAR_LINES, line + NEAR_LINES)]}`` around each line a reference patch changes."""
    return {path: [(max(1, n - NEAR_LINES), n + NEAR_LINES) for n in sorted(lines)]
            for path, lines in touched_lines(patch).items() if lines and not is_test_file(path)}


def _same_file(a, b):
    a, b = a.strip("/"), b.strip("/")
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def localization(reference, diff):
    """``{reference_files, file_hit, region_hit}`` comparing Kido's diff with the reference regions, or None."""
    if not reference:
        return None
    kido = {path: lines for path, lines in touched_lines(diff).items() if not is_test_file(path)}
    file_hit = region_hit = False
    for ref_path, ranges in reference.items():
        for path, lines in kido.items():
            if _same_file(path, ref_path):
                file_hit = True
                region_hit = region_hit or any(start <= n <= end for n in lines for start, end in ranges)
    return {"reference_files": sorted(reference), "file_hit": file_hit, "region_hit": region_hit}


def failure_mode(record):
    """Why a scored task failed, or None when it passed."""
    if record.get("passed"):
        return None
    status = record.get("status")
    if not record.get("patch"):
        return "out_of_budget" if status == "budget_exhausted" else "no_patch"
    if record.get("category") == "apply_fail":
        return "patch_did_not_apply"
    if (record.get("build_check") or {}).get("status") == "broken" or record.get("category") == "compilation_fail":
        return "compile_error"
    located = record.get("localization")
    if located is not None and not located.get("file_hit"):
        return "wrong_spot"
    if status == "budget_exhausted":
        return "out_of_budget"
    return "wrong_fix" if located is not None else "wrong_fix_or_spot"


def summarize(records):
    """Diagnostic rates over scored records, for summary.json."""
    measured = [r["localization"] for r in records if r.get("localization")]
    with_commands = [r for r in records if (r.get("diagnostics") or {}).get("edited") is not None
                     and r.get("commands_run")]
    modes = {}
    for record in records:
        mode = failure_mode(record)
        if mode:
            modes[mode] = modes.get(mode, 0) + 1
    rate = lambda hits, total: round(hits / total, 4) if total else None  # noqa: E731
    return {
        "localization_measured": len(measured),
        "file_hit_rate": rate(sum(m["file_hit"] for m in measured), len(measured)),
        "region_hit_rate": rate(sum(m["region_hit"] for m in measured), len(measured)),
        "runs_with_commands": len(with_commands),
        "checked_before_edit_rate": rate(sum((r["diagnostics"] or {}).get("checked_before_edit", False)
                                             for r in with_commands), len(with_commands)),
        "reproduction_rate": rate(sum((r["diagnostics"] or {}).get("reproduced_before_edit", False)
                                      for r in with_commands), len(with_commands)),
        "build_broken": sum(1 for r in records if (r.get("build_check") or {}).get("status") == "broken"),
        "failure_modes": dict(sorted(modes.items(), key=lambda item: -item[1])),
    }
