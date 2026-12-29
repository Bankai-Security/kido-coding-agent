"""Shared pieces of the external security benchmarks: the workspace Kido sees, the model it uses, one run.

Kido must not be able to read the reference fix. Benchmark checkouts often carry it: Vul4J commits the human
patch on top of the vulnerable version, and a full clone of a PatchEval project has the fixing commit in its
history. So Kido never works in the benchmark's own checkout. It gets a copy of the files with a fresh Git
repository holding one commit, the vulnerable baseline, and its patch is the diff against that commit.
"""

import base64
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from kido.providers.openai_compatible import OpenAICompatibleProvider
from kido.providers.base import StreamCancelled

OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4-flash-0731"
DEFAULT_PROVIDER_ORDER = ("deepinfra",)

# More room than the headless defaults (40 steps, 400k tokens): locating the vulnerable code from an
# advisory alone can take many searches in a large Go or JavaScript repository, and each later request now
# carries the model's earlier reasoning. At DeepInfra's prices the cap is still a few cents per task.
# The history is now sized from the model's context window (up to 240k characters, about 60k tokens, where it
# was 60k characters), so each step resends more; the caps grew with it. Cache reads count at a tenth.
DEFAULT_BUDGET = {"max_steps": 60, "max_total_tokens": 700000}

# A patch is submitted when Kido shipped it: the run completed, or completed with a pipeline change
# proposed for review. A run that ran out of budget or gave up is submitted too, by default, if it left a
# change: such a result has already passed Kido's own hard checks (syntax, test integrity), since a
# change that fails them ends as guard_rejected instead. Grading counts a missing patch as a failure, so
# submitting it can only add solves. --only-finished keeps the strict rule; --submit-any-diff submits
# whatever is on disk.
# With run_command (--commands), each step can be a test run, so the model needs more of them.
COMMAND_BUDGET = {"max_steps": 100, "max_total_tokens": 1200000}

SUBMIT_STATUSES = {"completed", "escalated"}
UNFINISHED_STATUSES = {"budget_exhausted", "gave_up"}

RESULT_MARKER = "KIDO_SECURITY_RESULT "


def _git(workspace, *args, check=True):
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", *args],
                          cwd=workspace, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=check)


# Git attributes that keep file content byte for byte: no end-of-line conversion, no clean/smudge filter,
# no $Id$ expansion, no re-encoding. Diff drivers are left alone, so binary detection still works.
NO_CONVERSION = "* -text !eol -filter -ident !working-tree-encoding\n"


def init_baseline(workspace):
    """Replace any Git history in ``workspace`` with one commit of the files as they are now."""
    workspace = Path(workspace)
    git_dir = workspace / ".git"
    if git_dir.is_dir():
        _remove_tree(git_dir)
    elif git_dir.exists():
        git_dir.unlink()  # a worktree or submodule pointer file
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.name", "kido-bench")
    _git(workspace, "config", "user.email", "kido-bench@localhost")
    _git(workspace, "config", "core.autocrlf", "false")
    # The diff must hold the files' bytes as they are: graders apply it to the project as it is checked out.
    # A project's .gitattributes can still convert them on add (text=auto or eol=lf turn CRLF into LF, ident
    # and filters rewrite content), and then no hunk in a CRLF file applies. .git/info/attributes overrides
    # .gitattributes, so every conversion is turned off here.
    (git_dir / "info").mkdir(parents=True, exist_ok=True)
    (git_dir / "info" / "attributes").write_text(NO_CONVERSION, encoding="utf-8")
    # -f: files the project's .gitignore lists are part of the baseline too, so an edit to one shows in the diff.
    _git(workspace, "add", "-A", "-f")
    _git(workspace, "commit", "-q", "--no-verify", "--allow-empty", "-m", "baseline")


def workspace_diff(workspace):
    """Unified diff (a/ b/ paths) of everything changed since the baseline commit, as ``git apply`` wants it."""
    _git(workspace, "add", "-A", "-f")
    # Bytes, decoded without newline translation: text mode would turn CRLF lines into LF, and then the
    # patch no longer matches a CRLF file.
    done = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "diff", "--cached",
                           "--no-color", "--no-ext-diff", "HEAD"], cwd=workspace, capture_output=True, check=True)
    diff = done.stdout.decode("utf-8", errors="replace")
    return diff if not diff or diff.endswith("\n") else diff + "\n"


def edited_files(workspace, touched):
    """Every file changed since the baseline, plus any changed earlier (``touched``, updated in place), as
    base64 content, or None when deleted. A file changed back is sent again so its copy is restored too."""
    workspace = Path(workspace)
    _git(workspace, "add", "-A", "-f")
    names = _git(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD").stdout
    touched.update(name for name in names.split("\0") if name)
    files = {}
    for name in sorted(touched):
        path = workspace / name
        files[name] = base64.b64encode(path.read_bytes()).decode("ascii") if path.is_file() else None
    return files


def command_executor(workspace, send):
    """A run_command executor: ``send({"command", "timeout", "files"})`` runs it in the task environment and
    returns ``{"exit_code", "output", ...}`` or ``{"error"}``."""
    touched = set()

    def execute(command, timeout):
        return send({"command": command, "timeout": timeout, "files": edited_files(workspace, touched)})

    return execute


def _force_remove(function, path, _info):
    try:
        os.chmod(path, 0o700)  # Git marks pack files read-only, which Windows refuses to delete.
        function(path)
    except FileNotFoundError:
        pass  # removed meanwhile, for example a lock file of Git's background maintenance


def _remove_tree(path, attempts=5):
    """Delete ``path``; Git's background maintenance may still be adding or removing files in it."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(path, onerror=_force_remove)
            return
        except FileNotFoundError:
            return
        except OSError:  # a file appeared after its directory was emptied
            if attempt == attempts - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


class OpenRouterProvider(OpenAICompatibleProvider):
    """OpenRouter with the request pinned to named providers.

    Unpinned, OpenRouter spreads requests over every provider that serves the model, so one run can mix
    prices and quantizations. ``order`` with ``allow_fallbacks=False`` keeps every request on the same host.
    """

    def __init__(self, model, api_key, order=DEFAULT_PROVIDER_ORDER, allow_fallbacks=False, deadline=None, **kwargs):
        super().__init__(OPENROUTER_ENDPOINT, model, api_key=api_key, stream_usage=True, **kwargs)
        self.routing = {"order": list(order), "allow_fallbacks": bool(allow_fallbacks)} if order else None
        self.native_default = True
        self.deadline = deadline

    def _replaying(self, request):
        # Only the dedicated Linux worker supplies a deadline. Interrupt even a silent
        # HTTP connection, while keeping filesystem edits outside the signal scope.
        if self.deadline is None:
            return super()._replaying(request)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise StreamCancelled("Agent wall-clock budget reached")
        if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGALRM"):
            # Parallel attempts call from their own threads, and only the main thread can take a signal.
            # Here the network timeout ends a silent connection by the deadline instead; the agent's
            # cancellation still stops a stream that keeps talking. This provider is the attempt's own copy.
            timeout = self.timeout
            self.timeout = max(1, min(timeout or remaining, remaining))
            try:
                return super()._replaying(request)
            finally:
                self.timeout = timeout

        def expired(signum, frame):
            raise StreamCancelled("Agent wall-clock budget reached")

        previous = signal.signal(signal.SIGALRM, expired)
        try:
            signal.setitimer(signal.ITIMER_REAL, remaining)
            return super()._replaying(request)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def _payload(self, messages, stream, **extra):
        payload = super()._payload(messages, stream, **extra)
        if self.routing:
            payload["provider"] = dict(self.routing)
        return payload


def provider_from_env(settings=None):
    """The model provider for one run, from ``settings`` and the environment (the key never leaves it)."""
    settings = settings or {}
    api_key = os.getenv("KIDO_API_KEY") or os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("Set KIDO_API_KEY (or OPENROUTER_API_KEY) to an OpenRouter key")
    order = settings.get("provider_order")
    return OpenRouterProvider(settings.get("model") or DEFAULT_MODEL, api_key,
                              order=DEFAULT_PROVIDER_ORDER if order is None else tuple(order),
                              allow_fallbacks=settings.get("allow_fallbacks", False),
                              timeout=int(settings.get("timeout", 300)), deadline=settings.get("_worker_deadline"),
                              reasoning_effort=settings.get("reasoning_effort") or None)


def solve(task, workspace, provider=None, settings=None, on_event=None, validate=None, reviewer_provider=None,
          command_request=None, deadline_event=None):
    """Run Kido on one benchmark task in ``workspace`` and return a JSON-ready record.

    ``task`` holds ``id``, ``goal`` and ``evidence``. ``settings`` may hold ``budget``, ``policy``,
    ``self_review``, ``submit_any_diff``, ``submit_unfinished`` (default true) and the provider settings
    of ``provider_from_env``. ``command_request(request)`` runs Kido's commands in the task's environment
    (see ``kido.bench.security.environment``); without it Kido has no run_command tool.
    """
    from kido.api import run_task

    settings = settings or {}
    workspace = Path(workspace)
    init_baseline(workspace)
    provider = provider or provider_from_env(settings)
    if settings.get("self_review", True) and settings.get("reviewer_model") and reviewer_provider is None:
        reviewer_provider = provider_from_env({**settings, "model": settings["reviewer_model"],
                                               "provider_order": settings.get("reviewer_provider_order", [])})
    strong_provider = None
    if settings.get("strong_model"):
        strong_provider = provider_from_env({**settings, "model": settings["strong_model"],
                                             "provider_order": settings.get("strong_provider_order", [])})
    planner_provider = None
    if settings.get("planner_model"):
        planner_provider = provider_from_env({**settings, "model": settings["planner_model"],
                                              "provider_order": settings.get("planner_provider_order", [])})
    attempt_providers = None
    if settings.get("attempt_models"):
        # Each attempt model on the main provider order (an empty order lets OpenRouter route).
        attempt_providers = [provider if name == getattr(provider, "model", None) else
                             provider_from_env({**settings, "model": name}) for name in settings["attempt_models"]]
    executor = command_executor(workspace, command_request) if command_request else None
    executor_factory = None
    if command_request and settings.get("parallel_attempts"):
        # Each parallel attempt runs its commands in its own container (``env`` picks it on the host).
        def executor_factory(root, number):
            return command_executor(Path(root), lambda request: command_request({**request, "env": number}))
    started = time.monotonic()
    result = run_task(workspace, task["goal"], evidence=task.get("evidence"),
                      policy=settings.get("policy", "remediation"), provider=provider,
                      budget={**(COMMAND_BUDGET if executor else DEFAULT_BUDGET), **(settings.get("budget") or {})},
                      self_review=settings.get("self_review", True),
                      lookup_client=False,  # no advisory lookups: they could point at the upstream fix
                      on_event=on_event, validate=validate, reviewer_provider=reviewer_provider,
                      command_executor=executor, attempts=settings.get("attempts", 1),
                      strong_provider=strong_provider, cancel_event=deadline_event,
                      task_type=task.get("task_type"), attempt_providers=attempt_providers,
                      planner_provider=planner_provider,
                      parallel_attempts=bool(settings.get("parallel_attempts")) and settings.get("attempts", 1) > 1,
                      executor_factory=executor_factory, lessons=task.get("lessons"),
                      stop_when_proven=bool(settings.get("stop_when_proven")))
    if (deadline_event is not None and result.status == "cancelled"
            and (deadline_event.is_set() or time.monotonic() >= (settings.get("_worker_deadline") or float("inf")))):
        result.status = "budget_exhausted"
        result.summary = "Agent wall-clock budget reached"
    seconds = round(time.monotonic() - started, 2)
    diff = workspace_diff(workspace)
    unfinished = result.status in UNFINISHED_STATUSES and settings.get("submit_unfinished", True)
    submitted = bool(diff) and (settings.get("submit_any_diff") or result.status in SUBMIT_STATUSES or unfinished)
    return {"id": task["id"], "repo": task.get("repo"), "lesson": result.lesson,
            "lessons_given": len(task.get("lessons") or []),
            "status": result.status, "summary": (result.summary or "")[:4000],
            "steps": result.steps, "usage": result.usage, "agent_seconds": seconds, "validation": result.validation,
            "reviewer_model": settings.get("reviewer_model") or getattr(provider, "model", None),
            "review": (result.review or {}).get("verdict"),
            "review_issues": (result.review or {}).get("issues") or [],
            "violations": [str(v) for v in result.violations],
            "escalation": ({"path": result.escalation.get("path"), "reason": result.escalation.get("reason")}
                           if result.escalation else None),
            "changed_paths": [c["path"] for c in result.changed_files],
            "regression_test": result.regression_test, "test_comparison": result.test_comparison,
            "attempts": result.attempts, "chosen_attempt": result.chosen_attempt, "judged": result.judged, "shrunk": result.shrunk, "variants": result.variants,
            "reproduction_checks": [{k: c.get(k) for k in ("kind", "exit_with_fix", "exit_without_fix")}
                                    for c in result.reproduction_checks or []],
            "build_check": result.build_check, "diagnostics": result.diagnostics,
            "diff": diff, "patch": diff if submitted else "",
            "submitted_unfinished": bool(submitted and result.status in UNFINISHED_STATUSES)}
