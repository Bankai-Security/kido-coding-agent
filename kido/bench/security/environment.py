"""The container Kido's run_command tool runs in during a benchmark task.

It is one long-lived container of the task's own image, so the project's dependencies, toolchain and installed
packages are all there. Before Kido's first command it is cleaned the way the grader's inputs must be: the
grading script and patch slot are deleted and the project's Git history is removed, so no command can read the
test that scores the task or the upstream fix. It has no network at all.

Before each command, the host copies in every file Kido has changed so far (and restores or deletes the ones it
changed back), then runs the command in the project directory. Nothing flows the other way: the submitted
patch is always the diff of Kido's own workspace.
"""

import base64
import hashlib
import io
import shlex
import tarfile
import time
from pathlib import PurePosixPath

from kido.bench.security import patcheval, swe
from kido.tools.commands import command_script, truncate  # noqa: F401  (re-exported for tests)

# Long enough for the model to think through several steps without running anything. If the container
# still stops, the next command starts a new one and Kido is told what was lost.
IDLE_TIMEOUT = 900
SETUP_TIMEOUT = 300
# Bash that readies a task container for commands and prints the work directory, and what every command
# runs after (SWE-bench images keep the project's Python in a conda environment).
SETUP = {patcheval.NAME: (patcheval.environment_script, ""),
         swe.NAME: (swe.environment_script,
                    "source /opt/miniconda3/etc/profile.d/conda.sh >/dev/null 2>&1 && conda activate testbed "
                    ">/dev/null 2>&1; ")}
RESTART_NOTE = ("The command environment was restarted: your file edits were copied in again, but anything "
                "earlier commands created (for example files under /tmp) is gone.")


def sync_archive(files):
    """``files`` maps workspace-relative paths to base64 content, or None for a deleted file.

    Returns ``(gzipped tar of the present files, paths to delete)``. Paths must stay inside the project."""
    buffer = io.BytesIO()
    deleted = []
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, content in sorted(files.items()):
            relative = PurePosixPath(path)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts or "\\" in path:
                raise ValueError(f"unsafe path {path!r}")
            if content is None:
                deleted.append(relative.as_posix())
                continue
            data = base64.b64decode(content)
            info = tarfile.TarInfo(relative.as_posix())
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue(), deleted


class TaskEnvironment:
    """One task's command container (PatchEval, SWE-bench). ``run(request)`` is the host side of ``KIDO_EXEC``."""

    def __init__(self, backend, task, costs, cpu=1.0, memory=2048, lifetime=3600):
        if task.get("benchmark") not in SETUP:
            raise ValueError(f"run_command environments exist for {', '.join(sorted(SETUP))} tasks only")
        self.setup, self.prefix = SETUP[task["benchmark"]]
        self.backend, self.task, self.costs = backend, task, costs
        self.cpu, self.memory, self.lifetime = cpu, memory, lifetime
        self.sandbox = None
        self.workdir = None
        self.started = None
        self.synced = {}
        self.restarts = 0
        self.commands = 0

    def _start(self):
        self.sandbox = self.backend._sandbox(self.backend.image(self.task["image"]), self.cpu, self.memory,
                                             self.lifetime, network=False, idle_timeout=IDLE_TIMEOUT)
        self.started = time.monotonic()
        self.synced = {}
        code, stdout, stderr = self.backend._run(self.sandbox, self.setup(self.task),
                                                 timeout=SETUP_TIMEOUT)
        lines = (stdout or "").strip().splitlines()
        if code != 0 or not lines:
            self.close()
            raise RuntimeError(f"setting up the command environment failed (exit {code}): {(stderr or '')[-500:]}")
        self.workdir = lines[-1].strip()

    def _sync(self, files):
        changed = {path: content for path, content in files.items()
                   if self.synced.get(path, "") != _digest(content)}
        if not changed:
            return
        archive, deleted = sync_archive(changed)
        workdir = shlex.quote(self.workdir)
        self.backend._write(self.sandbox, "/tmp/kido-sync.tgz", archive)
        script = f"cd {workdir} && tar -xzf /tmp/kido-sync.tgz && rm -f /tmp/kido-sync.tgz"
        if deleted:
            script += " && rm -f -- " + " ".join(shlex.quote(path) for path in deleted)
        code, stdout, stderr = self.backend._run(self.sandbox, script, timeout=120)
        if code != 0:
            raise RuntimeError(f"copying your edits in failed: {(stderr or stdout or '')[-500:]}")
        self.synced.update({path: _digest(content) for path, content in changed.items()})

    def _dead(self):
        try:
            return self.sandbox is None or self.sandbox.poll() is not None
        except Exception:
            return True

    def run(self, request):
        command = request.get("command")
        timeout = int(request.get("timeout") or 120)
        files = request.get("files") or {}
        if not isinstance(command, str) or not command.strip():
            return {"error": "empty command"}
        note = None
        for attempt in range(2):
            try:
                if self.sandbox is None:
                    if self.started is not None:
                        self.restarts += 1
                        note = RESTART_NOTE
                    self._start()
                self._sync(files)
                started = time.monotonic()
                code, stdout, stderr = self.backend._run(self.sandbox, command_script(self.workdir, self.prefix + command, timeout),
                                                         timeout=timeout + 30)
                break
            except Exception as error:
                if attempt == 0 and self._dead():
                    self._stop()
                    continue
                return {"error": f"{type(error).__name__}: {error}"[:2000]}
        self.commands += 1
        elapsed = time.monotonic() - started
        output = truncate(((stdout or "") + (stderr or "")).strip())
        result = {"exit_code": code, "output": output,
                  "timed_out": code == 124 or (code == 137 and elapsed >= timeout)}
        if note:
            result["note"] = note
        return result

    def _stop(self):
        """Stop the container and bill it; the next command starts a new one."""
        if self.sandbox is not None:
            try:
                self.sandbox.terminate()
            except Exception:
                pass
            self.sandbox = None
        if self.started is not None:
            from kido.bench.security.runner import sandbox_cost
            self.costs.append(sandbox_cost(time.monotonic() - self.started, self.cpu, self.memory))

    def close(self):
        self._stop()
        self.started = None


def _digest(content):
    return "deleted" if content is None else hashlib.sha256(content.encode("ascii")).hexdigest()
