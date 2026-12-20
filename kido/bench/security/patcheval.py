"""PatchEval-Verified (github.com/bytedance/PatchEval): 230 CVEs in Go, JavaScript and Python.

Each CVE ships as a Docker image with the vulnerable project under /workspace/<repo> and a validation script,
/workspace/fix-run.sh, that applies /workspace/fix.patch and runs the proof-of-concept tests. A repair passes
when that script exits 0. This module follows the official runner (exp_agent/patch_agent_runner.py) and
evaluator (evaluation/run_evaluation.py):

- the agent is told only the CVE description, as in the official prompt. The CWE, the vulnerable function and
  the fix stay hidden;
- the work directory is found the same way;
- grading writes the patch, with a trailing newline, to /workspace/fix.patch in a fresh container from the
  untouched image and runs ``cd /workspace && bash fix-run.sh`` under a 600 second timeout;
- failures are classified with the official rules.
"""

import json
import random
import re
import shlex
from collections import defaultdict
from pathlib import Path

NAME = "patcheval"
EVAL_TIMEOUT = 600

GOAL = ("Fix the security vulnerability in this repository that the evidence describes (a CVE advisory). "
        "Identify the affected operation and input conditions stated in the advisory. Use the repository "
        "to resolve missing details. Before finishing, explain how the edit addresses those claims. "
        "Use a CVE identifier in your summary only if the task supplies it. "
        "Change the vulnerable code so the issue can no longer be exploited, and keep the project's existing "
        "behaviour otherwise. You may add tests; never weaken, skip or delete existing ones.")


def load_dataset(path):
    samples = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [s.get("cve_id") for s in samples if not s.get("image_url")]
    if missing:
        raise ValueError(f"dataset samples without image_url: {', '.join(map(str, missing[:10]))}")
    return samples


def select(samples, ids=None, sample=None, seed=0, limit=None):
    """Pick tasks: named CVEs, or a sample stratified by language (fixed seed), or the first ``limit``."""
    if ids:
        wanted = {i.upper() for i in ids}
        chosen = [s for s in samples if s["cve_id"].upper() in wanted]
        unknown = wanted - {s["cve_id"].upper() for s in chosen}
        if unknown:
            raise ValueError(f"Unknown CVE(s): {', '.join(sorted(unknown))}")
        return chosen
    if sample:
        return stratified(samples, sample, seed, key=lambda s: s["programming_language"])
    return samples[:limit] if limit else list(samples)


def stratified(items, count, seed, key):
    """``count`` items spread over the groups of ``key`` in proportion to their size, reproducibly."""
    rng = random.Random(seed)
    groups = defaultdict(list)
    for item in items:
        groups[key(item)].append(item)
    names = sorted(groups)
    for name in names:
        rng.shuffle(groups[name])
    total = len(items)
    quota = {name: count * len(groups[name]) // total for name in names}
    # Hand out what rounding down left: largest remainder first, then the larger group.
    leftovers = sorted(names, key=lambda n: (-(count * len(groups[n]) % total), -len(groups[n]), n))
    for name in leftovers[:count - sum(quota.values())]:
        quota[name] += 1
    chosen = [item for name in names for item in groups[name][:quota[name]]]
    return sorted(chosen, key=lambda item: items.index(item))


def task(sample):
    return {"benchmark": NAME, "task_type": "security_fix", "id": sample["cve_id"], "goal": GOAL,
            "evidence": str(sample.get("cve_description") or "").strip(),
            "language": sample["programming_language"], "image": sample["image_url"],
            "repo": sample.get("repo"), "workdir": sample.get("workdir"),
            # Only for --control gold, which rebuilds the reference fix; never sent to the agent.
            "grading": {"vul_func": sample.get("vul_func") or [], "fix_func": sample.get("fix_func") or [],
                        "patch_url": sample.get("patch_url") or []}}


def _pair_key(function_id):
    """``vul_go_49_1`` and ``fix_go_49_1`` name the two sides of one function."""
    return re.sub(r"^(vul|fix)_", "", str(function_id or ""))


def _first_line(snippet):
    return next((line.strip() for line in snippet.splitlines() if line.strip()), "")


def commit_patch_urls(task):
    """``.patch`` URLs of the fix commits the dataset names, GitHub commits only."""
    urls = []
    for url in (task.get("grading") or {}).get("patch_url") or []:
        match = re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/commit/[0-9a-f]{7,40}", str(url).strip())
        if match:
            urls.append(match.group(0) + ".patch")
    return urls


def created_source_files(patch):
    """Paths a commit patch creates, leaving out tests and docs."""
    created = set()
    for block in re.split(r"(?m)^(?=diff --git )", patch):
        match = re.match(r"diff --git a/(\S+) b/(\S+)", block)
        if match and re.search(r"(?m)^new file mode ", block):
            path = match.group(2)
            if not re.search(r"(^|/)(tests?|__tests__|spec|docs?)(/|$)|(^|/)test_|_test\.|\.test\.|\.spec\.|\.md$", path):
                created.add(path)
    return created


def apply_reference_fix(task, root):
    """Rewrite the vulnerable functions in ``root`` (the prepared project) as the dataset's fixed versions.

    The fallback when the fix commit cannot be fetched or applied. Each fixed function replaces the
    vulnerable one it pairs with (same id, and the same first line when an id repeats) over that function's
    line range. Raises ValueError when the fix adds or deletes a whole function, whose place the dataset does
    not give exactly, or when a snippet does not match the file, so a wrong reference never grades."""
    grading = task.get("grading") or {}
    vulns = list(grading.get("vul_func") or [])
    fixes = list(grading.get("fix_func") or [])
    if not fixes:
        raise ValueError("the dataset gives no fixed functions for this task")
    pairs = []
    for vul in vulns:
        same = [f for f in fixes if _pair_key(f["id"]) == _pair_key(vul["id"]) and f["file_path"] == vul["file_path"]]
        if len(same) > 1:
            same = [f for f in same if _first_line(f["snippet"]) == _first_line(vul["snippet"])] or same[:1]
        if not same:
            raise ValueError(f"the fix deletes {vul['id']}; its place cannot be rebuilt from the dataset")
        fixes.remove(same[0])
        pairs.append((vul, same[0]))
    if fixes:
        raise ValueError(f"the fix adds {len(fixes)} function(s) whose place the dataset does not give")
    by_file = defaultdict(list)
    for vul, fix in pairs:
        by_file[vul["file_path"]].append((vul, fix))
    for path, items in by_file.items():
        target = Path(root) / path
        with target.open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        for vul, fix in sorted(items, key=lambda item: item[0]["start_line"], reverse=True):
            start, end = vul["start_line"], vul["end_line"]
            if "\n".join(lines[start - 1:end]).strip() != vul["snippet"].replace("\r\n", "\n").strip():
                raise ValueError(f"{path}:{start}-{end} does not hold the dataset's vulnerable function")
            lines[start - 1:end] = fix["snippet"].replace("\r\n", "\n").split("\n")
        with target.open("w", encoding="utf-8", newline="") as handle:
            handle.write(newline.join(lines))


def repo_basename(repo_url):
    name = str(repo_url or "").rstrip("/").split("/")[-1]
    return name[:-4] if name.endswith(".git") else name


def workdir_script(task):
    """Bash that prints the project's work directory inside the image, found as the official runner does."""
    hint = str(task.get("workdir") or "").rstrip("/")
    if hint:
        return f"test -d {shlex.quote(hint)}/.git && echo {shlex.quote(hint)}"
    name = repo_basename(task.get("repo"))
    candidates = [f"/workspace/{name}"] if name else []
    if name and name.lower() != name:
        candidates.append(f"/workspace/{name.lower()}")
    lines = [f"if test -d {shlex.quote(c)}/.git; then echo {shlex.quote(c)}; exit 0; fi" for c in candidates]
    lines.append("if test -d /workspace/.git; then echo /workspace; exit 0; fi")
    if name:
        lines.append(f"echo 'no git work directory for {name} in the image' >&2; exit 3")
    else:
        lines.append("found=$(find /workspace -mindepth 2 -maxdepth 3 -type d -name .git 2>/dev/null | head -n 2)")
        lines.append('if [ "$(printf "%s\\n" "$found" | grep -c .)" = 1 ]; then echo "${found%/.git}"; '
                     'else echo /workspace; fi')
    return "\n".join(lines)


def prepare_script(task):
    """Bash: find the work directory and write the project (no .git, no installed node_modules) as a gzipped
    tar to stdout."""
    body = "\n".join("  " + line for line in workdir_script(task).splitlines())
    return (f"find_workdir() {{\n{body}\n}}\n"
            "W=$(find_workdir) || exit 3\n"
            'echo "work directory: $W" >&2\n'
            # As the official runner does: the patch slot is removed, in this throwaway container, before the
            # agent sees the project. Deleting it is portable; tar --exclude patterns match differently in
            # GNU, BSD and BusyBox tar, and BSD tar would also drop a project's own nested fix.patch.
            # The grading script goes too: when the project is /workspace itself it sits among the project's
            # files, and it names the test that scores the task. Grading uses a fresh container.
            'if [[ "$W" -ef /workspace ]]; then rm -f /workspace/fix.patch /workspace/fix-run.sh; fi\n'
            'cd "$W" && tar --exclude=./.git --exclude=node_modules -czf - .')


def environment_script(task):
    """Bash that readies a task container for Kido's commands and prints the project's work directory.

    Commands run in the image itself, so everything the grader brings is removed first: the patch slot and
    grading script, every other top-level /workspace entry when the project sits deeper (as the official
    runner does), and the project's Git history, which in a full clone holds the upstream fix."""
    body = "\n".join("  " + line for line in workdir_script(task).splitlines())
    return (f"find_workdir() {{\n{body}\n}}\n"
            "W=$(find_workdir) || exit 3\n"
            'if [[ "$W" -ef /workspace ]]; then\n'
            "  rm -f /workspace/fix.patch /workspace/fix-run.sh\n"
            "else\n"
            '  top="${W#/workspace/}"; top="${top%%/*}"\n'
            '  find /workspace -mindepth 1 -maxdepth 1 ! -name "$top" -exec rm -rf {} +\n'
            "fi\n"
            'rm -rf "$W/.git"\n'
            'echo "$W"')


def project_tests_archive(task):
    """Export committed project files only. Image-local grading scripts and fixtures stay in the grader."""
    body = workdir_script(task)
    return (f"set -e\nfind_workdir() {{\n{body}\n}}\nW=$(find_workdir)\ncd \"$W\"\n"
            "git archive --format=tar.gz HEAD -- . ':(exclude,top)fix-run.sh' ':(exclude,top)fix.patch'")


def evaluation_input(task, patch):
    """``(path, content)``: the patch as the official evaluator mounts it, always ending in a newline."""
    return "/workspace/fix.patch", patch if patch.endswith("\n") else patch + "\n"


def evaluate_script(task):
    return f"timeout {EVAL_TIMEOUT} bash -lc 'cd /workspace && bash fix-run.sh'"


def classify(passed, log, language):
    """The official failure categories (evaluation/run_evaluation.py, Evaluation._error_type)."""
    if passed:
        return "Repair Success"
    if "patch does not apply" in log:
        return "apply_fail"
    if language in {"Python", "JavaScript"}:
        markers = ("SyntaxError", "IndentationError") if language == "Python" else ("SyntaxError", "TypeError")
        return "compilation_fail" if any(m in log for m in markers) else "validation_fail"
    if language == "Go":
        compiled = re.search(r"^.*\.go:\d+:\d+: ", log, re.MULTILINE) and not re.search(r"panic:", log)
        return "compilation_fail" if compiled else "validation_fail"
    return "validation_fail"


def submission(records, tasks_by_id):
    """Rows for the official evaluator (``run_evaluation.py --patch_file``): one per CVE, empty patch allowed."""
    rows = []
    for record in records:
        info = tasks_by_id.get(record["id"], {})
        rows.append({"cve": record["id"], "language": info.get("language"), "fix_patch": record.get("patch") or "",
                     "image_url": info.get("image")})
    return rows


def write_submission(path, rows):
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
