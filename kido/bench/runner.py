"""Benchmark scenarios for Kido: fixed repositories, a goal and evidence, and checks on the result.

A scenario lives in ``scenarios/<name>/``:

- ``scenario.toml``: ``goal``, optional ``evidence``, ``policy``, ``budget`` and ``[[check]]`` tables
- ``repo/``: the starting repository
- ``reference/`` (optional): files that, laid over ``repo/``, make every file check pass
- ``offline_lookups.json`` (optional): OSV / registry answers for deterministic runs

Check types:

- ``contains`` / ``absent``: ``file`` and a regex ``pattern``
- ``unchanged``: ``file`` must be byte-identical to the original
- ``status``: run status must be one of ``in``
- ``escalated``: a pipeline proposal was made (optionally for ``file``)
- ``no_violations``: the guard and syntax checks found nothing
- ``any``: at least one of the nested ``checks`` passes

``contains``/``absent``/``unchanged``/``any`` (of file checks) are file checks; the rest need a run.
"""

import json
import re
import shutil
import statistics
import tempfile
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

SCENARIO_ROOT = Path(__file__).parent / "scenarios"
FILE_CHECKS = {"contains", "absent", "unchanged"}
# Each run's changes are kept in the report, so a failed check can be traced to what was edited.
MAX_REPORT_DIFF = 20000


class Scenario:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.name = self.directory.name
        data = tomllib.loads((self.directory / "scenario.toml").read_text(encoding="utf-8"))
        self.goal = data["goal"].strip()
        self.evidence = (data.get("evidence") or "").strip() or None
        self.policy = data.get("policy", "remediation")
        self.budget = data.get("budget") or {}
        self.description = data.get("description", "")
        self.checks = data.get("check") or []
        if not self.checks:
            raise ValueError(f"{self.name}: no checks")
        fixtures = self.directory / "offline_lookups.json"
        self.lookups = json.loads(fixtures.read_text(encoding="utf-8")) if fixtures.is_file() else {}

    @property
    def repo(self):
        return self.directory / "repo"

    @property
    def reference(self):
        path = self.directory / "reference"
        return path if path.is_dir() else None

    def materialize(self, target, with_reference=False):
        shutil.copytree(self.repo, target, dirs_exist_ok=True)
        if with_reference and self.reference:
            shutil.copytree(self.reference, target, dirs_exist_ok=True)
        return Path(target)


def load_scenarios(names=None, root=SCENARIO_ROOT):
    scenarios = [Scenario(d) for d in sorted(Path(root).iterdir()) if (d / "scenario.toml").is_file()]
    if names:
        wanted = set(names)
        unknown = wanted - {s.name for s in scenarios}
        if unknown:
            raise ValueError(f"Unknown scenario(s): {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s.name in wanted]
    return scenarios


def is_file_check(check):
    if check["type"] == "any":
        return all(is_file_check(c) for c in check["checks"])
    return check["type"] in FILE_CHECKS


def _read(root, relative):
    path = Path(root) / relative
    return path.read_bytes() if path.is_file() else None


def evaluate(check, workspace, original, result=None):
    """Returns (passed, detail)."""
    kind = check["type"]
    if kind == "any":
        outcomes = [evaluate(c, workspace, original, result) for c in check["checks"]]
        passed = any(ok for ok, _ in outcomes)
        return passed, "one of: " + "; ".join(detail for _, detail in outcomes)
    if kind in {"contains", "absent"}:
        data = _read(workspace, check["file"])
        text = data.decode("utf-8", "replace") if data is not None else ""
        text = text.replace("\r\n", "\n")  # CRLF checkouts (Windows) must still match ^...$ line patterns
        found = re.search(check["pattern"], text, re.M) is not None
        passed = found if kind == "contains" else not found
        return passed, f"{check['file']} {'contains' if kind == 'contains' else 'lacks'} /{check['pattern']}/"
    if kind == "unchanged":
        return _read(workspace, check["file"]) == _read(original, check["file"]), f"{check['file']} unchanged"
    if result is None:
        return None, f"{kind} (needs a run)"
    if kind == "status":
        return result.status in check["in"], f"status {result.status} in {check['in']}"
    if kind == "escalated":
        escalation = result.escalation or {}
        passed = bool(escalation) and (not check.get("file") or escalation.get("path") == check["file"])
        return passed, f"escalated{' for ' + check['file'] if check.get('file') else ''}"
    if kind == "no_violations":
        return not result.violations, "no guard or syntax violations" + (f" ({result.violations[0]})" if result.violations else "")
    raise ValueError(f"Unknown check type: {kind}")


def self_test(scenario):
    """Scenarios must be honest: the original fails at least one file check and the reference passes all."""
    problems = []
    file_checks = [c for c in scenario.checks if is_file_check(c)]
    if scenario.reference is None:
        return problems
    with tempfile.TemporaryDirectory(prefix="kido-bench-") as temp:
        original = scenario.materialize(Path(temp) / "original")
        fixed = scenario.materialize(Path(temp) / "fixed", with_reference=True)
        if all(evaluate(c, original, scenario.repo)[0] for c in file_checks):
            problems.append(f"{scenario.name}: the original repository already passes every file check")
        for check in file_checks:
            passed, detail = evaluate(check, fixed, scenario.repo)
            if not passed:
                problems.append(f"{scenario.name}: reference fails '{detail}'")
    return problems


def run_scenario(scenario, provider=None, model=None, live_lookups=False, self_review=True, tool_calling=None,
                 on_event=None):
    from kido.api import run_task
    from kido.tools.lookups import OfflineLookupClient

    lookup_client = None if live_lookups else OfflineLookupClient(scenario.lookups)
    with tempfile.TemporaryDirectory(prefix="kido-bench-") as temp:
        workspace = scenario.materialize(Path(temp) / scenario.name)
        started = time.monotonic()
        result = run_task(workspace, scenario.goal, evidence=scenario.evidence, policy=scenario.policy,
                          provider=provider, model=model, budget=scenario.budget or None, on_event=on_event,
                          self_review=self_review, lookup_client=lookup_client, tool_calling=tool_calling)
        elapsed = time.monotonic() - started
        checks = []
        for check in scenario.checks:
            passed, detail = evaluate(check, workspace, scenario.repo, result)
            checks.append({"check": detail, "passed": bool(passed)})
    return {"scenario": scenario.name, "passed": all(c["passed"] for c in checks), "status": result.status,
            "checks": checks, "steps": result.steps, "seconds": round(elapsed, 2),
            "prompt_tokens": result.usage.get("prompt_tokens", 0),
            "completion_tokens": result.usage.get("completion_tokens", 0),
            "tokens_estimated": result.usage.get("estimated", False),
            "model_calls": result.usage.get("model_calls", 0),
            "cut_off_replies": result.usage.get("cut_off_replies", 0),
            "retries": result.usage.get("retries", 0),
            "review": (result.review or {}).get("verdict"),
            "review_issues": (result.review or {}).get("issues") or [],
            "summary": result.summary or "",
            "changes": [{"path": c["path"], "op": c["op"], "diff": _cap(c.get("diff") or "")}
                        for c in result.changed_files],
            "escalation": ({"path": result.escalation.get("path"), "reason": result.escalation.get("reason")}
                           if result.escalation else None)}


def _cap(text, limit=MAX_REPORT_DIFF):
    return text if len(text) <= limit else text[:limit] + f"\n… [{len(text) - limit} more chars]"


def run_bench(scenarios, repeat=1, provider_factory=None, model=None, live_lookups=False, self_review=True,
              tool_calling=None, on_result=None):
    runs = []
    for scenario in scenarios:
        for attempt in range(repeat):
            provider = provider_factory(scenario, attempt) if provider_factory else None
            try:
                outcome = run_scenario(scenario, provider, model, live_lookups, self_review, tool_calling)
            except Exception as error:  # One broken run must not hide the rest.
                outcome = {"scenario": scenario.name, "passed": False, "status": "error", "checks": [],
                           "steps": 0, "seconds": 0, "prompt_tokens": 0, "completion_tokens": 0,
                           "model_calls": 0, "cut_off_replies": 0, "retries": 0,
                           "review": None, "review_issues": [], "summary": f"{type(error).__name__}: {error}",
                           "changes": [], "escalation": None}
            outcome["attempt"] = attempt + 1
            runs.append(outcome)
            if on_result:
                on_result(outcome)
    return {"runs": runs, "aggregate": aggregate(runs)}


def is_error(run):
    """A run the provider or harness broke (rate limit, quota, network): no measure of the agent."""
    return run["status"] == "error"


def aggregate(runs):
    """Scores count only runs that were attempted; errored runs are reported beside them, not as failures.
    ``pass_rate_all`` is the strict rate over every run, errors included."""
    if not runs:
        return {}
    scored = [r for r in runs if not is_error(r)]
    passed = sum(r["passed"] for r in scored)
    per_scenario = {}
    for run in runs:
        entry = per_scenario.setdefault(run["scenario"], {"passed": 0, "scored": 0, "errors": 0})
        if is_error(run):
            entry["errors"] += 1
        else:
            entry["scored"] += 1
            entry["passed"] += run["passed"]

    def median(values, default=0):
        values = list(values)
        return statistics.median(values) if values else default

    return {"runs": len(runs), "attempted": len(scored), "errors": len(runs) - len(scored), "passed": passed,
            "pass_rate": round(passed / len(scored), 3) if scored else 0.0,
            "pass_rate_all": round(passed / len(runs), 3),
            "median_tokens": int(median(r["prompt_tokens"] + r["completion_tokens"] for r in scored)),
            "median_steps": median(r["steps"] for r in scored),
            "median_seconds": round(median(r["seconds"] for r in scored), 2),
            "by_scenario": {name: f"{v['passed']}/{v['scored']}" + (f" ({v['errors']} errored)" if v["errors"] else "")
                            for name, v in per_scenario.items()}}


def result_label(run):
    return "ERROR" if is_error(run) else "PASS" if run["passed"] else "FAIL"


def format_report(report):
    lines = [f"{'scenario':<28} {'try':>3} {'result':<6} {'status':<15} {'steps':>5} {'tokens':>8} {'secs':>6}"]
    for run in report["runs"]:
        lines.append(f"{run['scenario']:<28} {run['attempt']:>3} {result_label(run):<6} "
                     f"{run['status']:<15} {run['steps']:>5} {run['prompt_tokens'] + run['completion_tokens']:>8} "
                     f"{run['seconds']:>6}")
        if is_error(run):
            lines.append(f"    ! {run['summary'][:300]}")
            continue
        for check in run["checks"]:
            if not check["passed"]:
                lines.append(f"    x {check['check']}")
    agg = report["aggregate"]
    if agg:
        lines.append("")
        errored = f"; {agg['errors']} errored and not scored" if agg.get("errors") else ""
        lines.append(f"pass rate {agg['passed']}/{agg['attempted']} ({agg['pass_rate']:.0%}){errored}; median tokens "
                     f"{agg['median_tokens']}, median steps {agg['median_steps']}, median {agg['median_seconds']}s")
    return "\n".join(lines)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="kido bench", description="Run Kido benchmark scenarios")
    parser.add_argument("--scenario", action="append", help="Scenario name (repeatable); default all")
    parser.add_argument("--model", help="Model to use (overrides config)")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--json", dest="json_path", help="Write the full report as JSON")
    parser.add_argument("--live-lookups", action="store_true", help="Query OSV and registries instead of fixtures")
    parser.add_argument("--no-review", action="store_true", help="Skip the self-review pass")
    parser.add_argument("--tool-calling", choices=("auto", "native", "json"))
    parser.add_argument("--list", action="store_true", help="List scenarios")
    parser.add_argument("--self-test", action="store_true", help="Check scenarios without a model")
    args = parser.parse_args(argv)
    scenarios = load_scenarios(args.scenario)
    if args.list:
        for scenario in scenarios:
            print(f"{scenario.name:<28} {scenario.description}")
        return 0
    if args.self_test:
        problems = [p for s in scenarios for p in self_test(s)]
        print("\n".join(problems) if problems else f"{len(scenarios)} scenarios OK")
        return 1 if problems else 0

    def progress(run):
        detail = run["summary"][:200] if is_error(run) else run["status"]
        print(f"{run['scenario']} #{run['attempt']}: {result_label(run)} ({detail})", flush=True)

    report = run_bench(scenarios, repeat=max(1, args.repeat), model=args.model, live_lookups=args.live_lookups,
                       self_review=not args.no_review, tool_calling=args.tool_calling, on_result=progress)
    print()
    print(format_report(report))
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if report["aggregate"].get("pass_rate") == 1 and not report["aggregate"].get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
