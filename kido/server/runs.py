"""Run bookkeeping for ``kido serve``: clones, threads, events, approvals, expiry, checkpoints.

Kept free of any web framework so it can be tested and reused directly.

Remediation and pipeline runs save a checkpoint after every step (``<id>.checkpoint.json`` in the results
directory): the run's definition without its fetch token, the conversation, and every changed file. When the
service starts again, each run that was in progress is ``interrupted``; ``recover`` re-clones its exact commit,
puts the files back and continues from the next step. A private repository needs its token again:
``resume(run_id, token)``. Interactive sessions are not checkpointed: their approvals wait on a person.
"""

import base64
import json
import os
import re
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

from kido import telemetry
from kido.api import KidoSession, RunResult, resolve_policy, run_task
from kido.tools.executors import sandbox_status

TERMINAL = {"completed", "failed", "cancelled"}
# Waiting to be resumed after a restart: not running, so it does not count against max_active.
INTERRUPTED = "interrupted"
CHECKPOINT_VERSION = 1
# A checkpoint records the event count at the end of a step, but the old process kept emitting events
# (streamed chunks, the next step) until it stopped. A resumed run's ids jump past anything it could have
# sent, so a client reconnecting with Last-Event-ID never skips a new event as one it has seen.
RESUME_EVENT_GAP = 1_000_000
RUN_ID = re.compile(r"[0-9a-f]{32}")
MODES = {"remediation", "interactive", "pipeline"}
TASK_TYPES = {"remediation", "security_fix", "bug_fix", "feature"}
MAX_ATTEMPTS = 3
MAX_LESSONS = 6
MAX_LESSON_CHARS = 4000
MAX_MODEL_NAME = 200


def run_options(body, environ=None):
    """The ``run_task`` options a caller may set on a run, validated.

    ``task_type`` (``security_fix`` for a vulnerability in the project's own code), ``lessons`` (earlier runs'
    ``result.lesson`` values for the same repository, kept by the caller), ``attempts`` (up to MAX_ATTEMPTS
    independent fixes, the best kept), ``stop_when_proven``, and ``strong_model`` / ``planner_model``, which
    default to the operator's ``KIDO_STRONG_MODEL`` / ``KIDO_PLANNER_MODEL``. Models are names on the service's
    own configured backend, like ``model``.
    """
    environ = os.environ if environ is None else environ
    task_type = body.get("task_type")
    if task_type is not None and task_type not in TASK_TYPES:
        raise RunError(400, f"task_type must be one of {sorted(TASK_TYPES)}")
    lessons = body.get("lessons")
    if lessons is not None:
        if not isinstance(lessons, list):
            raise RunError(400, "lessons must be a list")
        # Kido treats lessons as untrusted notes; oversized or malformed ones are dropped, not refused.
        lessons = [item for item in lessons if isinstance(item, (dict, str))
                   and len(json.dumps(item, default=str)) <= MAX_LESSON_CHARS][:MAX_LESSONS] or None
    attempts = body.get("attempts", 1)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= MAX_ATTEMPTS:
        raise RunError(400, f"attempts must be an integer from 1 to {MAX_ATTEMPTS}")
    models = {}
    for key, variable in (("strong_model", "KIDO_STRONG_MODEL"), ("planner_model", "KIDO_PLANNER_MODEL")):
        value = body.get(key)
        if value is not None and not (isinstance(value, str) and 0 < len(value) <= MAX_MODEL_NAME):
            raise RunError(400, f"{key} must be a model name")
        models[key] = value or (environ.get(variable) or "").strip() or None
    return {"task_type": task_type, "lessons": lessons, "attempts": attempts,
            "stop_when_proven": body.get("stop_when_proven") is True, **models}


def capabilities():
    """What this service supports, so a caller can refuse a run it could not honor instead of losing options.

    Callers reject an unknown major ``schema_version``; new fields only raise the minor one."""
    return {"schema_version": "1.0", "sandbox": sandbox_status(),
            "run_options": {"task_types": sorted(TASK_TYPES), "max_attempts": MAX_ATTEMPTS,
                            "max_lessons": MAX_LESSONS, "stop_when_proven": True}}


class RunError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def validate_repository(repo, *, allow_local=False):
    url = str(repo.get("clone_url") or "")
    parsed = urlparse(url)
    local = allow_local and (parsed.scheme in {"", "file"} or os.path.isdir(url))
    if parsed.scheme != "https" and not local:
        raise RunError(400, "clone_url must be an https URL")
    if parsed.scheme == "https" and (parsed.username or parsed.password):
        raise RunError(400, "Pass credentials in repo.token, not in clone_url")
    sha, ref = repo.get("sha"), repo.get("ref")
    if not sha and not ref:
        raise RunError(400, "repo.sha or repo.ref is required")
    for value in (sha, ref):
        if value and (not isinstance(value, str) or value.startswith("-") or any(c.isspace() for c in value)):
            raise RunError(400, "Invalid repo.sha or repo.ref")
    return url, sha, ref


def clone_repository(repo, destination, *, allow_local=False, timeout=300):
    """Fetch exactly ``repo['sha']`` (or ``repo['ref']``) into ``destination``.

    The token travels in a git config environment variable for the fetch only:
    it is never written to ``.git/config`` and never appears in process args.
    """
    url, sha, ref = validate_repository(repo, allow_local=allow_local)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never"}
    token = repo.get("token")
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})

    def git(*args, check=True):
        completed = subprocess.run(["git", "-C", destination, *args], env=env, capture_output=True, text=True,
                                   timeout=timeout)
        if check and completed.returncode != 0:
            message = (completed.stderr or completed.stdout).strip().replace(token or "\0", "***")
            raise RunError(502, f"git {args[0]} failed: {message[-500:]}")
        return completed

    os.makedirs(destination, exist_ok=True)
    git("init", "-q")
    git("remote", "add", "origin", url)
    if ref:
        git("fetch", "-q", "--no-tags", "--depth", "50", "origin", ref)
        target = sha or "FETCH_HEAD"
        if sha and git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
            git("fetch", "-q", "--no-tags", "--depth", "1", "origin", sha)
    else:
        git("fetch", "-q", "--no-tags", "--depth", "1", "origin", sha)
        target = sha
    git("-c", "advice.detachedHead=false", "checkout", "-q", "--detach", target)
    return git("rev-parse", "HEAD").stdout.strip()


def remove_tree(path):
    # git marks pack files read-only, which stops rmtree on Windows.
    def make_writable(function, target, _info):
        try:
            os.chmod(target, 0o700)
            function(target)
        except OSError:
            pass
    shutil.rmtree(path, onerror=make_writable)


class Run:
    def __init__(self, mode, policy, model, budget, run_id=None):
        self.id = run_id or uuid.uuid4().hex
        self.mode = mode
        self.policy = policy
        self.model = model
        self.budget = budget
        self.status = "starting"
        self.head_sha = None
        self.result = None
        self.session = None
        self.workdir = None
        self.thread = None
        self.cancel_event = threading.Event()
        self.events = []
        self.condition = threading.Condition()
        self.approvals = {}
        self.inbox = queue.Queue()
        self.created = self.updated = time.time()
        # A resumed run numbers its events after the interrupted one's (see RESUME_EVENT_GAP), so a client
        # reconnecting with Last-Event-ID gets only new events. Earlier events are not kept across a restart.
        self.event_offset = 0
        self.spec = None
        self.resume_data = None
        self.reviewer_model = None
        self.self_review = True
        self.note = None
        self.options = {}

    @property
    def next_event_id(self):
        return self.event_offset + len(self.events)

    def emit(self, event, data=None):
        with self.condition:
            self.events.append({"id": self.next_event_id, "event": event, "data": data or {}, "at": time.time()})
            self.updated = time.time()
            self.condition.notify_all()

    def events_after(self, index):
        with self.condition:
            return self.events[max(0, index - self.event_offset):]

    def set_status(self, status):
        self.status = status
        self.emit("status", {"status": status})

    def summary(self):
        summary = {"id": self.id, "mode": self.mode, "status": self.status, "head_sha": self.head_sha,
                   "policy": self.policy.to_dict(), "created": self.created, "updated": self.updated,
                   "pending_approvals": [{"change_id": cid, **info["request"]} for cid, info in list(self.approvals.items())],
                   "result": self.result.to_dict() if self.result else None}
        if self.resume_data is not None:
            summary["resumed_from_step"] = self.resume_data.get("step")
        if self.note:
            summary["note"] = self.note
        return summary


class StoredResult:
    def __init__(self, data):
        self.data = data or {}
        self.changed_files = self.data.get("changed_files", [])

    def to_dict(self):
        return self.data


class StoredRun:
    """A finished run reloaded from disk after a restart. Read-only."""

    def __init__(self, summary):
        self._summary = summary
        self.id, self.mode, self.status = summary["id"], summary["mode"], summary["status"]
        self.head_sha = summary.get("head_sha")
        self.result = StoredResult(summary.get("result")) if summary.get("result") else None
        self.session = None
        self.approvals = {}
        self.events = []
        self.cancel_event = threading.Event()
        self.updated = summary.get("updated", 0)
        self.next_event_id = 0

    def events_after(self, index):
        return []

    def summary(self):
        return {**self._summary, "restored": True}


class RunManager:
    def __init__(self, provider_factory, *, allow_local_repos=False, max_active=4, session_ttl=1800,
                 retention=3600, approval_timeout=900, workdir_root=None, results_dir=None, result_retention=86400,
                 checkpoints=True):
        self.provider_factory = provider_factory
        self.allow_local_repos = allow_local_repos
        self.max_active = max_active
        self.session_ttl = session_ttl
        self.retention = retention
        self.approval_timeout = approval_timeout
        self.workdir_root = workdir_root
        self.runs = {}
        self.lock = threading.Lock()
        if results_dir is None:
            from kido.paths import state_dir
            results_dir = state_dir("runs")
        self.results_dir = results_dir
        self.result_retention = result_retention
        self.checkpoints = checkpoints
        self._stop = threading.Event()

    # -- lifecycle -----------------------------------------------------------------

    def get(self, run_id):
        run = self.runs.get(run_id)
        if run is None:
            run = self._load(run_id)
        if run is None:
            raise RunError(404, "Unknown run")
        return run

    def _result_path(self, run_id):
        return os.path.join(self.results_dir, f"{run_id}.json")

    def _checkpoint_path(self, run_id):
        return os.path.join(self.results_dir, f"{run_id}.checkpoint.json")

    def _write_json(self, path, data):
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(data, stream, default=str)
        os.replace(temporary, path)

    def _save_checkpoint(self, run, snapshot=None):
        if not (self.checkpoints and run.spec):
            return
        data = {"version": CHECKPOINT_VERSION, "spec": run.spec, "head_sha": run.head_sha, "created": run.created,
                "workdir": run.workdir, "next_event_id": run.next_event_id, "agent": snapshot or run.resume_data}
        try:
            self._write_json(self._checkpoint_path(run.id), data)
        except OSError:
            pass  # a run is not stopped because its checkpoint could not be written

    def _drop_checkpoint(self, run_id):
        try:
            os.unlink(self._checkpoint_path(run_id))
        except OSError:
            pass

    def _store(self, run, status):
        # Results survive a restart so the caller can still collect them; live runs cannot.
        try:
            temporary = self._result_path(run.id) + ".tmp"
            with open(temporary, "w", encoding="utf-8") as stream:
                json.dump({**run.summary(), "status": status}, stream)
            os.replace(temporary, self._result_path(run.id))
        except OSError:
            pass

    def _load(self, run_id):
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            return None
        try:
            with open(self._result_path(run_id), encoding="utf-8") as stream:
                return StoredRun(json.load(stream))
        except (OSError, ValueError, KeyError):
            return None

    def active_count(self):
        return sum(run.status not in TERMINAL and run.status != INTERRUPTED for run in self.runs.values())

    def start(self, body):
        mode = body.get("mode", "remediation")
        if mode not in MODES:
            raise RunError(400, f"mode must be one of {sorted(MODES)}")
        repo = body.get("repo")
        if not isinstance(repo, dict):
            raise RunError(400, "repo is required")
        validate_repository(repo, allow_local=self.allow_local_repos)
        goal = body.get("goal")
        if mode != "interactive" and not (isinstance(goal, str) and goal.strip()):
            raise RunError(400, "goal is required")
        try:
            policy = resolve_policy({**(body.get("policy") or {}), "mode": mode})
        except (TypeError, ValueError) as error:
            raise RunError(400, str(error))
        budget = body.get("budget") or {}
        if not isinstance(budget, dict):
            raise RunError(400, "budget must be an object")
        options = run_options(body) if mode != "interactive" else {}
        with self.lock:
            if self.active_count() >= self.max_active:
                raise RunError(429, "Too many active runs")
            run = Run(mode, policy, body.get("model"), budget)
            self.runs[run.id] = run
        repo = dict(repo)
        run.reviewer_model = body.get("reviewer_model")
        run.self_review = body.get("self_review", True) is not False
        run.options = options
        # Several attempts cannot be checkpointed (each starts from the original files), so such a run is not
        # resumed after a restart: the caller sees it gone and starts it again.
        if mode != "interactive" and options.get("attempts", 1) == 1:
            # Everything needed to start the run again, except the token, which never touches the disk.
            run.spec = {"id": run.id, "mode": mode, "policy": policy.to_dict(), "model": run.model, "budget": budget,
                        "self_review": run.self_review, "reviewer_model": run.reviewer_model, "goal": goal, "evidence": body.get("evidence"),
                        "history": body.get("history"), "options": options,
                        "repo": {key: repo.get(key) for key in ("clone_url", "ref", "sha")}}
            self._save_checkpoint(run)
        run.thread = threading.Thread(target=self._run, args=(run, repo, goal, body.get("evidence"),
                                                              body.get("history")), daemon=True)
        run.thread.start()
        return run

    def _run(self, run, repo, goal, evidence, history):
        with telemetry.span("kido.service_run", run_id=run.id, mode=run.mode, model=run.model,
                            resumed=run.resume_data is not None) as active:
            self._run_traced(run, repo, goal, evidence, history)
            telemetry.annotate(active, status=run.status)

    def _run_traced(self, run, repo, goal, evidence, history):
        try:
            run.workdir = tempfile.mkdtemp(prefix="kido-run-", dir=self.workdir_root)
            workspace = os.path.join(run.workdir, "repo")
            run.emit("cloning", {"ref": repo.get("ref"), "sha": repo.get("sha")})
            with telemetry.span("kido.clone"):
                run.head_sha = clone_repository(repo, workspace, allow_local=self.allow_local_repos)
            repo.pop("token", None)
            if run.cancel_event.is_set():
                return self._finish(run, RunResult(status="cancelled", summary="Cancelled before start"))
            run.emit("cloned", {"head_sha": run.head_sha})
            provider = self.provider_factory(run.model)
            if run.mode == "interactive":
                return self._serve_session(run, workspace, provider, goal)
            run.set_status("running")
            self._save_checkpoint(run)
            if run.resume_data is not None:
                run.emit("resumed", {"step": run.resume_data.get("step")})
            reviewer = self.provider_factory(run.reviewer_model) if run.self_review and run.reviewer_model else None
            # Opt-in by the operator (KIDO_SANDBOX_IMAGE): run_command in a throwaway container per run.
            from kido.tools.executors import executor_from_env
            executor = executor_from_env(workspace)
            options = run.options or {}
            strong = self.provider_factory(options["strong_model"]) if options.get("strong_model") else None
            planner = self.provider_factory(options["planner_model"]) if options.get("planner_model") else None
            attempts = options.get("attempts", 1)
            result = run_task(workspace, goal, evidence=evidence, policy=run.policy, provider=provider,
                              budget=run.budget, model=run.model, on_event=run.emit, cancel_event=run.cancel_event,
                              history=history, self_review=run.self_review, reviewer_provider=reviewer,
                              checkpoint=(lambda snapshot: self._save_checkpoint(run, snapshot)) if run.spec else None,
                              resume=run.resume_data, command_executor=executor, task_type=options.get("task_type"),
                              lessons=options.get("lessons"), strong_provider=strong, planner_provider=planner,
                              attempts=attempts, stop_when_proven=options.get("stop_when_proven", False))
            self._finish(run, result)
        except RunError as error:
            if run.resume_data is not None and getattr(run, "automatic", False) and not run.cancel_event.is_set():
                # An automatic resume could not fetch the commit (a private repository needs its token):
                # wait for the caller to resume it with one.
                return self._interrupt(run, f"Could not resume automatically ({error}); POST /v1/runs/{run.id}/resume "
                                            "with repo.token to continue")
            self._finish(run, RunResult(status="error", summary=str(error)))
        except Exception as error:
            self._finish(run, RunResult(status="error", summary=f"{type(error).__name__}: {error}"))

    def _finish(self, run, result):
        run.result = result
        # The final status becomes visible last, so callers never see a finished run whose clone or
        # checkpoint is still there, or whose result a restart would lose.
        status = ("cancelled" if result.status == "cancelled" else
                  "failed" if result.status == "error" else "completed")
        self._cleanup(run)
        self._store(run, status)
        self._drop_checkpoint(run.id)
        run.set_status(status)
        run.emit("done", result.to_dict())
        usage = result.usage or {}
        cost = f" cost=${usage['cost_usd']:.4f}" if usage.get("cost_usd") is not None else ""
        print(f"kido serve: run {run.id} {run.status} ({result.status}) steps={result.steps} "
              f"tokens={usage.get('total_tokens', 0)}{cost}", flush=True)

    def _interrupt(self, run, note):
        self._cleanup(run)
        run.note = note
        run.set_status(INTERRUPTED)
        run.emit("interrupted", {"note": note})

    # -- restarts --------------------------------------------------------------------

    def recover(self, automatic=True):
        """Pick up the runs a previous process left in progress. Each becomes ``interrupted``; with
        ``automatic``, each is resumed at once (without a token: a private repository waits for ``resume``)."""
        recovered = []
        try:
            names = sorted(os.listdir(self.results_dir))
        except OSError:
            return recovered
        for name in names:
            if not name.endswith(".checkpoint.json"):
                continue
            run_id = name[:-len(".checkpoint.json")]
            if not RUN_ID.fullmatch(run_id) or run_id in self.runs:
                continue
            if os.path.exists(self._result_path(run_id)):
                self._drop_checkpoint(run_id)  # it finished; only the clean-up was interrupted
                continue
            try:
                with open(self._checkpoint_path(run_id), encoding="utf-8") as stream:
                    data = json.load(stream)
                spec = data["spec"]
                if data.get("version") != CHECKPOINT_VERSION or spec["id"] != run_id:
                    raise ValueError("unsupported checkpoint")
                run = Run(spec["mode"], resolve_policy(spec["policy"]), spec.get("model"), spec.get("budget") or {},
                          run_id=run_id)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            run.spec, run.resume_data, run.head_sha = spec, data.get("agent"), data.get("head_sha")
            run.reviewer_model = spec.get("reviewer_model")
            run.self_review = spec.get("self_review", True)
            run.options = spec.get("options") or {}
            run.created = data.get("created", run.created)
            run.event_offset = int(data.get("next_event_id") or 0) + RESUME_EVENT_GAP
            if data.get("workdir") and os.path.isdir(data["workdir"]):
                remove_tree(data["workdir"])  # the old process's clone
            with self.lock:
                self.runs[run_id] = run
            self._interrupt(run, "The service restarted while this run was in progress")
            recovered.append(run_id)
            if automatic:
                try:
                    self.resume(run_id, automatic=True)
                except RunError:
                    pass
        return recovered

    def resume(self, run_id, token=None, automatic=False):
        """Continue an interrupted run from its last checkpoint, in a fresh clone of the same commit."""
        run = self.get(run_id)
        if not isinstance(run, Run) or run.status != INTERRUPTED or run.spec is None:
            raise RunError(409, f"Run is {run.status}, not interrupted")
        with self.lock:
            if self.active_count() >= self.max_active:
                raise RunError(429, "Too many active runs")
            run.status = "starting"
        run.automatic, run.note = automatic, None
        run.cancel_event.clear()
        spec = run.spec
        # The exact commit the run started from, whatever the ref points at now.
        repo = {"clone_url": spec["repo"]["clone_url"], "sha": run.head_sha or spec["repo"].get("sha"),
                "ref": None if run.head_sha else spec["repo"].get("ref")}
        if token:
            repo["token"] = token
        run.thread = threading.Thread(target=self._run, args=(run, repo, spec.get("goal"), spec.get("evidence"),
                                                              spec.get("history")), daemon=True)
        run.thread.start()
        return run

    def _cleanup(self, run):
        if run.session:
            try: run.session.close()
            except Exception: pass
            run.session = None
        if run.workdir:
            remove_tree(run.workdir)
            run.workdir = None

    # -- interactive turns ---------------------------------------------------------

    def _serve_session(self, run, workspace, provider, goal):
        # One thread owns the session for its whole life: the agent's SQLite
        # handles may only be used from the thread that opened them.
        run.session = KidoSession(workspace, permission_prompt=self._approval_prompt(run), policy=run.policy,
                                  provider=provider, budget=run.budget, model=run.model)
        if goal:
            run.status = "running"
            run.inbox.put(goal)
        else:
            run.set_status("idle")
        while not run.cancel_event.is_set():
            message = run.inbox.get()
            if message is None:
                break
            self._turn(run, message)
        last = run.result
        self._finish(run, RunResult(status="cancelled", summary=last.summary if last else "Session closed",
                                    changed_files=run.session.changes(), steps=last.steps if last else 0,
                                    violations=last.violations if last else []))

    def send_message(self, run_id, message):
        run = self.get(run_id)
        if run.mode != "interactive":
            raise RunError(409, "Only interactive runs accept messages")
        if not (isinstance(message, str) and message.strip()):
            raise RunError(400, "message is required")
        with self.lock:
            if run.status != "idle" or run.session is None:
                raise RunError(409, f"Run is {run.status}")
            run.status = "running"
        run.inbox.put(message)

    def _turn(self, run, message):
        run.set_status("running")
        run.emit("user_message", {"message": message})
        result = run.session.send(message, on_event=run.emit)
        run.result = result
        run.emit("turn_done", result.to_dict())
        if not run.cancel_event.is_set():
            run.set_status("idle")

    def _approval_prompt(self, run):
        def prompt(operation, path, diff):
            change_id = uuid.uuid4().hex[:12]
            waiter = threading.Event()
            request = {"operation": operation, "path": path, "diff": diff}
            run.approvals[change_id] = {"event": waiter, "decision": "reject", "request": request}
            run.emit("approval_required", {"change_id": change_id, **request})
            deadline = time.time() + self.approval_timeout
            while not waiter.wait(0.25):
                if run.cancel_event.is_set() or time.time() > deadline:
                    break
            decision = run.approvals.pop(change_id)["decision"]
            run.emit("approval_resolved", {"change_id": change_id, "decision": decision})
            return decision
        return prompt

    def approve(self, run_id, change_id, decision):
        run = self.get(run_id)
        if decision not in {"approve", "reject", "session"}:
            raise RunError(400, "decision must be approve, reject or session")
        pending = run.approvals.get(change_id)
        if pending is None:
            raise RunError(404, "No pending change with that id")
        pending["decision"] = decision
        pending["event"].set()

    def changes(self, run_id):
        run = self.get(run_id)
        if run.session is not None:
            return run.session.changes()
        return run.result.changed_files if run.result else []

    def cancel(self, run_id):
        run = self.get(run_id)
        if isinstance(run, StoredRun):
            return run
        if run.status == INTERRUPTED:
            self._finish(run, RunResult(status="cancelled", summary="Cancelled while interrupted"))
            return run
        run.cancel_event.set()
        if run.mode == "interactive":
            session = run.session
            if session is not None:
                session.cancel()
            run.inbox.put(None)
            if run.thread is not None and run.thread is not threading.current_thread():
                run.thread.join(timeout=10)
        return run

    # -- expiry --------------------------------------------------------------------

    def sweep(self, now=None):
        now = now or time.time()
        for run in list(self.runs.values()):
            if run.mode == "interactive" and run.status == "idle" and now - run.updated > self.session_ttl:
                self.cancel(run.id)
            elif run.status in TERMINAL and now - run.updated > self.retention:
                self.runs.pop(run.id, None)
            elif run.status == INTERRUPTED and now - run.updated > self.result_retention:
                self.runs.pop(run.id, None)
                self._drop_checkpoint(run.id)
        try:
            for name in os.listdir(self.results_dir):
                path = os.path.join(self.results_dir, name)
                if (name.endswith(".json") and not name.endswith(".checkpoint.json")
                        and now - os.path.getmtime(path) > self.result_retention):
                    os.unlink(path)
        except OSError:
            pass

    def start_sweeper(self, interval=60):
        def loop():
            while not self._stop.wait(interval):
                self.sweep()
        threading.Thread(target=loop, daemon=True).start()

    def shutdown(self):
        self._stop.set()
        for run in list(self.runs.values()):
            run.cancel_event.set()
