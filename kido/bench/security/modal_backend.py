"""Containers on Modal (https://modal.com) for the security benchmarks.

Needs ``pip install modal`` and ``modal setup`` on the machine that runs the benchmark, and, unless Kido runs
locally, a Modal secret holding the OpenRouter key:

    modal secret create kido-openrouter KIDO_API_KEY=sk-or-...

Every container is a Sandbox with a hard ``timeout`` and an ``idle_timeout``, and it is terminated as soon as
its step ends, so nothing is left running (and billed) after a crash of this process.
"""

import io
import json
import re
import shlex
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from kido.bench.security import patcheval
from kido.bench.security.project_checks import Project, changed_paths
from kido.bench.security.common import RESULT_MARKER, solve, workspace_diff

KIDO_ROOT = Path(__file__).resolve().parents[3]
APP_NAME = "kido-security-bench"
SECRET_NAME = "kido-openrouter"
MODEL_DOMAIN = "openrouter.ai"
IDLE_TIMEOUT = 300


def _shell_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


# Pinned so every run navigates with the same analyzers (TypeScript 7 has no language service API).
TYPESCRIPT_VERSION = "5.8.3"
GO_VERSION = "1.26.1"
GOPLS_VERSION = "v0.25.0"


# An image name of the form ``dockerfile:<path>`` is built by Modal from that Dockerfile (context: its folder).
DOCKERFILE_PREFIX = "dockerfile:"


def kido_requirements(root=KIDO_ROOT):
    """Kido's runtime dependencies and its tree-sitter and navigation extras, read from pyproject.toml."""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    return [*project["dependencies"], *extras["treesitter"], *extras["navigation"]]


def extract(tarball, target):
    """Unpack a gzipped tar of a benchmark project, refusing members that would land outside ``target``."""
    target = Path(target).resolve()
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        for member in archive.getmembers():
            destination = (target / member.name).resolve()
            if destination != target and target not in destination.parents:
                raise ValueError(f"unsafe path in project archive: {member.name}")
            if member.issym() or member.islnk():
                continue  # links could point outside the workspace; Kido does not need them
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                destination.write_bytes(source.read() if source else b"")
    return target


class LocalAgent:
    """Runs Kido in this process, on a temporary copy of the project. Needs KIDO_API_KEY locally."""

    def run_agent(self, task, tarball, settings, validate=None, commands=None):
        with tempfile.TemporaryDirectory(prefix="kido-security-") as temp:
            workspace = extract(tarball, Path(temp) / "repo")
            agent_task = {key: value for key, value in task.items() if key != "grading"}
            record = solve(agent_task, workspace, settings=settings,
                           validate=(lambda root: validate(workspace_diff(root))) if validate else None,
                           command_request=commands)
        record["sandbox_usd"] = 0.0
        return record


KEEP_ALIVE = ("sleep", "infinity")


class ModalBackend:
    def __init__(self, app_name=APP_NAME, secret_name=SECRET_NAME, local_agent=False, agent_cpu=1.0,
                 agent_memory=2048, agent_timeout=1800, egress_lock=True):
        import modal  # imported here so the rest of Kido never needs it

        self.modal = modal
        self.app = modal.App.lookup(app_name, create_if_missing=True)
        self.secret_name = secret_name
        self.local = LocalAgent() if local_agent else None
        self.agent_cpu, self.agent_memory, self.agent_timeout = agent_cpu, agent_memory, agent_timeout
        self.egress_lock = egress_lock
        self._images = {}
        self._kido_image = None
        self._lock = threading.Lock()

    # -- images -----------------------------------------------------------------------------------------
    def image(self, tag):
        with self._lock:
            if tag not in self._images:
                if tag.startswith(DOCKERFILE_PREFIX):  # built by Modal from a local Dockerfile, no registry
                    dockerfile = Path(tag[len(DOCKERFILE_PREFIX):])
                    self._images[tag] = self.modal.Image.from_dockerfile(dockerfile, context_dir=dockerfile.parent)
                else:
                    self._images[tag] = self.modal.Image.from_registry(tag)
            return self._images[tag]

    def kido_image(self):
        with self._lock:
            if self._kido_image is None:
                self._kido_image = (
                    self.modal.Image.debian_slim(python_version="3.12")
                    .apt_install("git", "curl", "ca-certificates", "nodejs", "npm")
                    .pip_install(*kido_requirements())
                    # The navigate tool's analyzers for JavaScript/TypeScript and Go. Each step may fail
                    # without failing the image: the tool then works for the other languages.
                    .run_commands(f"npm install -g typescript@{TYPESCRIPT_VERSION} || true",
                                  f"(curl -fsSL https://go.dev/dl/go{GO_VERSION}.linux-amd64.tar.gz | tar -C /usr/local -xz"
                                  f" && GOBIN=/usr/local/bin /usr/local/go/bin/go install "
                                  f"golang.org/x/tools/gopls@{GOPLS_VERSION}) || true")
                    .env({"PYTHONPATH": "/opt/kido", "KIDO_STATE_DIR": "/tmp/kido-state", "KIDO_LOOKUPS": "0",
                          "PYTHONUNBUFFERED": "1",
                          "PATH": "/usr/local/go/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"})
                    .add_local_dir(str(KIDO_ROOT / "kido"), remote_path="/opt/kido/kido",
                                   ignore=["**/__pycache__", "**/*.pyc"]))
            return self._kido_image

    # -- one container, one step ------------------------------------------------------------------------
    def _sandbox(self, image, cpu, memory, timeout, network=True, **extra):
        idle_timeout = extra.pop("idle_timeout", IDLE_TIMEOUT)
        # Kido runs everything with exec, so the container itself only has to stay up. Given no command, Modal
        # runs the image's own, and some exit at once: maven:* runs a bare `mvn`, which fails for want of a goal.
        return self.modal.Sandbox.create(*KEEP_ALIVE, app=self.app, image=image, cpu=cpu, memory=memory, timeout=timeout,
                                         idle_timeout=idle_timeout, block_network=not network, **extra)

    def _outbound_domains(self, domains):
        if hasattr(self.modal, "OutboundPolicy"):
            return {"outbound_policy": self.modal.OutboundPolicy(routes=[
                self.modal.OutboundRoute.tls(domains=list(domains)), self.modal.OutboundRoute.any().block()])}
        return {"outbound_domain_allowlist": list(domains)}

    def _write(self, sandbox, path, content):
        directory = path.rsplit("/", 1)[0] or "/"
        process = sandbox.exec("bash", "-c", f"mkdir -p {_shell_quote(directory)} && cat > {_shell_quote(path)}")
        data = memoryview(content if isinstance(content, bytes) else content.encode("utf-8"))
        chunk_size = 1024 * 1024  # Below the 2 MiB limit of Modal's smaller stdin transport.
        for offset in range(0, len(data), chunk_size):
            process.stdin.write(data[offset:offset + chunk_size])
            process.stdin.drain()
        process.stdin.write_eof()
        process.stdin.drain()
        if process.wait() != 0:
            raise RuntimeError(f"could not write {path}: {process.stderr.read()}")

    @staticmethod
    def _run(sandbox, script, binary=False, timeout=None):
        process = sandbox.exec("bash", "-c", script, text=not binary, timeout=timeout)
        output = {}
        # Read both streams at once so a chatty stderr cannot stall stdout.
        reader = threading.Thread(target=lambda: output.setdefault("stderr", process.stderr.read()))
        reader.start()
        stdout = process.stdout.read()
        reader.join()
        stderr = output.get("stderr") or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        return process.wait(), stdout, stderr

    def execute(self, image, script, files=None, binary=False, cpu=1, memory=2048, timeout=900, network=True,
                domains=None):
        """Run ``script`` in a fresh container. ``domains`` limits the network to those hosts."""
        started = time.monotonic()
        extra = self._outbound_domains(domains) if domains else {}
        sandbox = self._sandbox(self.image(image), cpu, memory, timeout, network, **extra)
        try:
            for path, content in (files or {}).items():
                self._write(sandbox, path, content)
            code, stdout, stderr = self._run(sandbox, script, binary=binary, timeout=timeout - 30)
        finally:
            sandbox.terminate()
        return {"code": code, "stdout": stdout, "stderr": stderr, "seconds": time.monotonic() - started}

    def _project_check(self, source, patch, check, costs, deadline=None):
        from kido.bench.security.runner import sandbox_cost

        started = time.monotonic()
        # Allow both 300s stages, archive transfer, report inspection and teardown.
        def available(limit):
            return limit if deadline is None else min(limit, int(deadline - time.monotonic()))

        lifetime = available(720)
        if lifetime < 5:
            return {"status": "unavailable", "diagnostics": "Worker time budget reached", "check": check.label}
        sandbox = self._sandbox(self.image(check.image), 2, 4096, lifetime, idle_timeout=lifetime,
                                **self._outbound_domains(check.domains))
        try:
            self._write(sandbox, "/tmp/project.tgz", source)
            prepare = "mkdir /tmp/kido-check && cd /tmp/kido-check && tar xzf /tmp/project.tgz"
            if patch is not None:
                self._write(sandbox, "/tmp/change.diff", patch)
                prepare += " && git apply /tmp/change.diff"
            cwd = "cd " + shlex.quote("/tmp/kido-check/" + check.root)
            if check.setup:
                prepare += " && " + cwd + " && " + check.setup
            if check.java_tests:
                # Require fresh JUnit reports, including for reactor builds that tolerate zero matching tests.
                report_dir = r"\( -path '*/target/surefire-reports/*' -o -path '*/build/test-results/test/*' \)"
                report_names = " -o ".join("-name " + shlex.quote("TEST-" + name + ".xml") for name in check.java_tests)
                reports = "find . -type f " + report_dir + r" \( " + report_names + r" \)"
                prepare += " && " + cwd + " && " + reports + " -delete"
            for stage, command in (("setup", prepare), ("check", cwd + " && " + check.command)):
                script = ("(" + command + ") > /tmp/check.log 2>&1; rc=$?; "
                          "if [ \"$rc\" != 0 ]; then grep -m1 -A12 -E "
                          "'(\\.java:|--- FAIL:|^FAIL |^FAILED |AssertionError|^E +)' "
                          "/tmp/check.log | head -c 2200; fi; tail -c 1600 /tmp/check.log; exit $rc")
                timeout = available(300)
                if timeout < 1:
                    return {"status": "unavailable", "diagnostics": "Worker time budget reached", "check": check.label}
                code, stdout, stderr = self._run(sandbox, script, timeout=timeout)
                log = (stdout + stderr).strip()
                if code:
                    infra_error = re.search(r"Could not transfer artifact|network is unreachable|Could not resolve host|"
                                            r"EAI_AGAIN|TLS handshake timeout|Temporary failure in name resolution",
                                            log, re.I)
                    status = ("unavailable" if stage == "setup" or patch is None or infra_error
                              or code < 0 or code == 124 else "failed")
                    return {"status": status, "diagnostics": log[-4000:], "check": check.label, "phase": stage}
            if check.java_tests:
                code, output, _ = self._run(sandbox, cwd + " && " + reports +
                                            r" -exec grep -h -m1 '<testsuite ' {} \; | cut -c1-4096", timeout=30)
                ran = set()
                for header in output.splitlines():
                    attrs = dict(re.findall(r'''\b(name|tests|skipped)="([^"]*)"''', header))
                    total, skipped = attrs.get("tests", ""), attrs.get("skipped", "0")
                    if total.isdecimal() and skipped.isdecimal() and int(total) > int(skipped):
                        ran.add(attrs.get("name"))
                if code or not set(check.java_tests).issubset(ran):
                    return {"status": "unavailable", "diagnostics": "Missing executed tests in JUnit reports",
                            "check": check.label}
            if check.command.startswith("go test "):
                code, _, _ = self._run(sandbox, "grep -E '^ok[[:space:]]' /tmp/check.log | "
                                       "grep -qvF '[no tests to run]'", timeout=10)
                if code:
                    return {"status": "unavailable", "diagnostics": "No Go tests ran", "check": check.label}
            elif "No tests found" in log:
                return {"status": "unavailable", "diagnostics": "No tests ran", "check": check.label}
            return {"status": "passed", "check": check.label}
        finally:
            sandbox.terminate()
            costs.append(sandbox_cost(time.monotonic() - started, 2, 4096))

    def _validator(self, task, tarball, costs):
        from kido.bench.security.runner import sandbox_cost

        source = tarball
        project = None
        baselines = {}
        java = task["benchmark"] == "vul4j"

        def validate(patch, deadline=None):
            nonlocal source, project
            if project is None:
                if not java:
                    timeout = 900 if deadline is None else min(900, int(deadline - time.monotonic()))
                    if timeout <= 30:
                        return {"status": "unavailable", "diagnostics": "No time left to export project tests"}
                    step = self.execute(task["image"], patcheval.project_tests_archive(task), binary=True,
                                        network=False, timeout=timeout)
                    costs.append(sandbox_cost(step["seconds"], 1, 2048))
                    if step["code"]:
                        return {"status": "unavailable", "diagnostics": "Could not export committed project files"}
                    source = step["stdout"]
                project = Project(source, java_sources=java)
            paths = changed_paths(patch)
            checks = project.java(paths, task.get("pov_tests", [task.get("evidence", "")])) if java else project.focused(paths, task["language"])
            if not checks:
                return {"status": "unavailable", "diagnostics": "No matching project check for the edited files"}
            results = []
            limits = {} if deadline is None else {"deadline": deadline}
            for check in checks:
                if check not in baselines:
                    baselines[check] = self._project_check(source, None, check, costs, **limits)
                if baselines[check]["status"] != "passed":
                    if java and not check.java_tests:
                        return {**baselines[check], "phase": "baseline", "status": "unavailable"}
                    results.append({**baselines[check], "phase": "baseline", "status": "unavailable"})
                    continue
                result = self._project_check(source, patch, check, costs, **limits)
                results.append(result)
                if result["status"] == "failed" or (java and not check.java_tests and result["status"] != "passed"):
                    return result
            unavailable = next((r for r in results if r["status"] == "unavailable"), None)
            return unavailable or {"status": "passed", "checks": [r["check"] for r in results]}

        return validate

    def _worker_with_validation(self, sandbox, validate, commands=None, timeout=None):
        timeout = self.agent_timeout - 60 if timeout is None else timeout
        reply_deadline = time.monotonic() + max(1, timeout - 30)
        process = sandbox.exec("python", "-m", "kido.bench.security.worker", "/work/task.json", "/work/repo",
                               str(max(1, timeout - 30)), timeout=timeout)
        errors = []
        reader = threading.Thread(target=lambda: errors.append(process.stderr.read()))
        reader.start()
        result = []
        pending = ""
        write_lock = threading.Lock()
        handlers = []

        def answer(kind, body):
            # Each request is handled in its own thread: parallel attempts wait on the host at the same time.
            number = None
            try:
                request = json.loads(body)
                number = request.pop("id", None)
                if kind == "KIDO_VALIDATE":
                    reply = validate(request.get("patch", ""))
                else:
                    reply = commands(request)
            except Exception as error:
                reply = ({"status": "unavailable", "diagnostics": str(error)[:2000]} if kind == "KIDO_VALIDATE"
                         else {"error": f"{type(error).__name__}: {error}"[:2000]})
            if time.monotonic() < reply_deadline:
                with write_lock:
                    try:
                        process.stdin.write((json.dumps({"id": number, "reply": reply}) + "\n").encode())
                        process.stdin.drain()
                    except Exception:
                        pass

        try:
            for chunk in process.stdout:
                pending += chunk
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    kind = "KIDO_VALIDATE" if line.startswith("KIDO_VALIDATE ") else (
                        "KIDO_EXEC" if line.startswith("KIDO_EXEC ") and commands is not None else None)
                    if kind:
                        handler = threading.Thread(target=answer, args=(kind, line[len(kind) + 1:]), daemon=True)
                        handler.start()
                        handlers.append(handler)
                    elif line.startswith(RESULT_MARKER):
                        result.append(line)
            code = process.wait()
        finally:
            for handler in handlers:
                handler.join(timeout=5)
            reader.join()
        return code, "\n".join(result), "".join(errors)

    def run_agent(self, task, tarball, settings):
        from kido.bench.security.runner import sandbox_cost

        costs = []
        validate = None
        if task.get("benchmark") in {"patcheval", "vul4j"}:
            check = self._validator(task, tarball, costs)
            serial = threading.Lock()  # parallel attempts may ask at once; the validator keeps baselines

            def validate(patch, deadline=None):
                with serial:
                    return check(patch, deadline=deadline)
        environment = None
        environment_costs = []
        if settings.get("commands"):
            from kido.bench.security.environment import EnvironmentPool
            try:
                environment = EnvironmentPool(self, task, environment_costs, lifetime=self.agent_timeout,
                                              source=tarball)
            except ValueError as error:  # e.g. a Vul4J project without a Maven or Gradle build
                print(f"[{task['id']}] no command environment: {error}", file=sys.stderr, flush=True)
        try:
            if self.local:
                record = self.local.run_agent(task, tarball, settings, validate,
                                              environment.run if environment else None)
                record["sandbox_usd"] += sum(costs)
            else:
                record = self._run_agent_in_modal(task, tarball, settings, validate, environment, costs)
        finally:
            if environment is not None:
                environment.close()  # billed into environment_costs
        if environment is not None:
            record["sandbox_usd"] += sum(environment_costs)
            record["commands_run"] = environment.commands
            record["environment_restarts"] = environment.restarts
            record["command_failures"] = environment.failures
            record["command_errors"] = environment.errors
        return record

    def _run_agent_in_modal(self, task, tarball, settings, validate, environment, costs):
        from kido.bench.security.runner import sandbox_cost

        started = time.monotonic()
        extra = {"secrets": [self.modal.Secret.from_name(self.secret_name)]}
        if self.egress_lock:
            # The agent container can reach the model API and nothing else: no advisories, no upstream fix.
            extra.update(self._outbound_domains([MODEL_DOMAIN]))
        sandbox = self._sandbox(self.kido_image(), self.agent_cpu, self.agent_memory, self.agent_timeout,
                                idle_timeout=self.agent_timeout, **extra)
        deadline = time.monotonic() + self.agent_timeout
        try:
            self._write(sandbox, "/work/project.tar.gz", tarball)
            # Grading data (hidden tests, reference patch) stays on the host.
            agent_task = {key: value for key, value in task.items() if key != "grading"}
            self._write(sandbox, "/work/task.json", json.dumps({"task": agent_task, "settings": settings, "validate": bool(validate),
                                                               "commands": environment is not None}))
            code, _, stderr = self._run(sandbox, "mkdir -p /work/repo && tar -xzf /work/project.tar.gz -C /work/repo "
                                                 "&& rm /work/project.tar.gz")
            if code != 0:
                raise RuntimeError(f"unpacking the project failed: {stderr[-2000:]}")
            if validate or environment:
                remaining = int(deadline - time.monotonic()) - 30
                if remaining <= 30:
                    raise RuntimeError("Project setup exhausted the agent sandbox time budget")
                code, stdout, stderr = self._worker_with_validation(
                    sandbox, (lambda patch: validate(patch, deadline=deadline - 75)) if validate else
                    (lambda patch: {"status": "unavailable"}),
                    environment.run if environment else None, timeout=remaining)
            else:
                code, stdout, stderr = self._run(sandbox, "cd /work && python -m kido.bench.security.worker "
                                                          "/work/task.json /work/repo",
                                                 timeout=self.agent_timeout - 60)
        finally:
            sandbox.terminate()
        lines = [line for line in stdout.splitlines() if line.startswith(RESULT_MARKER)]
        if not lines:
            raise RuntimeError(f"agent exited {code} without a result: {stderr[-3000:]}")
        record = json.loads(lines[-1][len(RESULT_MARKER):])
        record["agent_log"] = stderr[-6000:]
        seconds = time.monotonic() - started
        record["sandbox_usd"] = sandbox_cost(seconds, self.agent_cpu, self.agent_memory) + sum(costs)
        return record
