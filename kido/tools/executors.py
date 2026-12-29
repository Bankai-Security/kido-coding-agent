"""Where run_command runs: a disposable container for headless runs, or the user's machine with approval.

``ContainerExecutor`` (headless runs, ``kido serve``, the Python API) starts one Docker or Podman container
per run from an image the operator chooses, with no network unless asked. The workspace is mounted read-only
at /kido-src and copied to /work; before each command the files Kido changed are copied over again (or
removed), so commands always see Kido's current edits. Nothing a command does reaches the workspace, so the
change set stays exactly Kido's own edits.

``HostExecutor`` (the interactive CLI) runs the command in the workspace itself, after the user approves it.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from kido.tools.commands import GUIDANCE, HOST_GUIDANCE, command_script, truncate

SOURCE = "/kido-src"
START_TIMEOUT = 900  # pulling an image can take a while
ENGINE_CHECK_TIMEOUT = 10


def detect_engine():
    return next((name for name in ("docker", "podman") if shutil.which(name)), None)


def devcontainer_image(root):
    """The ``image`` of the workspace's .devcontainer/devcontainer.json (or .devcontainer.json), if it names one.

    Only images are read; a devcontainer built from a Dockerfile, or composed, is not supported."""
    root = Path(root)
    for path in (root / ".devcontainer" / "devcontainer.json", root / ".devcontainer.json"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            # devcontainer.json allows comments and trailing commas.
            text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*[\s\S]*?\*/', lambda m: m.group(1) or "", text)
            text = re.sub(r",(\s*[}\]])", r"\1", text)
            try:
                image = json.loads(text).get("image")
            except (ValueError, AttributeError):
                return None
            return image if isinstance(image, str) and image.strip() else None
    return None


class ContainerExecutor:
    """run_command in a throwaway Docker or Podman container. Use one instance per run."""

    guidance = GUIDANCE

    def __init__(self, image, engine=None, network=False, cpus=None, memory=None, workdir="/work",
                 runner=subprocess.run):
        self.engine = engine or detect_engine()
        if not self.engine:
            raise RuntimeError("run_command in a container needs docker or podman on PATH")
        if not image:
            raise ValueError("a container image is required")
        self.image, self.network, self.cpus, self.memory = image, network, cpus, memory
        self.workdir = workdir
        self.runner = runner
        self.root = None
        self.changed_paths = lambda: []
        self.container = None
        self.touched = set()
        if not network:
            self.guidance = GUIDANCE
        else:
            self.guidance = GUIDANCE.replace("and no network access", "and network access")

    def attach(self, root, changed_paths):
        self.root = Path(root).resolve()
        self.changed_paths = changed_paths

    def _cli(self, *args, timeout=None):
        return self.runner([self.engine, *args], capture_output=True, timeout=timeout)

    def _start(self):
        if self.root is None:
            raise RuntimeError("the executor was not attached to a workspace")
        args = ["run", "-d", "--rm", "--entrypoint", "sleep",
                "--mount", f"type=bind,source={self.root},target={SOURCE},readonly"]
        if not self.network:
            args += ["--network", "none"]
        if self.cpus:
            args += ["--cpus", str(self.cpus)]
        if self.memory:
            args += ["--memory", str(self.memory)]
        started = self._cli(*args, self.image, "infinity", timeout=START_TIMEOUT)
        if started.returncode != 0:
            raise RuntimeError(f"could not start {self.image}: {_text(started.stderr)[-500:]}")
        self.container = _text(started.stdout).strip().splitlines()[-1]
        work = shlex.quote(self.workdir)
        copied = self._cli("exec", self.container, "sh", "-c", f"mkdir -p {work} && cp -a {SOURCE}/. {work}/",
                           timeout=START_TIMEOUT)
        if copied.returncode != 0:
            self.close()
            raise RuntimeError(f"could not copy the workspace into the container: {_text(copied.stderr)[-500:]}")
        self.touched = set()

    def _sync(self):
        """Copy every file Kido changed (or changed back) from the live read-only mount; remove deleted ones."""
        paths = set(self.changed_paths()) | self.touched
        self.touched = paths
        lines = []
        for path in sorted(paths):
            relative = PurePosixPath(path)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise ValueError(f"unsafe path {path!r}")
            source = shlex.quote(f"{SOURCE}/{relative}")
            target = shlex.quote(f"{self.workdir}/{relative}")
            parent = shlex.quote(f"{self.workdir}/{relative.parent}")
            lines.append(f"if [ -e {source} ]; then mkdir -p {parent} && cp -a {source} {target}; "
                         f"else rm -f {target}; fi")
        if lines:
            synced = self._cli("exec", self.container, "sh", "-c", "set -e\n" + "\n".join(lines), timeout=300)
            if synced.returncode != 0:
                raise RuntimeError(f"copying your edits in failed: {_text(synced.stderr)[-500:]}")

    def __call__(self, command, timeout):
        try:
            if self.container is None:
                self._start()
            self._sync()
            done = self._cli("exec", self.container, "sh", "-c", command_script(self.workdir, command, timeout),
                             timeout=timeout + 30)
        except subprocess.TimeoutExpired:
            return {"exit_code": 124, "output": "", "timed_out": True}
        except Exception as error:
            return {"error": f"{type(error).__name__}: {error}"[:2000]}
        output = truncate((_text(done.stdout) + _text(done.stderr)).strip())
        return {"exit_code": done.returncode, "output": output, "timed_out": done.returncode == 124}

    def close(self):
        if self.container is not None:
            try:
                self._cli("rm", "-f", self.container, timeout=60)
            except Exception:
                pass
            self.container = None


class HostExecutor:
    """run_command on the user's machine, in the workspace, after ``approve(command)`` returns true."""

    guidance = HOST_GUIDANCE

    def __init__(self, root, approve, shell=None, popen=subprocess.Popen):
        self.root = Path(root).resolve()
        self.approve = approve
        self.shell = shell or _default_shell()
        self.popen = popen

    def __call__(self, command, timeout):
        if not self.approve(command):
            return {"rejected": True}
        flag = "-Command" if Path(self.shell).stem.lower() in {"powershell", "pwsh"} else "-c"
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        try:
            process = self.popen([self.shell, flag, command], cwd=self.root, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, creationflags=new_group, start_new_session=os.name != "nt")
        except OSError as error:
            return {"error": f"could not start {self.shell}: {error}"}
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            output, _ = process.communicate()
            return {"exit_code": 124, "output": truncate(_text(output).strip()), "timed_out": True}
        return {"exit_code": process.returncode, "output": truncate(_text(output).strip())}


def executor_from_env(root, environ=None):
    """A ContainerExecutor when ``KIDO_SANDBOX_IMAGE`` is set, else None (no run_command).

    ``KIDO_SANDBOX_IMAGE`` is an image, or ``devcontainer`` to use the workspace's devcontainer image.
    ``KIDO_SANDBOX_ENGINE`` (docker or podman), ``KIDO_SANDBOX_NETWORK=1``, ``KIDO_SANDBOX_CPUS`` and
    ``KIDO_SANDBOX_MEMORY`` are optional."""
    environ = os.environ if environ is None else environ
    image = environ.get("KIDO_SANDBOX_IMAGE", "").strip()
    if not image:
        return None
    if image == "devcontainer":
        image = devcontainer_image(root)
        if not image:
            return None
    return ContainerExecutor(image, engine=environ.get("KIDO_SANDBOX_ENGINE") or None,
                             network=environ.get("KIDO_SANDBOX_NETWORK") == "1",
                             cpus=environ.get("KIDO_SANDBOX_CPUS") or None,
                             memory=environ.get("KIDO_SANDBOX_MEMORY") or None)


def sandbox_status(environ=None, runner=subprocess.run):
    """Whether this service can run commands: ``{"ready": bool, "reason": why not, or None}``.

    Ready means an image is configured and its engine answers. The image itself is pulled by the first command,
    and with ``devcontainer`` a repository that names no image still gets no commands."""
    environ = os.environ if environ is None else environ
    if not environ.get("KIDO_SANDBOX_IMAGE", "").strip():
        return {"ready": False, "reason": "KIDO_SANDBOX_IMAGE is not set"}
    engine = environ.get("KIDO_SANDBOX_ENGINE") or detect_engine()
    if not engine:
        return {"ready": False, "reason": "docker or podman is not on PATH"}
    try:
        # `info` needs the daemon, not only the command-line client.
        answered = runner([engine, "info"], capture_output=True, timeout=ENGINE_CHECK_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        answered = False
    return {"ready": answered, "reason": None if answered else "the container engine does not answer"}


def _default_shell():
    if os.name == "nt":
        # Git Bash, not System32's bash.exe, which runs in WSL with a different filesystem view.
        git = shutil.which("git")
        if git:
            bash = Path(git).resolve().parents[1] / "bin" / "bash.exe"
            if bash.is_file():
                return str(bash)
        return shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    return shutil.which("bash") or "/bin/sh"


def _kill_tree(process):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=10)
    else:
        import signal
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass


def _text(data):
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")
