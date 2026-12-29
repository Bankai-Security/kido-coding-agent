"""run_command beyond the benchmarks: container and host executors, and verify_regression_test.

Offline: the container engine is a fake that records its command lines; the host executor runs Python.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kido.agent.engine import KidoAgent
from kido.api import REGRESSION_TEST_REQUEST, add_regression_test, run_task
from kido.tools.commands import GUIDANCE, HOST_GUIDANCE
from kido.tools.executors import ContainerExecutor, HostExecutor, devcontainer_image, executor_from_env


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        return next(self.responses)


class FakeEngine:
    def __init__(self, fail_start=False, timeout=False):
        self.calls, self.fail_start, self.timeout = [], fail_start, timeout

    def __call__(self, argv, capture_output=True, timeout=None):
        self.calls.append(argv)
        if argv[1] == "run":
            return subprocess.CompletedProcess(argv, 1 if self.fail_start else 0, b"abc123\n", b"no such image")
        if self.timeout and "timeout -k" in argv[-1]:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, b"ok\n", b"")


class ContainerExecutorTests(unittest.TestCase):
    def test_lifecycle_isolation_and_sync(self):
        engine = FakeEngine()
        executor = ContainerExecutor("python:3.12", engine="docker", runner=engine)
        changed = ["src/app.py", "old.py"]
        with tempfile.TemporaryDirectory() as root:
            executor.attach(root, lambda: changed)
            result = executor("pytest -q tests/test_app.py", 60)
            self.assertEqual(result, {"exit_code": 0, "output": "ok", "timed_out": False})
            start = engine.calls[0]
            self.assertEqual(start[:2], ["docker", "run"])
            self.assertIn("--network", start)
            self.assertEqual(start[start.index("--network") + 1], "none")
            self.assertTrue(any(a.endswith(",target=/kido-src,readonly") for a in start))
            self.assertEqual(start[-2:], ["python:3.12", "infinity"])
            self.assertIn("cp -a /kido-src/. /work/", engine.calls[1][-1])
            sync = engine.calls[2][-1]
            self.assertIn("cp -a /kido-src/src/app.py /work/src/app.py", sync)
            self.assertIn("rm -f /work/old.py", sync)
            self.assertIn("timeout -k 5 60", engine.calls[3][-1])
            # A file changed back drops out of the change list but is still copied, to restore it.
            changed[:] = []
            executor("ls", 10)
            self.assertIn("/work/src/app.py", engine.calls[4][-1])
            self.assertEqual(sum(call[1] == "run" for call in engine.calls), 1)  # one container per run
            executor.close()
            self.assertEqual(engine.calls[-1], ["docker", "rm", "-f", "abc123"])

    def test_network_opt_in_start_failure_and_timeout(self):
        engine = FakeEngine()
        executor = ContainerExecutor("node:22", engine="podman", network=True, runner=engine)
        executor.attach(".", lambda: [])
        executor("true", 5)
        self.assertNotIn("--network", engine.calls[0])
        self.assertIn("network access", executor.guidance)
        failing = ContainerExecutor("missing:1", engine="docker", runner=FakeEngine(fail_start=True))
        failing.attach(".", lambda: [])
        self.assertIn("could not start missing:1", failing("true", 5)["error"])
        slow = ContainerExecutor("x", engine="docker", runner=FakeEngine(timeout=True))
        slow.attach(".", lambda: [])
        self.assertTrue(slow("sleep 99", 1)["timed_out"])

    def test_unsafe_paths_are_refused(self):
        executor = ContainerExecutor("x", engine="docker", runner=FakeEngine())
        executor.attach(".", lambda: ["../escape"])
        self.assertIn("unsafe path", executor("true", 5)["error"])

    def test_devcontainer_image_and_environment_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertIsNone(executor_from_env(root, {}))
            self.assertIsNone(executor_from_env(root, {"KIDO_SANDBOX_IMAGE": "devcontainer"}))
            (root / ".devcontainer").mkdir()
            (root / ".devcontainer/devcontainer.json").write_text(
                '{\n  // the toolchain\n  "name": "x", /* note */ "image": "mcr.microsoft.com/devcontainers/go:1.22",\n}\n')
            self.assertEqual(devcontainer_image(root), "mcr.microsoft.com/devcontainers/go:1.22")
            executor = executor_from_env(root, {"KIDO_SANDBOX_IMAGE": "devcontainer", "KIDO_SANDBOX_ENGINE": "docker",
                                                "KIDO_SANDBOX_MEMORY": "4g"})
            self.assertEqual((executor.image, executor.network, executor.memory),
                             ("mcr.microsoft.com/devcontainers/go:1.22", False, "4g"))
            (root / ".devcontainer/devcontainer.json").write_text('{"build": {"dockerfile": "Dockerfile"}}')
            self.assertIsNone(devcontainer_image(root))


class HostExecutorTests(unittest.TestCase):
    def test_runs_after_approval_and_times_out(self):
        with tempfile.TemporaryDirectory() as root:
            asked = []
            executor = HostExecutor(root, lambda c: asked.append(c) or "deny" not in c, shell=sys.executable)
            self.assertEqual(executor("print('hi')", 30), {"exit_code": 0, "output": "hi"})
            self.assertEqual(executor("# deny", 30), {"rejected": True})
            self.assertEqual(executor("import sys; sys.exit(3)", 30)["exit_code"], 3)
            self.assertTrue(executor("import time; time.sleep(30)", 1)["timed_out"])
            self.assertEqual(asked[0], "print('hi')")

    def test_interactive_prompt_says_commands_run_on_the_users_machine(self):
        with tempfile.TemporaryDirectory() as root:
            agent = KidoAgent(root=root, provider=ScriptedProvider([]),
                              command_executor=HostExecutor(root, lambda c: False, shell=sys.executable))
            try:
                prompt = agent.build_system_prompt()
                self.assertIn(HOST_GUIDANCE.splitlines()[0], prompt)
                self.assertNotIn(GUIDANCE.splitlines()[0], prompt)
                self.assertIn("verify_regression_test", prompt)
            finally:
                agent.close()


SOURCE = "def parse(value):\n    return value.strip()\n"
FIXED = "def parse(value):\n    return (value or '').strip()\n"
TEST = "from app import parse\n\ndef test_none():\n    assert parse(None) == ''\n"


def fake_pytest(root):
    """Passes when app.py holds the fix; reads the workspace, as a container sync or the host would."""
    def run(command, timeout):
        fixed = "(value or '')" in (Path(root) / "app.py").read_text(encoding="utf-8")
        return {"exit_code": 0 if fixed else 1, "output": "1 passed" if fixed else "1 failed"}
    return run


class RegressionTestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_bytes(SOURCE.encode())
        (self.root / "tests").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def run_with(self, script, executor):
        provider = ScriptedProvider(script)
        result = run_task(self.root, "Fix parse(None)", provider=provider, lookup_client=False, self_review=False,
                          command_executor=executor)
        return result, provider

    def test_a_test_that_fails_without_the_fix_is_verified(self):
        result, provider = self.run_with([
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),  # sent twice: the first edit before any command is refused once (reproduce first)
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),
            tool("create_file", path="tests/test_app.py", content=TEST),
            tool("verify_regression_test", command="pytest tests/test_app.py"),
            final("Fixed parse and added a regression test"),
            # Asked once to compare the existing tests too.
            final("Fixed parse; the project has no other tests for app.py")], fake_pytest(self.root))
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.regression_test["verified"], True)
        self.assertEqual((result.regression_test["exit_without_fix"], result.regression_test["exit_with_fix"]), (1, 0))
        self.assertEqual(result.regression_test["tests"], ["tests/test_app.py"])
        self.assertEqual((self.root / "app.py").read_bytes(), FIXED.encode())  # the fix is back on disk
        observation = provider.requests[4][-1]["content"]
        self.assertIn('"status":"verified"', observation)

    def test_a_test_that_passes_either_way_is_not_verified(self):
        result, provider = self.run_with([
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),  # sent twice: the first edit before any command is refused once (reproduce first)
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),
            tool("create_file", path="tests/test_app.py", content=TEST),
            tool("verify_regression_test", command="pytest"),
            final("Done"), final("Done; see above")],
            lambda c, t: {"exit_code": 0, "output": "passed"})
        self.assertFalse(result.regression_test["verified"])
        self.assertIn("does not exercise the problem", provider.requests[4][-1]["content"])
        self.assertIn(REGRESSION_TEST_REQUEST, provider.requests[5][-1]["content"])

    def test_needs_a_test_file_and_restores_even_when_a_run_fails(self):
        def explode(command, timeout):
            if "(value or '')" not in (self.root / "app.py").read_text(encoding="utf-8"):
                raise RuntimeError("engine crashed")
            return {"exit_code": 0, "output": ""}

        result, provider = self.run_with([
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),  # sent twice: the first edit before any command is refused once (reproduce first)
            tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()"),
            tool("verify_regression_test", command="pytest"),
            tool("create_file", path="tests/test_app.py", content=TEST),
            tool("verify_regression_test", command="pytest"),
            final("Done"), final("Done; no test possible")], explode)
        self.assertIn("No test file is changed", provider.requests[3][-1]["content"])
        self.assertIn("engine crashed", provider.requests[5][-1]["content"])
        self.assertEqual((self.root / "app.py").read_bytes(), FIXED.encode())
        self.assertEqual(result.status, "completed")

    def test_the_request_comes_once_and_never_without_an_executor(self):
        edit = tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()")
        result, provider = self.run_with([edit, edit, final("Fixed"), final("Fixed; no harness")],
                                         lambda c, t: {"exit_code": 0, "output": ""})
        self.assertEqual(result.status, "completed")
        self.assertEqual(sum(REGRESSION_TEST_REQUEST in (m.get("content") or "") for m in provider.requests[-1]), 1)
        (self.root / "app.py").write_bytes(SOURCE.encode())
        plain = ScriptedProvider([edit, final("Fixed")])
        self.assertEqual(run_task(self.root, "Fix", provider=plain, lookup_client=False, self_review=False).status,
                         "completed")

    def test_pull_request_text(self):
        text = add_regression_test("## Fix\\n\\n_Generated by Kido._", {
            "verified": True, "command": "pytest tests/test_app.py", "exit_without_fix": 1, "exit_with_fix": 0})
        self.assertIn("**Regression test**", text)
        self.assertIn("`pytest tests/test_app.py` fails without the fix (exit 1) and passes with it.", text)
        self.assertTrue(text.endswith("_Generated by Kido._"))


if __name__ == "__main__":
    unittest.main()
