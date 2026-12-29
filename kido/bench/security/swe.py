"""SWE-bench (Verified by default): resolve a GitHub issue in a Python repository, graded by the official harness.

Grading follows ``swebench.harness``: the patch is applied in a fresh container of the instance's image with
the harness's own fallback chain, the instance's eval script runs the tests, and ``get_eval_report`` decides
whether FAIL_TO_PASS now pass and PASS_TO_PASS still do. Needs the official package (``pip install swebench``,
version 5 or later: instances carry their image, eval script and log parser).

Kido works on /testbed without its Git history, which in the image's clone can reach the upstream fix. Test
files Kido changes or adds are dropped from the submitted patch: the eval script applies the benchmark's own
test patch, which an edited test file could conflict with, and Kido's tests are not what is graded.
"""

import base64
import json
import re
import shlex
import tempfile
from pathlib import Path

from kido.bench.security.patcheval import stratified
from kido.tools.guard import is_test_file

NAME = "swebench"
DEFAULT_DATASET = "SWE-bench/SWE-bench_Verified"
WORKDIR = "/testbed"
PATCH_PATH = "/tmp/patch.diff"
EVAL_TIMEOUT = 1800
# The harness's chain (swebench.harness.run_evaluation.GIT_APPLY_CMDS), each from a clean tree.
APPLY_COMMANDS = ("git apply --verbose", "git apply --verbose --3way", "git apply --verbose --reject",
                  "patch --batch --forward --fuzz=5 -p1 -i")
APPLY_PASS = ">>>>> Applied Patch"
APPLY_FAIL = ">>>>> Patch Apply Failed"

GOAL = ("Resolve the GitHub issue in the evidence for this repository. Change the code so the behaviour the issue "
        "asks for works, without breaking existing behaviour. You may add tests to check your change; they are "
        "not part of the submitted patch, and existing tests must not be weakened.")


def load_dataset(name=DEFAULT_DATASET, split="test"):
    """Instances from Hugging Face or a local .json, .jsonl or .parquet file, via the official loader."""
    try:
        from swebench.harness.utils import load_swebench_dataset
    except ImportError as error:
        raise SystemExit("SWE-bench needs the official package: pip install 'swebench>=5'") from error
    rows = [dict(row) for row in load_swebench_dataset(name, split)]
    missing = [r["instance_id"] for r in rows if not r.get("eval_script") or not r.get("log_parser")]
    if missing:
        raise ValueError(f"{len(missing)} instance(s) lack eval_script/log_parser (for example {missing[0]}): use a "
                         "dataset export for swebench 5 or later")
    return rows


def select(samples, ids=None, sample=None, seed=0, limit=None):
    """Named instances, or a sample stratified by repository (fixed seed), or the first ``limit``."""
    if ids:
        wanted = set(ids)
        chosen = [s for s in samples if s["instance_id"] in wanted]
        unknown = wanted - {s["instance_id"] for s in chosen}
        if unknown:
            raise ValueError(f"Unknown instance(s): {', '.join(sorted(unknown))}")
        return chosen
    if sample:
        return stratified(samples, sample, seed, key=lambda s: s["repo"])
    return samples[:limit] if limit else list(samples)


def image_of(sample):
    if sample.get("image"):
        return sample["image"]
    key = f"sweb.eval.x86_64.{sample['instance_id']}:latest".lower()
    return f"swebench/{key}".replace("__", "_1776_")


GRADING_KEYS = ("instance_id", "repo", "version", "FAIL_TO_PASS", "PASS_TO_PASS", "log_parser", "eval_type",
                "eval_script", "patch", "image_assets")


def task(sample):
    """A run task. ``grading`` (tests, eval script and reference patch) never reaches the agent container."""
    return {"benchmark": NAME, "task_type": "bug_fix", "id": sample["instance_id"], "goal": GOAL,
            "evidence": str(sample.get("problem_statement") or "").strip(), "language": "Python",
            "image": image_of(sample), "repo": sample.get("repo"),
            "grading": {key: sample.get(key) for key in GRADING_KEYS if sample.get(key) is not None}}


def prepare_script(task):
    """Bash: the project in /testbed, without Git history, as a gzipped tar on stdout."""
    return f"cd {WORKDIR} && tar --exclude=./.git -czf - ."


def environment_script(task):
    """Bash that readies a task container for Kido's commands and prints the work directory."""
    return f'rm -rf {WORKDIR}/.git && echo {WORKDIR}'


def gold_script(task):
    patch = task["grading"].get("patch") or ""
    return f"echo {base64.b64encode(patch.encode()).decode()} | base64 -d"


def strip_tests(patch):
    """The patch without changes to test files. Returns ``(patch, dropped paths)``."""
    kept, dropped = [], []
    for block in re.split(r"(?m)^(?=diff --git )", patch or ""):
        match = re.match(r"diff --git a/(\S+) b/(\S+)", block)
        if match and (is_test_file(match.group(1)) or is_test_file(match.group(2))):
            dropped.append(match.group(2))
            continue
        kept.append(block)
    return "".join(kept), dropped


def evaluation_input(task, patch):
    return PATCH_PATH, patch if patch.endswith("\n") else patch + "\n"


def evaluate_script(task):
    """Bash for a fresh container: apply the patch as the harness does, then run the instance's eval script."""
    from swebench.harness.utils import make_test_spec

    spec = make_test_spec({**task["grading"], "image": task["image"]})
    attempts = []
    for number, command in enumerate(APPLY_COMMANDS):
        reset = "git checkout -- . >/dev/null 2>&1; git clean -fd >/dev/null 2>&1; " if number else ""
        attempts.append(f"{reset}if {command} {PATCH_PATH}; then echo {shlex.quote(APPLY_PASS)}; applied=1; fi")
    apply = "\n".join(f'if [ -z "$applied" ]; then {line}; fi' for line in attempts)
    script = base64.b64encode(spec.eval_script.encode()).decode()
    return (f"cd {WORKDIR}\napplied=\n{apply}\n"
            f'if [ -z "$applied" ] && git apply --check --reverse {PATCH_PATH} 2>/dev/null; then '
            f"echo {shlex.quote(APPLY_PASS)}; applied=1; fi\n"
            f'if [ -z "$applied" ]; then echo {shlex.quote(APPLY_FAIL)}; exit 1; fi\n'
            f"echo {script} | base64 -d > /tmp/eval.sh\n"
            f"timeout {EVAL_TIMEOUT} bash /tmp/eval.sh 2>&1")


def grade(task, patch, log):
    """``(resolved, category)`` from the official report over the grading run's log."""
    from swebench.harness.grading import get_eval_report
    from swebench.harness.utils import make_test_spec

    spec = make_test_spec({**task["grading"], "image": task["image"]})
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "test_output.txt"
        path.write_text(log, encoding="utf-8")
        report = get_eval_report(spec, {"instance_id": task["id"], "model_name_or_path": "kido",
                                        "model_patch": patch}, str(path), include_tests_status=False)
    outcome = report[task["id"]]
    if outcome.get("resolved"):
        return True, "resolved"
    if APPLY_FAIL in log or not outcome.get("patch_successfully_applied"):
        return False, "infra_failure" if outcome.get("infra_failure") else (
            "apply_fail" if APPLY_FAIL in log else "no_test_results")
    return False, "unresolved"


def submission(records):
    """Predictions in the harness's format (``run_evaluation --predictions_path``)."""
    return [{"instance_id": r["id"], "model_name_or_path": "kido", "model_patch": r.get("patch") or ""}
            for r in records]


def write_submission(path, rows):
    Path(path).write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
