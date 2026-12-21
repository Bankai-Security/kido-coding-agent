"""run_command for the security benchmarks: the Kido tool, the worker's file sync and the task container.

Offline: no Modal, no model, no network. The container is a fake that records what the host asks it to run.
"""

import base64
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

from kido.api import run_task
from kido.bench.security import common, patcheval, vul4j
from kido.bench.security.__main__ import main as cli, effective_budget, settings_from, build_parser
from kido.bench.security.runner import check_resume_settings
from kido.bench.security.environment import RESTART_NOTE, TaskEnvironment, command_script, sync_archive, truncate
from kido.tools.commands import GUIDANCE, MAX_TIMEOUT, RunCommandTool


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        return next(self.responses)


def bash_path():
    bash = shutil.which("bash")
    if os.name == "nt" and shutil.which("git"):
        git_bash = Path(shutil.which("git")).resolve().parents[1] / "bin/bash.exe"
        if git_bash.exists():
            bash = str(git_bash)
    return bash


class RunCommandToolTests(unittest.TestCase):
    def test_statuses_timeout_bounds_and_errors(self):
        calls = []

        def executor(command, timeout):
            calls.append((command, timeout))
            return {"exit_code": 1 if "fail" in command else 0, "output": "out"}

        tool_ = RunCommandTool(executor)
        self.assertEqual(tool_.execute(command="true")["status"], "ok")
        self.assertEqual(tool_.execute(command="fail", timeout=99999)["status"], "nonzero_exit")
        self.assertEqual(calls, [("true", 120), ("fail", MAX_TIMEOUT)])
        with self.assertRaises(ValueError):
            tool_.execute(command="  ")
        self.assertEqual(RunCommandTool(lambda c, t: {"error": "down"}).execute(command="ls"),
                         {"status": "failed", "command": "ls", "error": "down"})
        timed_out = RunCommandTool(lambda c, t: {"exit_code": 124, "output": "", "timed_out": True,
                                                 "note": RESTART_NOTE}).execute(command="sleep 9", timeout=5)
        self.assertEqual(timed_out["status"], "timed_out")
        self.assertIn("after 5 s", timed_out["note"])
        self.assertIn("restarted", timed_out["note"])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_commands_run_only_with_an_executor_and_may_repeat_after_another_command(self):
        calls = []
        provider = ScriptedProvider([tool("run_command", command="python /tmp/r.py"),
                                     tool("run_command", command="ls"),
                                     tool("run_command", command="python /tmp/r.py"),
                                     tool("run_command", command="python /tmp/r.py"),
                                     final("NO_CHANGE: nothing to fix")])
        result = run_task(self.root, "Check it", provider=provider, lookup_client=False, self_review=False,
                          command_executor=lambda c, t: calls.append(c) or {"exit_code": 0, "output": "ran " + c})
        self.assertEqual(result.status, "no_change")
        # The third call follows another command, so it runs; the fourth repeats it with nothing between.
        self.assertEqual(calls, ["python /tmp/r.py", "ls", "python /tmp/r.py"])
        system = provider.requests[0][0]["content"]
        self.assertIn(GUIDANCE.splitlines()[0], system)
        self.assertIn("run_command", system)
        self.assertTrue(any("ran ls" in (m.get("content") or "") for m in provider.requests[2]))

    def test_no_executor_means_no_tool(self):
        provider = ScriptedProvider([tool("run_command", command="ls"), final("NO_CHANGE: nothing to fix")])
        run_task(self.root, "Check it", provider=provider, lookup_client=False, self_review=False)
        self.assertNotIn("run_command", provider.requests[0][0]["content"])
        self.assertIn("Unknown tool: run_command", provider.requests[1][-1]["content"])


class WorkerSyncTests(unittest.TestCase):
    def test_edited_files_follow_changes_back_and_deletions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.py").write_bytes(b"a = 1\n")
            (root / "b.py").write_bytes(b"b = 1\n")
            common.init_baseline(root)
            touched = set()
            self.assertEqual(common.edited_files(root, touched), {})
            (root / "a.py").write_bytes(b"a = 2\n")
            (root / "new.py").write_bytes(b"n = 1\n")
            (root / "b.py").unlink()
            files = common.edited_files(root, touched)
            self.assertEqual(base64.b64decode(files["a.py"]), b"a = 2\n")
            self.assertEqual(base64.b64decode(files["new.py"]), b"n = 1\n")
            self.assertIsNone(files["b.py"])
            (root / "a.py").write_bytes(b"a = 1\n")  # changed back: still sent, to restore it
            self.assertEqual(base64.b64decode(common.edited_files(root, touched)["a.py"]), b"a = 1\n")

    def test_solve_gives_kido_the_tool_and_the_larger_budget(self):
        requests = []
        edit = tool("edit_file", path="index.js", old_text="exec(", new_text="execFile(")
        script = [edit, edit,  # sent twice: the first edit before any command is refused once (reproduce first)
                  tool("run_command", command="node /tmp/poc.js"), final("Fixed"),
                  # Asked once for a proven regression test; a fix without one is still submitted.
                  final("Fixed; the project has no test harness for this file")]
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "index.js").write_bytes(b"exec(x)\n")
            provider = ScriptedProvider(script)
            record = common.solve({"id": "CVE-1", "goal": patcheval.GOAL, "evidence": "injection"}, temp,
                                  provider=provider, settings={"self_review": False},
                                  command_request=lambda r: requests.append(r) or {"exit_code": 0, "output": "safe"})
        self.assertEqual(record["status"], "completed")
        self.assertEqual(requests[0]["command"], "node /tmp/poc.js")
        self.assertEqual(base64.b64decode(requests[0]["files"]["index.js"]), b"execFile(x)\n")
        self.assertIn("execFile", record["patch"])
        self.assertIn("verify_regression_test", provider.requests[-1][-1]["content"])


def _tarball(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeSandbox:
    def __init__(self):
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False


class FakeBackend:
    def __init__(self):
        self.scripts, self.writes, self.sandboxes = [], [], []

    def image(self, tag):
        return tag

    def _sandbox(self, image, cpu, memory, timeout, network=True, **extra):
        self.sandboxes.append({"image": image, "network": network, **extra})
        sandbox = FakeSandbox()
        self.current = sandbox
        return sandbox

    def _write(self, sandbox, path, content):
        self.writes.append((path, content))

    def _run(self, sandbox, script, binary=False, timeout=None):
        if not sandbox.alive:
            raise RuntimeError("sandbox terminated")
        self.scripts.append(script)
        if "find_workdir" in script:
            return 0, "/workspace/proj\n", ""
        return 0, "hello\n", ""


class TaskEnvironmentTests(unittest.TestCase):
    TASK = {"benchmark": "patcheval", "image": "ghcr.io/x:cve", "repo": "https://github.com/o/proj"}

    def test_container_has_no_network_and_is_cleaned_before_the_first_command(self):
        backend, costs = FakeBackend(), []
        environment = TaskEnvironment(backend, self.TASK, costs)
        result = environment.run({"command": "go test ./...", "timeout": 60,
                                  "files": {"a.go": base64.b64encode(b"package a\n").decode()}})
        self.assertEqual(result, {"exit_code": 0, "output": "hello", "timed_out": False})
        self.assertFalse(backend.sandboxes[0]["network"])
        self.assertIn("rm -rf \"$W/.git\"", backend.scripts[0])
        self.assertIn("fix-run.sh", backend.scripts[0])
        self.assertEqual(backend.writes[0][0], "/tmp/kido-sync.tgz")
        self.assertIn("cd /workspace/proj", backend.scripts[-1])
        self.assertIn("timeout -k 5 60", backend.scripts[-1])
        # Unchanged files are not copied again.
        environment.run({"command": "ls", "files": {"a.go": base64.b64encode(b"package a\n").decode()}})
        self.assertEqual(len(backend.writes), 1)
        environment.close()
        self.assertEqual(len(costs), 1)

    def test_a_stopped_container_is_replaced_and_kido_is_told(self):
        backend, costs = FakeBackend(), []
        environment = TaskEnvironment(backend, self.TASK, costs)
        files = {"a.go": base64.b64encode(b"x").decode()}
        environment.run({"command": "ls", "files": files})
        backend.current.alive = False  # idle timeout
        result = environment.run({"command": "ls", "files": files})
        self.assertEqual(result["note"], RESTART_NOTE)
        self.assertEqual(len(backend.sandboxes), 2)
        self.assertEqual(len(backend.writes), 2)  # edits copied into the new container
        self.assertEqual(environment.restarts, 1)
        environment.close()
        self.assertEqual(len(costs), 2)

    def test_each_attempt_gets_its_own_container(self):
        from kido.bench.security.environment import EnvironmentPool
        backend, costs = FakeBackend(), []
        pool = EnvironmentPool(backend, self.TASK, costs)
        pool.run({"command": "ls", "files": {}})
        pool.run({"command": "ls", "files": {}, "env": 2})
        pool.run({"command": "ls", "files": {}, "env": 2})
        self.assertEqual(len(backend.sandboxes), 2)
        self.assertEqual(pool.commands, 3)
        self.assertIn("error", pool.run({"command": "ls", "env": "x"}))
        pool.close()
        self.assertEqual(len(costs), 2)

    def test_commands_that_never_run_are_counted_with_their_errors(self):
        # A container that cannot start fails every command; the record must say so and why, not just show
        # zero commands run.
        from kido.bench.security.environment import EnvironmentPool
        backend, costs = FakeBackend(), []

        def dead(image, cpu, memory, timeout, network=True, **extra):
            sandbox = FakeSandbox()
            sandbox.alive = False
            return sandbox

        backend._sandbox = dead
        pool = EnvironmentPool(backend, self.TASK, costs)
        for _ in range(3):
            self.assertIn("error", pool.run({"command": "ls", "files": {}}))
        self.assertEqual(pool.commands, 0)
        self.assertEqual(pool.failures, 3)
        self.assertEqual(len(pool.errors), 1)  # the same error once
        self.assertIn("sandbox terminated", pool.errors[0])
        pool.close()

    def test_a_failed_dependency_download_is_recorded_once_and_commands_still_run(self):
        from kido.bench.security.environment import EnvironmentPool
        source = _tarball({"./pom.xml": "<project/>", "./src/main/java/A.java": "class A {}"})
        backend = FakeBackend()

        def gone(image, script, **options):
            raise RuntimeError("Modal Sandbox has already shut down")

        backend.execute = gone
        pool = EnvironmentPool(backend, {"benchmark": "vul4j", "id": "VUL4J-1"}, [], source=source)
        # The container still starts, without the cache, and the download is not retried for every command.
        self.assertEqual(pool.run({"command": "ls", "files": {}})["exit_code"], 0)
        self.assertEqual(pool.run({"command": "mvn -o test", "files": {}})["exit_code"], 0)
        self.assertEqual(pool.failures, 0)
        self.assertEqual(len(pool.errors), 1)
        self.assertIn("dependency download failed", pool.errors[0])
        self.assertIn("already shut down", pool.errors[0])
        pool.close()

    def test_vul4j_needs_the_project(self):
        with self.assertRaises(ValueError):
            TaskEnvironment(FakeBackend(), {"benchmark": "vul4j"}, [])

    def test_vul4j_resolves_dependencies_once_then_runs_offline(self):
        source = _tarball({"./pom.xml": "<project><properties><maven.compiler.source>11</maven.compiler.source>"
                                        "</properties></project>", "./src/main/java/A.java": "class A {}"})
        backend, costs = FakeBackend(), []
        executed = []
        backend.execute = lambda image, script, **options: executed.append((image, script, options)) or {
            "code": 0, "stdout": b"CACHE", "stderr": "", "seconds": 60}
        environment = TaskEnvironment(backend, {"benchmark": "vul4j", "id": "VUL4J-1"}, costs, source=source)
        environment.run({"command": "mvn -o test", "files": {}})
        image, script, options = executed[0]
        self.assertEqual(image, "maven:3.9-eclipse-temurin-11")
        self.assertIn("dependency:go-offline", script)
        self.assertEqual(options["domains"], vul4j.REPOSITORY_DOMAINS)
        self.assertEqual(backend.sandboxes[0], {"image": "maven:3.9-eclipse-temurin-11", "network": False,
                                                "idle_timeout": 900})
        self.assertEqual([path for path, _ in backend.writes], ["/tmp/project.tgz", "/tmp/dependencies.tgz"])
        self.assertIn("<offline>true</offline>", backend.scripts[0])
        backend.current.alive = False  # a restart reuses the cache
        environment.run({"command": "ls", "files": {}})
        self.assertEqual(len(executed), 1)
        environment.close()
        self.assertEqual(len(costs), 3)  # the dependency build and two command containers

    def test_sync_archive_and_output(self):
        archive, deleted = sync_archive({"src/a.py": base64.b64encode(b"x").decode(), "gone.py": None})
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            self.assertEqual(tar.getnames(), ["src/a.py"])
        self.assertEqual(deleted, ["gone.py"])
        for unsafe in ("../x", "/etc/passwd", "a\\..\\..\\x"):
            with self.assertRaises(ValueError):
                sync_archive({unsafe: None})
        text = "a" * 20000
        self.assertIn("characters omitted", truncate(text))
        self.assertLess(len(truncate(text)), 13000)
        self.assertIn("'cd /tmp/w && echo '\"'\"'hi'\"'\"''", command_script("/tmp/w", "echo 'hi'", 5))

    def test_environment_script_removes_graders_and_history(self):
        bash = bash_path()
        if not bash:
            self.skipTest("needs Bash")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # The project deeper than /workspace: everything else in /workspace goes, as in the official runner.
            (root / "workspace/proj/.git").mkdir(parents=True)
            (root / "workspace/proj/main.go").write_text("package main\n")
            (root / "workspace/fix-run.sh").write_text("go test -run TestPoC\n")
            (root / "workspace/poc").mkdir()
            script = patcheval.environment_script({"repo": "https://github.com/o/proj"}).replace("/workspace", "./workspace")
            result = subprocess.run([bash, "-c", script], cwd=root, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), "./workspace/proj")
            self.assertEqual(sorted(p.name for p in (root / "workspace").iterdir()), ["proj"])
            self.assertEqual(sorted(p.name for p in (root / "workspace/proj").iterdir()), ["main.go"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # The project is /workspace itself: the grading script and patch slot go, the project stays.
            (root / "workspace/.git").mkdir(parents=True)
            for name in ("fix-run.sh", "fix.patch", "app.js"):
                (root / "workspace" / name).write_text("x")
            script = patcheval.environment_script({}).replace("/workspace", "./workspace")
            subprocess.run([bash, "-c", script], cwd=root, capture_output=True, check=True)
            self.assertEqual(sorted(p.name for p in (root / "workspace").iterdir()), ["app.js"])

    def test_agent_copy_leaves_out_the_grading_script(self):
        bash = bash_path()
        if not bash:
            self.skipTest("needs Bash")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "workspace/.git").mkdir(parents=True)
            for name in ("fix-run.sh", "app.js"):
                (root / "workspace" / name).write_text("x")
            script = patcheval.prepare_script({}).replace("/workspace", "./workspace")
            result = subprocess.run([bash, "-c", script], cwd=root, capture_output=True, check=True)
            with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
                self.assertEqual(sorted(archive.getnames()), [".", "./app.js"])


class CliTests(unittest.TestCase):
    def test_commands_flag_and_budget(self):
        args = build_parser().parse_args(["patcheval", "--dataset", "d.json", "--out", "o", "--commands"])
        settings = settings_from(args)
        self.assertTrue(settings["commands"])
        self.assertEqual(settings["budget"], {})  # solve picks COMMAND_BUDGET
        args = build_parser().parse_args(["patcheval", "--dataset", "d.json", "--out", "o", "--max-steps", "7"])
        self.assertEqual(settings_from(args)["budget"], {"max_steps": 7})

    def test_commands_are_on_by_default_where_the_benchmark_supports_them(self):
        parse = build_parser().parse_args
        self.assertTrue(settings_from(parse(["patcheval", "--dataset", "d.json", "--out", "o"]))["commands"])
        self.assertTrue(settings_from(parse(["swebench", "--out", "o"]))["commands"])
        self.assertTrue(settings_from(parse(["vul4j", "--out", "o"]))["commands"])
        self.assertFalse(settings_from(parse(["vul4j", "--out", "o", "--no-commands"]))["commands"])
        blind = parse(["patcheval", "--dataset", "d.json", "--out", "o", "--no-commands"])
        self.assertFalse(settings_from(blind)["commands"])
        self.assertEqual(effective_budget(blind), common.DEFAULT_BUDGET)

    def test_resuming_refuses_a_directory_run_the_other_way(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            (out / "settings.json").write_text(json.dumps({"commands": False, "control": None}), encoding="utf-8")
            (out / "results.jsonl").write_text(json.dumps({"id": "CVE-1", "status": "completed"}) + "\n",
                                               encoding="utf-8")
            with self.assertRaises(SystemExit) as stopped:
                check_resume_settings(out, {"commands": True}, None)
            self.assertIn("--no-commands", str(stopped.exception))
            check_resume_settings(out, {"commands": False}, None)  # the same setup resumes
            check_resume_settings(out, {"commands": True}, "gold")  # grader checks run no agent

    def test_dry_run_reports_the_command_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            dataset = Path(temp) / "d.json"
            dataset.write_text(json.dumps([{"cve_id": "CVE-1", "programming_language": "Go", "image_url": "img",
                                            "cve_description": "x"}]), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                cli(["patcheval", "--dataset", str(dataset), "--out", str(Path(temp) / "o"), "--commands", "--dry-run"])
        self.assertIn("1200000 tokens and 100 steps", out.getvalue())
        self.assertIn("network-less", out.getvalue())


if __name__ == "__main__":
    unittest.main()
