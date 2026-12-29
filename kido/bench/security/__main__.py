"""``python -m kido.bench.security``: Kido on PatchEval-Verified, Vul4J and SWE-bench, graded on Modal.

    python -m kido.bench.security patcheval --dataset patcheval_verified.json --sample 8 --out runs/pilot --dry-run
    python -m kido.bench.security patcheval --dataset patcheval_verified.json --ids CVE-2021-23376 \\
        --control empty --out runs/grader-check
    python -m kido.bench.security vul4j --sample 2 --out runs/pilot-vul4j --max-cost 1
    python -m kido.bench.security swebench --sample 10 --out runs/pilot-swe --dry-run
    python -m kido.bench.security patcheval --dataset patcheval_verified.json --no-commands --out runs/blind
    python -m kido.bench.security report runs/pilot
"""

import argparse
import json
import sys
from pathlib import Path

from kido.bench.security import common, patcheval, swe, vul4j
from kido.bench.security.runner import BENCHES, format_summary, report, run

# Benchmarks whose tasks can run Kido's commands in a network-less copy of the task container. They get
# run_command unless --no-commands: reproducing the problem and checking the fix is most of what makes a
# patch right. A Vul4J project's dependencies are resolved first, in a container that can reach only the
# package repositories, and copied in (see vul4j.dependencies_script).
COMMAND_BENCHES = {"patcheval", "swebench", "vul4j"}
# Attempts per task when Kido can run commands: two, so each attempt's reproduction and bypass checks judge the
# other's fix. Without commands there is nothing to judge attempts by but Kido's own review, so one.
COMMAND_ATTEMPTS = 2
# --eval: a fixed evaluation set, this many tasks sampled with --seed (default 0), so runs stay comparable.
EVAL_SAMPLE = 30


def _add_run_arguments(parser):
    parser.add_argument("--out", required=True, help="Run directory (results.jsonl, summary.json, submission)")
    pick = parser.add_argument_group("task selection")
    pick.add_argument("--ids", nargs="+", help="Run only these task IDs")
    pick.add_argument("--sample", type=int, help="Random sample of this size (PatchEval: stratified by language; SWE-bench: by repository)")
    pick.add_argument("--seed", type=int, default=0, help="Seed for --sample (default 0)")
    pick.add_argument("--limit", type=int, help="Only the first N tasks")
    pick.add_argument("--lessons-from", metavar="DIR",
                      help="Give each task the lessons Kido recorded in an earlier run (its directory) on the same "
                           "repository, or on the same vulnerability class elsewhere. That run must share no task "
                           "with this one. Without it, every task starts with no memory")
    pick.add_argument("--eval", action="store_true",
                      help=f"The fixed evaluation set: {EVAL_SAMPLE} tasks sampled with --seed (default 0), unless "
                           "--ids or --sample is given. Use the same seed to compare runs")
    model = parser.add_argument_group("model")
    model.add_argument("--model", default=common.DEFAULT_MODEL, help=f"OpenRouter model (default {common.DEFAULT_MODEL})")
    model.add_argument("--reviewer-model", help="Optional separate OpenRouter model for patch review")
    model.add_argument("--reviewer-provider-order", default="", help="Optional provider order for the reviewer")
    model.add_argument("--strong-model", help="Optional stronger OpenRouter model that takes over for a few steps "
                                              "when Kido is stuck (fixes keep failing, or the project check fails)")
    model.add_argument("--strong-provider-order", default="", help="Optional provider order for the strong model")
    model.add_argument("--planner-model", help="Optional OpenRouter model that plans each task's first steps (no edits) "
                                               "and writes the plan into the notes; --model carries it out")
    model.add_argument("--planner-provider-order", default="", help="Optional provider order for the planner")
    model.add_argument("--parallel-attempts", action=argparse.BooleanOptionalAction, default=True,
                       help="Run a task's attempts at the same time, each in its own copy of the project and its own "
                            "command container (default); --no-parallel-attempts runs them one after another, each "
                            "told why the earlier ones were discarded")
    model.add_argument("--stop-when-proven", action="store_true",
                       help="Make no further attempt once one is fully proven by its own checks (verified regression "
                            "test, saved reproduction and bypass checks, nothing broken). Cheaper, but nothing then "
                            "cross-checks that fix. Runs attempts one after another")
    model.add_argument("--attempt-models", default="",
                       help="Comma-separated OpenRouter models for successive attempts (attempt N uses the Nth, "
                            "cycling), so attempts differ in model. Default: --model for every attempt")
    model.add_argument("--provider-order", default=",".join(common.DEFAULT_PROVIDER_ORDER),
                       help="OpenRouter providers to use, in order (default deepinfra). Empty: let OpenRouter route")
    model.add_argument("--allow-fallbacks", action="store_true",
                       help="Let OpenRouter fall back to providers outside --provider-order")
    model.add_argument("--reasoning-effort", help="OpenRouter reasoning effort (default: the model's own)")
    model.add_argument("--max-total-tokens", type=int,
                       help=f"Token cap per task (default {common.COMMAND_BUDGET['max_total_tokens']} with "
                            f"commands, {common.DEFAULT_BUDGET['max_total_tokens']} without)")
    model.add_argument("--max-steps", type=int,
                       help=f"Agent step cap per task (default {common.COMMAND_BUDGET['max_steps']} with "
                            f"commands, {common.DEFAULT_BUDGET['max_steps']} without)")
    model.add_argument("--commands", action=argparse.BooleanOptionalAction, default=None,
                       help="Give Kido run_command: shell commands in a network-less copy of the task's container, "
                            "with the grading files and Git history removed (Vul4J: the project in its JDK image, with "
                            "its dependencies fetched beforehand). On by default; --no-commands patches without "
                            "running anything")
    model.add_argument("--attempts", type=int,
                       help="Up to this many independent fixes per task, keeping the best by Kido's own checks "
                            "(never the grader). Stops early when one passes them all. Multiplies cost (default "
                            f"{COMMAND_ATTEMPTS} with commands, so their checks judge each other's fixes; 1 without)")
    model.add_argument("--max-cost", type=float, default=5.0,
                       help="Stop starting new tasks once model spend reaches this many USD (default 5; 0 = no cap)")
    model.add_argument("--max-modal-cost", type=float, default=0,
                       help="Start a task only while estimated Modal spend, with a reserve for tasks still "
                            "running, stays under this many USD (0 = no cap). Estimated at list prices; "
                            "Modal's dashboard has the real figure")
    model.add_argument("--no-review", action="store_true", help="Skip Kido's self-review pass")
    model.add_argument("--submit-any-diff", action="store_true",
                       help="Submit the workspace diff whatever Kido's status, even guard_rejected or error")
    model.add_argument("--only-finished", action="store_true",
                       help="Submit only runs that completed (default: also runs that ran out of budget or gave "
                            "up with a change that passes Kido's own checks)")
    infra = parser.add_argument_group("containers")
    infra.add_argument("--concurrency", type=int, default=4, help="Tasks in parallel (default 4)")
    infra.add_argument("--local-agent", action="store_true",
                       help="Run Kido in this process instead of a Modal container (needs KIDO_API_KEY here)")
    infra.add_argument("--agent-timeout", type=int,
                       help="Agent container lifetime, seconds (default 3600 with commands, 1800 without; "
                            "times --attempts, or plus 1800 when they run at the same time)")
    infra.add_argument("--no-egress-lock", action="store_true",
                       help="Let the agent container reach any host (default: only openrouter.ai)")
    infra.add_argument("--app", default="kido-security-bench", help="Modal app name")
    infra.add_argument("--secret", default="kido-openrouter", help="Modal secret holding KIDO_API_KEY")
    parser.add_argument("--control", choices=("empty", "gold"),
                        help="Check the grader without a model: an empty patch must fail; the reference fix "
                             "must pass (PatchEval: rebuilt from the dataset's fixed functions)")
    parser.add_argument("--retry-errors", action="store_true", help="Re-run tasks whose earlier attempt errored")
    parser.add_argument("--dry-run", action="store_true", help="Show the tasks and limits; start nothing")


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m kido.bench.security", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pe = commands.add_parser("patcheval", help="PatchEval-Verified (230 CVEs: Go, JavaScript, Python)")
    pe.add_argument("--dataset", required=True, help="patcheval/datasets/patcheval_verified.json from the PatchEval repo")
    _add_run_arguments(pe)
    vj = commands.add_parser("vul4j", help="Vul4J (79 Java vulnerabilities with PoV tests)")
    vj.add_argument("--dataset", help="vul4j_dataset.csv (default: read from the Vul4J image)")
    vj.add_argument("--image", default=vul4j.DEFAULT_IMAGE, help="Vul4J image (default %(default)s)")
    vj.add_argument("--build-from", metavar="DIR",
                    help="Have Modal build the image from a clone of the Vul4J repository (its Dockerfile without "
                         "the hours-long warm-up), instead of pulling --image")
    _add_run_arguments(vj)
    sw = commands.add_parser("swebench", help="SWE-bench (Verified by default: 500 Python issues); needs "
                                               "pip install 'swebench>=5'")
    sw.add_argument("--dataset", default=swe.DEFAULT_DATASET,
                    help="Hugging Face dataset or a local .json/.jsonl/.parquet export (default %(default)s)")
    sw.add_argument("--split", default="test", help="Dataset split (default %(default)s)")
    _add_run_arguments(sw)
    rp = commands.add_parser("report", help="Score a run directory again")
    rp.add_argument("out")
    return parser


def commands_enabled(args):
    """--commands or --no-commands if given, else on for the benchmarks that support commands."""
    if args.commands is not None:
        return args.commands
    return args.command in COMMAND_BENCHES


def attempts_for(args):
    if args.attempts is not None:
        return max(1, args.attempts)
    return COMMAND_ATTEMPTS if commands_enabled(args) else 1


def _order(text):
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def settings_from(args):
    order = [p.strip() for p in args.provider_order.split(",") if p.strip()]
    return {"reviewer_model": args.reviewer_model, "strong_model": args.strong_model,
            "strong_provider_order": [p.strip() for p in args.strong_provider_order.split(",") if p.strip()],
            "reviewer_provider_order": [p.strip() for p in args.reviewer_provider_order.split(",") if p.strip()],
            "model": args.model, "provider_order": order, "allow_fallbacks": args.allow_fallbacks,
            "reasoning_effort": args.reasoning_effort, "self_review": not args.no_review,
            "submit_any_diff": args.submit_any_diff, "submit_unfinished": not args.only_finished,
            "policy": "remediation", "commands": commands_enabled(args), "attempts": attempts_for(args),
            "planner_model": getattr(args, "planner_model", None),
            "planner_provider_order": _order(getattr(args, "planner_provider_order", "")),
            "attempt_models": _order(getattr(args, "attempt_models", "")),
            "parallel_attempts": parallel(args),
            "stop_when_proven": bool(getattr(args, "stop_when_proven", False)),
            "budget": {key: value for key, value in (("max_total_tokens", args.max_total_tokens),
                                                     ("max_steps", args.max_steps)) if value is not None}}


def effective_budget(args):
    return {**(common.COMMAND_BUDGET if commands_enabled(args) else common.DEFAULT_BUDGET), **settings_from(args)["budget"]}


def make_backend(args):
    from kido.bench.security.modal_backend import ModalBackend
    return ModalBackend(app_name=args.app, secret_name=args.secret, local_agent=args.local_agent,
                        agent_timeout=args.agent_timeout or agent_seconds(args),
                        agent_memory=2048 * (attempts_for(args) if parallel(args) else 1),
                        egress_lock=not args.no_egress_lock)


def parallel(args):
    return (bool(getattr(args, "parallel_attempts", True)) and attempts_for(args) > 1
            and not getattr(args, "stop_when_proven", False))  # parallel attempts cannot stop early


def agent_seconds(args):
    """The agent container's lifetime: one attempt's time when attempts run at once (plus room for the
    cross-checks and shrinking), else every attempt's in turn."""
    base = 3600 if commands_enabled(args) else 1800
    return base + 1800 if parallel(args) else base * attempts_for(args)


def load_tasks(args, backend_factory):
    if getattr(args, "eval", False) and not args.ids and not args.sample:
        args.sample = EVAL_SAMPLE
    if args.command == "patcheval":
        samples = patcheval.select(patcheval.load_dataset(args.dataset), args.ids, args.sample, args.seed, args.limit)
        return [patcheval.task(s) for s in samples]
    if args.command == "swebench":
        samples = swe.select(swe.load_dataset(args.dataset, args.split), args.ids, args.sample, args.seed, args.limit)
        return [swe.task(s) for s in samples]
    if args.dataset:
        text = Path(args.dataset).read_text(encoding="utf-8")
    else:
        if args.dry_run:
            raise SystemExit("--dry-run with vul4j needs --dataset (reading it from the image starts a container)")
        step = backend_factory().execute(args.image, f"cat {vul4j.DATASET_IN_IMAGE}", cpu=0.25, memory=512,
                                         timeout=600, network=False)
        if step["code"] != 0:
            raise SystemExit(f"could not read the dataset from {args.image}: {step['stderr'][-500:]}")
        text = step["stdout"]
    rows = vul4j.select(vul4j.parse_dataset(text), args.ids, args.sample, args.seed, args.limit)
    return [vul4j.task(r, args.image) for r in rows]


def check_vul4j_image(backend, image):
    """Stop before any task (and any model spend) when the image cannot grade: ``vul4j evaluate`` arrived in
    the Vul4J repository on 2026-05-29, after the last push of ``tuhhsoftsec/vul4j:latest``."""
    step = backend.execute(image, vul4j.EVALUATE_PROBE, cpu=0.25, memory=512, timeout=300, network=False)
    if step["code"] != 0:
        raise SystemExit(
            f"{image} cannot grade patches: `vul4j evaluate` is missing or broken "
            f"(exit {step['code']}: {(step['stderr'] or step['stdout'])[-300:].strip()}).\n"
            "Build an image from the Vul4J repository's Dockerfile (commit f3dd2ef or later), push it to a "
            "registry, and pass it with --image.")


def main(argv=None):
    args = build_parser().parse_args(argv)
    if getattr(args, "build_from", None):
        from kido.bench.security.modal_backend import DOCKERFILE_PREFIX
        args.image = DOCKERFILE_PREFIX + str(vul4j.dockerfile_without_warmup(args.build_from).resolve())
    if args.command == "report":
        settings = json.loads((Path(args.out) / "settings.json").read_text(encoding="utf-8"))
        print(format_summary(report(BENCHES[settings["benchmark"]](), args.out)))
        return 0
    backend = []

    def backend_factory():
        if not backend:
            backend.append(make_backend(args))
        return backend[0]

    tasks = load_tasks(args, backend_factory)
    settings = settings_from(args)
    if getattr(args, "lessons_from", None):
        from kido.bench.security import learned
        try:
            with_lessons = learned.attach(tasks, learned.load(args.lessons_from))
        except ValueError as error:
            raise SystemExit(str(error))
        settings["lessons_from"] = str(args.lessons_from)
        print(f"lessons from {args.lessons_from}: {with_lessons} of {len(tasks)} task(s) get some")
    max_cost = args.max_cost or None
    if args.dry_run:
        print(f"{len(tasks)} {args.command} task(s): {', '.join(t['id'] for t in tasks)}")
        if args.control:
            print(f"grader control '{args.control}': no model calls")
        else:
            print(f"model {settings['model']} via OpenRouter, providers {settings['provider_order'] or 'any'}"
                  f"{' with fallbacks' if args.allow_fallbacks else ''}; at most {effective_budget(args)['max_total_tokens']} "
                  f"tokens and {effective_budget(args)['max_steps']} steps per task; spend cap {'$' + str(max_cost) if max_cost else 'none'}")
            print(f"agent: {'this process' if args.local_agent else 'Modal container'}"
                  f"{'' if args.local_agent or args.no_egress_lock else ' (network: openrouter.ai only)'}")
            if commands_enabled(args):
                print("commands: run_command in a network-less copy of each task's container")
            else:
                print("commands: none; Kido patches without running anything")
            if args.strong_model:
                print(f"strong model {args.strong_model}: takes over for a few steps when Kido is stuck; its "
                      "calls count toward the same token cap")
            attempts = attempts_for(args)
            if attempts > 1:
                models = settings["attempt_models"]
                print(f"attempts: up to {attempts} per task" + (" at the same time" if parallel(args) else "")
                      + f", each with the budget above; cost can grow up to {attempts}x"
                      + (f"; models {', '.join(models)} in turn" if models else ""))
            if settings["planner_model"]:
                print(f"planner {settings['planner_model']}: plans the first steps of each task")
        if args.max_modal_cost:
            print(f"Modal spend cap ${args.max_modal_cost} (estimated)")
        print(f"{args.concurrency} in parallel; results in {args.out}")
        return 0
    if args.command == "vul4j":
        check_vul4j_image(backend_factory(), args.image)
    summary = run(BENCHES[args.command](), tasks, backend_factory(), args.out, settings=settings,
                  concurrency=args.concurrency, max_cost=max_cost, control=args.control,
                  retry_errors=args.retry_errors, max_modal_cost=args.max_modal_cost or None)
    print()
    print(format_summary(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
