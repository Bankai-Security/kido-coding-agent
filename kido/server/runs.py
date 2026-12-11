"""Run bookkeeping for ``kido serve``: clones, threads, events, approvals, expiry.

Kept free of any web framework so it can be tested and reused directly.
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

from kido.api import KidoSession, RunResult, resolve_policy, run_task

TERMINAL = {"completed", "failed", "cancelled"}
RUN_ID = re.compile(r"[0-9a-f]{32}")
MODES = {"remediation", "interactive", "pipeline"}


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
    def __init__(self, mode, policy, model, budget):
        self.id = uuid.uuid4().hex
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

    def emit(self, event, data=None):
        with self.condition:
            self.events.append({"id": len(self.events), "event": event, "data": data or {}, "at": time.time()})
            self.updated = time.time()
            self.condition.notify_all()

    def events_after(self, index):
        with self.condition:
            return self.events[index:]

    def set_status(self, status):
        self.status = status
        self.emit("status", {"status": status})

    def summary(self):
        return {"id": self.id, "mode": self.mode, "status": self.status, "head_sha": self.head_sha,
                "policy": self.policy.to_dict(), "created": self.created, "updated": self.updated,
                "pending_approvals": [{"change_id": cid, **info["request"]} for cid, info in list(self.approvals.items())],
                "result": self.result.to_dict() if self.result else None}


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

    def events_after(self, index):
        return []

    def summary(self):
        return {**self._summary, "restored": True}


class RunManager:
    def __init__(self, provider_factory, *, allow_local_repos=False, max_active=4, session_ttl=1800,
                 retention=3600, approval_timeout=900, workdir_root=None, results_dir=None, result_retention=86400):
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

    def _store(self, run):
        # Results survive a restart so the caller can still collect them; live runs cannot.
        try:
            temporary = self._result_path(run.id) + ".tmp"
            with open(temporary, "w", encoding="utf-8") as stream:
                json.dump(run.summary(), stream)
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
        return sum(run.status not in TERMINAL for run in self.runs.values())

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
        with self.lock:
            if self.active_count() >= self.max_active:
                raise RunError(429, "Too many active runs")
            run = Run(mode, policy, body.get("model"), budget)
            self.runs[run.id] = run
        repo = dict(repo)
        run.self_review = body.get("self_review", True) is not False
        run.thread = threading.Thread(target=self._run, args=(run, repo, goal, body.get("evidence"),
                                                              body.get("history")), daemon=True)
        run.thread.start()
        return run

    def _run(self, run, repo, goal, evidence, history):
        try:
            run.workdir = tempfile.mkdtemp(prefix="kido-run-", dir=self.workdir_root)
            workspace = os.path.join(run.workdir, "repo")
            run.emit("cloning", {"ref": repo.get("ref"), "sha": repo.get("sha")})
            run.head_sha = clone_repository(repo, workspace, allow_local=self.allow_local_repos)
            repo.pop("token", None)
            if run.cancel_event.is_set():
                return self._finish(run, RunResult(status="cancelled", summary="Cancelled before start"))
            run.emit("cloned", {"head_sha": run.head_sha})
            provider = self.provider_factory(run.model)
            if run.mode == "interactive":
                return self._serve_session(run, workspace, provider, goal)
            run.set_status("running")
            result = run_task(workspace, goal, evidence=evidence, policy=run.policy, provider=provider,
                              budget=run.budget, model=run.model, on_event=run.emit, cancel_event=run.cancel_event,
                              history=history, self_review=run.self_review)
            self._finish(run, result)
        except RunError as error:
            self._finish(run, RunResult(status="error", summary=str(error)))
        except Exception as error:
            self._finish(run, RunResult(status="error", summary=f"{type(error).__name__}: {error}"))

    def _finish(self, run, result):
        run.result = result
        # Remove the clone before the final status is visible, so callers never see a
        # finished run with a leftover workspace. The stored summary needs the final status.
        self._cleanup(run)
        run.set_status("cancelled" if result.status == "cancelled" else
                       "failed" if result.status == "error" else "completed")
        self._store(run)
        run.emit("done", result.to_dict())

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
        try:
            for name in os.listdir(self.results_dir):
                path = os.path.join(self.results_dir, name)
                if name.endswith(".json") and now - os.path.getmtime(path) > self.result_retention:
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
