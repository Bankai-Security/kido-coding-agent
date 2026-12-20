"""Containers on Modal (https://modal.com) for the security benchmarks.

Needs ``pip install modal`` and ``modal setup`` on the machine that runs the benchmark, and, unless Kido runs
locally, a Modal secret holding the OpenRouter key:

    modal secret create kido-openrouter KIDO_API_KEY=sk-or-...

Every container is a Sandbox with a hard ``timeout`` and an ``idle_timeout``, and it is terminated as soon as
its step ends, so nothing is left running (and billed) after a crash of this process.
"""

import io
import json
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from kido.bench.security.common import RESULT_MARKER, solve

KIDO_ROOT = Path(__file__).resolve().parents[3]
APP_NAME = "kido-security-bench"
SECRET_NAME = "kido-openrouter"
MODEL_DOMAIN = "openrouter.ai"
IDLE_TIMEOUT = 300


def _shell_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


def kido_requirements(root=KIDO_ROOT):
    """Kido's runtime dependencies and its tree-sitter extra, read from pyproject.toml."""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return [*project["dependencies"], *project["optional-dependencies"]["treesitter"]]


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

    def run_agent(self, task, tarball, settings):
        with tempfile.TemporaryDirectory(prefix="kido-security-") as temp:
            workspace = extract(tarball, Path(temp) / "repo")
            record = solve(task, workspace, settings=settings)
        record["sandbox_usd"] = 0.0
        return record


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
                self._images[tag] = self.modal.Image.from_registry(tag)
            return self._images[tag]

    def kido_image(self):
        with self._lock:
            if self._kido_image is None:
                self._kido_image = (
                    self.modal.Image.debian_slim(python_version="3.12")
                    .apt_install("git")
                    .pip_install(*kido_requirements())
                    .env({"PYTHONPATH": "/opt/kido", "KIDO_STATE_DIR": "/tmp/kido-state", "KIDO_LOOKUPS": "0",
                          "PYTHONUNBUFFERED": "1"})
                    .add_local_dir(str(KIDO_ROOT / "kido"), remote_path="/opt/kido/kido",
                                   ignore=["**/__pycache__", "**/*.pyc"]))
            return self._kido_image

    # -- one container, one step ------------------------------------------------------------------------
    def _sandbox(self, image, cpu, memory, timeout, network=True, **extra):
        return self.modal.Sandbox.create(app=self.app, image=image, cpu=cpu, memory=memory, timeout=timeout,
                                         idle_timeout=IDLE_TIMEOUT, block_network=not network, **extra)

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

    def execute(self, image, script, files=None, binary=False, cpu=1, memory=2048, timeout=900, network=True):
        started = time.monotonic()
        sandbox = self._sandbox(self.image(image), cpu, memory, timeout, network)
        try:
            for path, content in (files or {}).items():
                self._write(sandbox, path, content)
            code, stdout, stderr = self._run(sandbox, script, binary=binary, timeout=timeout - 30)
        finally:
            sandbox.terminate()
        return {"code": code, "stdout": stdout, "stderr": stderr, "seconds": time.monotonic() - started}

    def run_agent(self, task, tarball, settings):
        if self.local:
            return self.local.run_agent(task, tarball, settings)
        from kido.bench.security.runner import sandbox_cost

        started = time.monotonic()
        extra = {"secrets": [self.modal.Secret.from_name(self.secret_name)]}
        if self.egress_lock:
            # The agent container can reach the model API and nothing else: no advisories, no upstream fix.
            modal = self.modal
            if hasattr(modal, "OutboundPolicy"):
                extra["outbound_policy"] = modal.OutboundPolicy(routes=[
                    modal.OutboundRoute.tls(domains=[MODEL_DOMAIN]), modal.OutboundRoute.any().block()])
            else:  # Modal clients before the route-based policy
                extra["outbound_domain_allowlist"] = [MODEL_DOMAIN]
        sandbox = self._sandbox(self.kido_image(), self.agent_cpu, self.agent_memory, self.agent_timeout, **extra)
        try:
            self._write(sandbox, "/work/project.tar.gz", tarball)
            self._write(sandbox, "/work/task.json", json.dumps({"task": task, "settings": settings}))
            code, _, stderr = self._run(sandbox, "mkdir -p /work/repo && tar -xzf /work/project.tar.gz -C /work/repo "
                                                 "&& rm /work/project.tar.gz")
            if code != 0:
                raise RuntimeError(f"unpacking the project failed: {stderr[-2000:]}")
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
        record["sandbox_usd"] = sandbox_cost(seconds, self.agent_cpu, self.agent_memory)
        return record
