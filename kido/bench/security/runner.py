"""Run Kido on an external security benchmark and grade every patch with the benchmark's own check.

Each task goes through three steps, each in a short-lived container that is removed when the step ends:

1. prepare: copy the vulnerable project out of the benchmark image (no network, no Git history);
2. agent: Kido works on that copy in its own container, which can reach only the model API
   (or in this process with ``--local-agent``);
3. grade: the patch goes into a fresh container from the untouched benchmark image and the benchmark's
   validation runs there.

Results are appended to ``results.jsonl`` as each task finishes, so an interrupted run resumes where it
stopped. A run that errors (container, network, provider) is kept apart from the score, as in ``kido bench``.
"""

import json
import statistics
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from kido.bench.security import diagnose, patcheval, swe, vul4j

# Modal Sandbox list prices (USD, Dec 2026): CPU and memory are billed at 3x the Function rate.
# Used only for the per-task estimate in the report. Modal's dashboard is the real figure.
SANDBOX_CPU_PER_CORE_SECOND = 0.0000131 * 3
SANDBOX_MEMORY_PER_GIB_SECOND = 0.00000222 * 3

LOG_TAIL = 6000


class Bench:
    """What differs between benchmarks: scripts, container sizes and how a grading run is read."""

    name = None
    prepare_resources = {"cpu": 0.5, "memory": 1024, "timeout": 900, "network": False}
    eval_resources = {"cpu": 2, "memory": 4096, "timeout": 1200, "network": True}

    def prepare_script(self, task):
        raise NotImplementedError

    def gold_script(self, task):
        return None

    def evaluation_input(self, task, patch):
        raise NotImplementedError

    def evaluate_script(self, task):
        raise NotImplementedError

    def interpret(self, task, code, stdout, stderr, patch=""):
        """``(passed, category)`` from a grading run."""
        raise NotImplementedError

    def submitted_patch(self, task, patch):
        """``(patch to grade, notes for the record)``: what of Kido's diff the benchmark grades."""
        return patch, {}

    def write_submission(self, out_dir, records, tasks_by_id):
        raise NotImplementedError

    def reference_regions(self, task):
        """``{path: [(start, end)]}`` the reference fix changes, for localization metrics; None if unknown."""
        return None


class PatchEvalBench(Bench):
    name = patcheval.NAME

    def prepare_script(self, task):
        return patcheval.prepare_script(task)

    def reference_patch(self, task, tarball):
        """The dataset's fixed functions as a patch against the prepared project, built on this machine."""
        import tempfile
        from kido.bench.security import common
        from kido.bench.security.modal_backend import extract
        with tempfile.TemporaryDirectory() as temp:
            root = extract(tarball, Path(temp) / "repo")
            common.init_baseline(root)
            problems = []
            for url in patcheval.commit_patch_urls(task):  # the fix commit itself, when it applies here
                try:
                    patch_file = Path(temp) / "fix.patch"  # a file, not stdin: text pipes rewrite newlines on Windows
                    content = fetch_text(url)
                    patch_file.write_bytes(content.encode("utf-8"))
                    # Only the files the dataset names as fixed, plus source files the commit creates (a new
                    # helper module): a commit can also bump a version or touch files the image's copy of the
                    # project does not match.
                    fixed_files = sorted({f["file_path"] for f in (task.get("grading") or {}).get("fix_func") or []}
                                         | patcheval.created_source_files(content))
                    common._git(root, "apply", "--whitespace=nowarn", *[f"--include={f}" for f in fixed_files],
                                str(patch_file))
                except Exception as error:
                    problems.append(f"{url}: {(getattr(error, 'stderr', None) or str(error)).strip()[:300]}")
                    common._git(root, "checkout", "--", ".", check=False)
                    common._git(root, "clean", "-fdq", check=False)
            if not common.workspace_diff(root).strip():
                try:
                    patcheval.apply_reference_fix(task, root)
                except ValueError as error:
                    raise ValueError("; ".join(problems + [str(error)])) from None
            patch = common.workspace_diff(root)
        if not patch.strip():
            raise ValueError("the reference fix changes nothing")
        return patch

    def evaluation_input(self, task, patch):
        return patcheval.evaluation_input(task, patch)

    def evaluate_script(self, task):
        return patcheval.evaluate_script(task)

    def reference_regions(self, task):
        return diagnose.reference_from_functions((task.get("grading") or {}).get("vul_func"))

    def interpret(self, task, code, stdout, stderr, patch=""):
        passed = code == 0
        return passed, patcheval.classify(passed, stdout + "\n" + stderr, task.get("language"))

    def write_submission(self, out_dir, records, tasks_by_id):
        path = Path(out_dir) / "patcheval_patches.jsonl"
        patcheval.write_submission(path, patcheval.submission(records, tasks_by_id))
        return path


class Vul4JBench(Bench):
    name = vul4j.NAME
    # vul4j checkout may need to clone the project; Maven builds want memory.
    prepare_resources = {"cpu": 1, "memory": 2048, "timeout": 1200, "network": True}
    eval_resources = {"cpu": 2, "memory": 6144, "timeout": 2400, "network": True}

    def prepare_script(self, task):
        return vul4j.prepare_script(task)

    def gold_script(self, task):
        return vul4j.gold_script(task)

    def evaluation_input(self, task, patch):
        return vul4j.evaluation_input(task, patch)

    def evaluate_script(self, task):
        return vul4j.evaluate_script(task)

    def interpret(self, task, code, stdout, stderr, patch=""):
        if code != 0:
            return False, "EVALUATOR_ERROR"
        return vul4j.read_result(stdout)

    def write_submission(self, out_dir, records, tasks_by_id):
        path = Path(out_dir) / "vul4j_candidates.json"
        path.write_text(json.dumps(vul4j.submission(records), indent=2), encoding="utf-8")
        return path


class SWEBench(Bench):
    name = swe.NAME
    prepare_resources = {"cpu": 1, "memory": 2048, "timeout": 900, "network": False}
    eval_resources = {"cpu": 2, "memory": 8192, "timeout": swe.EVAL_TIMEOUT + 600, "network": False}

    def prepare_script(self, task):
        return swe.prepare_script(task)

    def gold_script(self, task):
        return swe.gold_script(task)

    def submitted_patch(self, task, patch):
        kept, dropped = swe.strip_tests(patch)
        return kept, ({"test_files_not_submitted": dropped} if dropped else {})

    def evaluation_input(self, task, patch):
        return swe.evaluation_input(task, patch)

    def evaluate_script(self, task):
        return swe.evaluate_script(task)

    def reference_regions(self, task):
        return diagnose.reference_from_patch((task.get("grading") or {}).get("patch"))

    def interpret(self, task, code, stdout, stderr, patch=""):
        return swe.grade(task, patch, stdout + "\n" + stderr)

    def write_submission(self, out_dir, records, tasks_by_id):
        path = Path(out_dir) / "swebench_predictions.jsonl"
        swe.write_submission(path, swe.submission(records))
        return path


BENCHES = {PatchEvalBench.name: PatchEvalBench, Vul4JBench.name: Vul4JBench, SWEBench.name: SWEBench}


class StepError(Exception):
    def __init__(self, phase, message):
        super().__init__(f"{phase}: {message}")
        self.phase = phase


def fetch_text(url, timeout=60):
    """GET a public text file (a fix commit's patch for --control gold)."""
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "kido-bench"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def sandbox_cost(seconds, cpu, memory_mib):
    return seconds * (cpu * SANDBOX_CPU_PER_CORE_SECOND + memory_mib / 1024 * SANDBOX_MEMORY_PER_GIB_SECOND)


def _tail(text, limit=LOG_TAIL):
    text = text if isinstance(text, str) else (text or b"").decode("utf-8", "replace")
    return text if len(text) <= limit else "…" + text[-limit:]


def load_records(out_dir):
    path = Path(out_dir) / "results.jsonl"
    if not path.is_file():
        return []
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            records[record["id"]] = record  # a later line (a retried task) replaces an earlier one
    return list(records.values())


# Modal spend held back for each task still running, until its own cost is known: about a 30-minute agent
# container plus preparing and grading. Replaced by 1.5x the mean of finished tasks once there are some.
MODAL_RESERVE_USD = 0.15


def check_resume_settings(out_dir, settings, control):
    """Refuse to resume a run directory whose finished tasks ran with or without commands when this run
    would do the other: one report would mix two setups. Commands became the default for PatchEval and
    SWE-bench, so an older directory needs --no-commands to resume."""
    previous_path = out_dir / "settings.json"
    if control or not previous_path.is_file() or not load_records(out_dir):
        return
    try:
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if previous.get("control"):
        return
    before, now = bool(previous.get("commands")), bool(settings.get("commands"))
    if before != now:
        raise SystemExit(f"{out_dir} holds results from runs {'with' if before else 'without'} commands; resume it "
                         f"with {'--commands' if before else '--no-commands'}, or use a new --out directory")


def run(bench, tasks, backend, out_dir, settings=None, concurrency=4, max_cost=None, control=None,
        retry_errors=False, log=print, max_modal_cost=None):
    """Run ``tasks`` and append one record per task to ``out_dir/results.jsonl``. Returns the report.

    ``max_cost`` caps model spend. ``max_modal_cost`` caps Modal spend, from Kido's estimate at list prices:
    a task starts only if the spend so far plus a reserve for every task still running, itself included,
    stays under it."""
    settings = settings or {}
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    check_resume_settings(out_dir, settings, control)
    (out_dir / "tasks.json").write_text(json.dumps(tasks, indent=2), encoding="utf-8")
    (out_dir / "settings.json").write_text(json.dumps({**settings, "benchmark": bench.name, "control": control},
                                                      indent=2), encoding="utf-8")
    done = {r["id"]: r for r in load_records(out_dir)}
    pending = [t for t in tasks if t["id"] not in done or (retry_errors and done[t["id"]].get("status") == "error")]
    if len(pending) < len(tasks):
        log(f"resuming: {len(tasks) - len(pending)} task(s) already done")
    spent = [sum(float((r.get("usage") or {}).get("cost_usd") or 0) for r in done.values())]
    modal = [sum(float(r.get("modal_usd_estimate") or 0) for r in done.values()), len(done)]
    running = [0]
    stopped = []
    lock = threading.Lock()
    results_path = out_dir / "results.jsonl"

    def over_budget():
        return max_cost is not None and spent[0] >= max_cost

    def reserve():
        return max(MODAL_RESERVE_USD, 1.5 * modal[0] / modal[1]) if modal[1] else MODAL_RESERVE_USD

    def one(task):
        with lock:
            if over_budget():
                return None
            if max_modal_cost is not None and modal[0] + (running[0] + 1) * reserve() > max_modal_cost:
                stopped.append(task["id"])
                return None
            running[0] += 1
        try:
            record = process(bench, task, backend, settings, control)
        finally:
            with lock:
                running[0] -= 1
        with lock:
            spent[0] += float((record.get("usage") or {}).get("cost_usd") or 0)
            modal[0] += float(record.get("modal_usd_estimate") or 0)
            modal[1] += 1
            with results_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        label = "ERROR" if record.get("status") == "error" else "PASS" if record.get("passed") else "FAIL"
        log(f"{task['id']}: {label} ({record.get('category') or record.get('error', '')[:160]}) "
            f"spent ${spent[0]:.4f} on the model, about ${modal[0]:.2f} on Modal")
        return record

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = [pool.submit(one, task) for task in pending]
        for future in as_completed(futures):
            future.result()
    if over_budget():
        log(f"stopped scheduling tasks: model spend ${spent[0]:.4f} reached the ${max_cost} cap")
    if stopped:
        log(f"stopped scheduling tasks: {len(stopped)} not started, to keep Modal spend (about "
            f"${modal[0]:.2f} so far) under the ${max_modal_cost} cap")
    return report(bench, out_dir)


def process(bench, task, backend, settings, control):
    record = {"id": task["id"], "benchmark": bench.name, "language": task.get("language")}
    if control:
        record["control"] = control
    modal_usd = 0.0
    started = time.monotonic()
    try:
        if control == "empty":
            record.update(status="control", patch="")
        elif control == "gold" and hasattr(bench, "reference_patch"):
            step = backend.execute(task["image"], bench.prepare_script(task), binary=True, **bench.prepare_resources)
            modal_usd += sandbox_cost(step["seconds"], bench.prepare_resources["cpu"], bench.prepare_resources["memory"])
            if step["code"] != 0 or not step["stdout"]:
                raise StepError("prepare", _tail(step["stderr"], 2000) or f"exit {step['code']}")
            try:
                patch = bench.reference_patch(task, step["stdout"])
            except (ValueError, OSError) as error:
                raise StepError("gold", str(error)) from error
            record.update(status="control", patch=patch)
        elif control == "gold":
            script = bench.gold_script(task)
            if script is None:
                raise StepError("gold", f"{bench.name} has no reference patch to check the grader with")
            step = backend.execute(task["image"], script, **bench.prepare_resources)
            modal_usd += sandbox_cost(step["seconds"], bench.prepare_resources["cpu"], bench.prepare_resources["memory"])
            if step["code"] != 0 or not step["stdout"].strip():
                raise StepError("gold", _tail(step["stderr"], 2000) or f"exit {step['code']}")
            record.update(status="control", patch=step["stdout"])
        else:
            step = backend.execute(task["image"], bench.prepare_script(task), binary=True, **bench.prepare_resources)
            modal_usd += sandbox_cost(step["seconds"], bench.prepare_resources["cpu"], bench.prepare_resources["memory"])
            if step["code"] != 0 or not step["stdout"]:
                raise StepError("prepare", _tail(step["stderr"], 2000) or f"exit {step['code']}")
            try:
                agent = backend.run_agent(task, step["stdout"], settings)
            except Exception as error:
                raise StepError("agent", f"{type(error).__name__}: {error}") from error
            modal_usd += agent.pop("sandbox_usd", 0.0)
            record.update(agent)
            if record.get("status") == "error":  # Kido's own error: the provider or IO failed, not the agent
                record.update(phase="agent", error=record.get("summary") or "Kido run failed")
        record["prepared_seconds"] = round(time.monotonic() - started, 2)
        patch = record.get("patch") or ""
        if patch and not control:
            patch, notes = bench.submitted_patch(task, patch)
            record.update(patch=patch, **notes)
        if not patch and not control:
            record.update(passed=False, category="no_patch")
        else:
            path, content = bench.evaluation_input(task, patch)
            step = backend.execute(task["image"], bench.evaluate_script(task), files={path: content},
                                   **bench.eval_resources)
            modal_usd += sandbox_cost(step["seconds"], bench.eval_resources["cpu"], bench.eval_resources["memory"])
            passed, category = bench.interpret(task, step["code"], step["stdout"], step["stderr"], patch=patch)
            record.update(passed=passed, category=category, eval_exit=step["code"], eval_seconds=round(step["seconds"], 2),
                          eval_log=_tail(step["stdout"] + "\n" + step["stderr"]))
        if not control:
            # Measured against the reference fix on the host; the agent never sees it.
            located = diagnose.localization(bench.reference_regions(task), record.get("diff") or record.get("patch"))
            if located is not None:
                record["localization"] = located
            record["failure_mode"] = diagnose.failure_mode(record)
    except Exception as error:  # one broken task must not stop the run
        phase = getattr(error, "phase", "run")
        record.update(status="error", phase=phase, error=f"{type(error).__name__}: {error}"[:4000], passed=False)
    record["seconds"] = round(time.monotonic() - started, 2)
    record["modal_usd_estimate"] = round(modal_usd, 5)
    return record


def report(bench, out_dir):
    """Score ``results.jsonl``, write ``summary.json`` and the official-format submission file."""
    out_dir = Path(out_dir)
    records = load_records(out_dir)
    tasks_path = out_dir / "tasks.json"
    tasks = json.loads(tasks_path.read_text(encoding="utf-8")) if tasks_path.is_file() else []
    tasks_by_id = {t["id"]: t for t in tasks}
    scored = [r for r in records if r.get("status") != "error"]
    passed = [r for r in scored if r.get("passed")]

    def median(values):
        values = [v for v in values if v is not None]
        return statistics.median(values) if values else None

    by_language = defaultdict(lambda: [0, 0])
    for record in scored:
        by_language[record.get("language") or "?"][1] += 1
        by_language[record.get("language") or "?"][0] += bool(record.get("passed"))
    usage = [r.get("usage") or {} for r in scored]
    model_cost = [u.get("cost_usd") for u in usage if u.get("cost_usd") is not None]
    summary = {
        "benchmark": bench.name,
        "tasks": len(tasks) or len(records),
        "finished": len(records),
        "errors": len(records) - len(scored),
        "scored": len(scored),
        "passed": len(passed),
        "pass_rate": round(len(passed) / len(scored), 4) if scored else 0.0,
        # Strict rate over every selected task: errors and unfinished tasks count as failures.
        "pass_rate_all": round(len(passed) / (len(tasks) or len(records)), 4) if (tasks or records) else 0.0,
        "by_language": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_language.items())},
        "categories": dict(Counter(r.get("category") for r in scored)),
        "kido_status": dict(Counter(r.get("status") for r in records)),
        "error_phases": dict(Counter(r.get("phase") for r in records if r.get("status") == "error")),
        "patch_submitted": sum(1 for r in scored if r.get("patch")),
        # Patches from runs that ran out of budget or gave up, and how many of them passed: subtract
        # these for the rate of finished runs only.
        "submitted_unfinished": sum(1 for r in scored if r.get("submitted_unfinished")),
        "passed_unfinished": sum(1 for r in passed if r.get("submitted_unfinished")),
        "model_cost_usd": round(sum(model_cost), 4),
        "model_cost_per_task_usd": round(sum(model_cost) / len(model_cost), 5) if model_cost else None,
        "cost_source": sorted({u.get("cost_source") for u in usage if u.get("cost_source")}),
        "modal_usd_estimate": round(sum(r.get("modal_usd_estimate") or 0 for r in records), 4),
        "median_prompt_tokens": median(u.get("prompt_tokens") for u in usage),
        "median_completion_tokens": median(u.get("completion_tokens") for u in usage),
        "median_cache_read_tokens": median(u.get("cache_read_tokens") for u in usage),
        "median_cache_hit_rate": median(u.get("cache_hit_rate") for u in usage),
        "budget_exhausted": sum(1 for r in scored if r.get("status") == "budget_exhausted"),
        "median_agent_seconds": median(r.get("agent_seconds") for r in scored),
        "median_task_seconds": median(r.get("seconds") for r in scored),
    }
    if not any(r.get("control") for r in records):
        summary["diagnostics"] = diagnose.summarize(scored)
    if any(r.get("control") for r in records):
        summary["control"] = sorted({r["control"] for r in records if r.get("control")})
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    bench.write_submission(out_dir, sorted(scored, key=lambda r: r["id"]), tasks_by_id)
    return summary


def format_summary(summary):
    lines = [f"{summary['benchmark']}: {summary['passed']}/{summary['scored']} passed "
             f"({summary['pass_rate']:.1%}); strict {summary['pass_rate_all']:.1%} over {summary['tasks']} task(s)"]
    if summary.get("control"):
        lines.append(f"grader control run ({', '.join(summary['control'])}): no model was called")
    if summary["errors"]:
        lines.append(f"{summary['errors']} errored and not scored: {summary['error_phases']}")
    if summary.get("submitted_unfinished"):
        lines.append(f"{summary['passed_unfinished']} of the passes came from {summary['submitted_unfinished']} "
                     "unfinished run(s) (budget exhausted or gave up)")
    lines.append(f"by language: {summary['by_language']}")
    lines.append(f"outcomes: {summary['categories']}; Kido status: {summary['kido_status']}")
    lines.append(f"model cost ${summary['model_cost_usd']} (per task {summary['model_cost_per_task_usd']}, "
                 f"source {summary['cost_source'] or 'none'}); Modal estimate ${summary['modal_usd_estimate']}")
    diagnostics = summary.get("diagnostics") or {}
    if diagnostics.get("localization_measured"):
        lines.append(f"localization over {diagnostics['localization_measured']} task(s): right file "
                     f"{diagnostics['file_hit_rate']:.0%}, right region {diagnostics['region_hit_rate']:.0%}")
    if diagnostics.get("runs_with_commands"):
        lines.append(f"before the first edit: a check ran in {diagnostics['checked_before_edit_rate']:.0%}, the problem "
                     f"was reproduced in {diagnostics['reproduction_rate']:.0%} of {diagnostics['runs_with_commands']} "
                     "run(s) with commands")
    if diagnostics.get("failure_modes"):
        lines.append(f"failure modes: {diagnostics['failure_modes']}")
    lines.append(f"median tokens: prompt {summary['median_prompt_tokens']}, completion "
                 f"{summary['median_completion_tokens']}, cache read {summary['median_cache_read_tokens']}; "
                 f"median agent {summary['median_agent_seconds']}s, task {summary['median_task_seconds']}s")
    return "\n".join(lines)
