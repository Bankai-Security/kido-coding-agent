"""Offline tests for the PatchEval and Vul4J adapters: no Modal, no model, no network."""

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

from kido.bench.security import common, patcheval, vul4j
from kido.bench.security.__main__ import main as cli
from kido.bench.security.modal_backend import ModalBackend, extract
from kido.bench.security.runner import PatchEvalBench, Vul4JBench, format_summary, load_records, run


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)

    def chat(self, messages, structured=False):
        return next(self.responses)


class UploadTests(unittest.TestCase):
    def test_upload_respects_modal_buffer_and_flushes_eof(self):
        for content in (bytes(range(256)) * 17001, "héllo", b""):
            with self.subTest(length=len(content)):
                pending = bytearray()
                received = bytearray()
                sandbox = Mock()
                process = sandbox.exec.return_value
                writer = process.stdin

                def write(chunk):
                    self.assertFalse(writer.write_eof.called)
                    pending.extend(chunk)
                    self.assertLessEqual(len(pending), 2 * 1024 * 1024)

                def drain():
                    received.extend(pending)
                    pending.clear()

                writer.write.side_effect = write
                writer.drain.side_effect = drain
                process.wait.return_value = 0
                ModalBackend.__new__(ModalBackend)._write(sandbox, "/work/input", content)
                writer.write_eof.assert_called_once_with()
                self.assertEqual(writer.method_calls[-2:], [unittest.mock.call.write_eof(), unittest.mock.call.drain()])
                self.assertEqual(received, content.encode() if isinstance(content, str) else content)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def tarball(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


VULNERABLE = "const { exec } = require('child_process');\nfunction trim(input) { exec('ffmpeg -i ' + input); }\n"
FIXED = "const { execFile } = require('child_process');\nfunction trim(input) { execFile('ffmpeg', ['-i', input]); }\n"


class SandboxTests(unittest.TestCase):
    def test_containers_wait_for_commands_instead_of_running_the_image_default(self):
        # Modal starts a sandbox with the image's own command when given none. For maven:* that is a bare `mvn`,
        # which exits at once ("No goals have been specified"), so every Vul4J command, dependency download and
        # Java project check found its container already shut down.
        from unittest import mock

        backend = ModalBackend.__new__(ModalBackend)
        backend.modal, backend.app = mock.Mock(), "app"
        backend._sandbox("image", 1, 1024, 600, network=False)
        args, kwargs = backend.modal.Sandbox.create.call_args
        self.assertEqual(args, ("sleep", "infinity"))
        self.assertTrue(kwargs["block_network"])


class WorkspaceTests(unittest.TestCase):
    def test_baseline_hides_history_and_diff_has_every_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "index.js").write_text(VULNERABLE, encoding="utf-8")
            (root / ".gitignore").write_text("build/\n", encoding="utf-8")
            (root / "build").mkdir()
            (root / "build" / "out.txt").write_text("old\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "vulnerable")
            git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "the fix")
            common.init_baseline(root)
            self.assertEqual(git(root, "log", "--all", "--format=%s").split(), ["baseline"])
            self.assertEqual(common.workspace_diff(root), "")
            (root / "index.js").write_text(FIXED, encoding="utf-8")
            (root / "new.js").write_text("module.exports = 1;\n", encoding="utf-8")
            (root / "build" / "out.txt").write_text("new\n", encoding="utf-8")
            diff = common.workspace_diff(root)
        self.assertIn("--- a/index.js\n+++ b/index.js", diff)
        self.assertIn("+const { execFile }", diff)
        self.assertIn("+++ b/new.js", diff)
        self.assertIn("+++ b/build/out.txt", diff)  # ignored by the project, still part of the patch
        self.assertTrue(diff.endswith("\n"))

    def test_diff_keeps_crlf_line_endings_whatever_gitattributes_says(self):
        original = b"class A {\r\n    int x = 1;\r\n    int y = 2;\r\n}\r\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            pristine = Path(temp) / "pristine"
            for folder in (root, pristine):
                folder.mkdir()
                (folder / ".gitattributes").write_bytes(b"* text=auto eol=lf\n*.java ident\n")
                (folder / "A.java").write_bytes(original)
            common.init_baseline(root)
            self.assertEqual(common.workspace_diff(root), "")  # nothing counts as changed after the baseline
            (root / "A.java").write_bytes(original.replace(b"int x = 1;", b"int x = 0;"))
            diff = common.workspace_diff(root)
            self.assertIn("-    int x = 1;\r\n+    int x = 0;\r\n", diff)
            # The patch applies to an untouched copy of the project, as a grader applies it.
            git(pristine, "init", "-q")
            (Path(temp) / "kido.patch").write_bytes(diff.encode("utf-8"))
            done = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(Path(temp) / "kido.patch")],
                                  cwd=pristine, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((pristine / "A.java").read_bytes(), (root / "A.java").read_bytes())

    def test_removing_git_tolerates_its_background_maintenance(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as temp:
            # A lock file removed before the cleanup reaches it is not an error.
            common._force_remove(os.unlink, str(Path(temp) / "maintenance.lock"), None)
            target = Path(temp) / ".git"
            target.mkdir()
            real = shutil.rmtree
            calls = []

            def flaky(path, onerror=None):
                calls.append(path)
                if len(calls) == 1:
                    raise OSError(66, "Directory not empty")  # a file appeared after its directory was emptied
                real(path, onerror=onerror)

            with mock.patch.object(common.shutil, "rmtree", flaky), mock.patch.object(common.time, "sleep"):
                common._remove_tree(target)
            self.assertEqual(len(calls), 2)
            self.assertFalse(target.exists())

    def test_extract_refuses_paths_outside_the_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                extract(tarball({"../escape.txt": "x"}), Path(temp) / "repo")
            target = extract(tarball({"./src/a.py": "x = 1\n"}), Path(temp) / "repo")
            self.assertEqual((target / "src" / "a.py").read_text(encoding="utf-8"), "x = 1\n")

    def test_solve_returns_patch_only_for_completed_runs(self):
        task = {"id": "CVE-1", "goal": patcheval.GOAL, "evidence": "Command injection in trim()"}
        script = [tool("edit_file", path="index.js", old_text=VULNERABLE, new_text=FIXED), final("Used execFile")]
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "index.js").write_text(VULNERABLE, encoding="utf-8")
            record = common.solve(task, temp, provider=ScriptedProvider(script), settings={"self_review": False})
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["changed_paths"], ["index.js"])
        self.assertIn("+const { execFile }", record["patch"])
        self.assertEqual(record["patch"], record["diff"])

    def test_unfinished_run_with_a_checked_change_is_submitted_unless_strict(self):
        task = {"id": "CVE-1", "goal": patcheval.GOAL, "evidence": "Command injection in trim()"}
        for settings, submitted in (({}, True), ({"submit_unfinished": False}, False)):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as temp:
                (Path(temp) / "index.js").write_text(VULNERABLE, encoding="utf-8")
                script = [tool("edit_file", path="index.js", old_text=VULNERABLE, new_text=FIXED)]
                record = common.solve(task, temp, provider=ScriptedProvider(script),
                                      settings={"self_review": False, "budget": {"max_steps": 1}, **settings})
                self.assertEqual(record["status"], "budget_exhausted")
                self.assertTrue(record["diff"])
                self.assertEqual(bool(record["patch"]), submitted)
                self.assertEqual(record["submitted_unfinished"], submitted)

    def test_unfinished_runs_are_counted_apart_in_the_summary(self):
        summary = {"benchmark": "patcheval", "passed": 2, "scored": 3, "pass_rate": 2 / 3, "pass_rate_all": 2 / 3,
                   "tasks": 3, "errors": 0, "by_language": {}, "categories": {}, "kido_status": {},
                   "model_cost_usd": 0, "model_cost_per_task_usd": None, "cost_source": [],
                   "modal_usd_estimate": 0, "median_prompt_tokens": None, "median_completion_tokens": None,
                   "median_cache_read_tokens": None, "median_agent_seconds": None, "median_task_seconds": None,
                   "submitted_unfinished": 2, "passed_unfinished": 1}
        self.assertIn("1 of the passes came from 2 unfinished run(s)", format_summary(summary))


class ProviderTests(unittest.TestCase):
    def test_requests_are_pinned_to_the_chosen_provider(self):
        provider = common.OpenRouterProvider("deepseek/deepseek-v4-flash-0731", "key")
        payload = provider._payload([{"role": "user", "content": "hi"}], stream=True)
        self.assertEqual(payload["provider"], {"order": ["deepinfra"], "allow_fallbacks": False})
        self.assertEqual(payload["model"], "deepseek/deepseek-v4-flash-0731")
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertTrue(provider.native_default)
        self.assertTrue(provider.endpoint.startswith("https://openrouter.ai/api/v1/"))
        unpinned = common.OpenRouterProvider("m", "key", order=())
        self.assertNotIn("provider", unpinned._payload([], stream=False))


SAMPLES = [{"cve_id": f"CVE-2024-{i:04d}", "cve_description": f"Bug {i}", "programming_language": lang,
            "repo": f"https://github.com/acme/Proj{i}", "image_url": f"ghcr.io/x:cve-{i}",
            "cwe_info": {"CWE-78": {}}, "fix_func": [{"snippet": "secret fix"}]}
           for i, lang in enumerate(["Go"] * 6 + ["JavaScript"] * 3 + ["Python"] * 1)]


class PatchEvalTests(unittest.TestCase):
    def test_task_shows_only_the_advisory(self):
        task = patcheval.task(SAMPLES[0])
        self.assertEqual(task["evidence"], "Bug 0")
        agent_view = {key: value for key, value in task.items() if key != "grading"}  # as the backend sends it
        self.assertNotIn("CWE", json.dumps(agent_view))
        self.assertNotIn("secret fix", json.dumps(agent_view))
        self.assertIn("secret fix", json.dumps(task["grading"]))  # kept on the host for --control gold
        self.assertEqual(task["image"], "ghcr.io/x:cve-0")

    def test_stratified_sample_is_proportional_and_reproducible(self):
        chosen = patcheval.select(SAMPLES, sample=5, seed=3)
        languages = [s["programming_language"] for s in chosen]
        self.assertEqual((languages.count("Go"), languages.count("JavaScript"), languages.count("Python")), (3, 2, 0))
        self.assertEqual(chosen, patcheval.select(SAMPLES, sample=5, seed=3))
        with self.assertRaises(ValueError):
            patcheval.select(SAMPLES, ids=["CVE-1999-0001"])

    def test_prepare_script_looks_for_the_repository_like_the_official_runner(self):
        script = patcheval.prepare_script(patcheval.task(SAMPLES[1]))
        self.assertIn("/workspace/Proj1/.git", script)
        self.assertIn("/workspace/proj1/.git", script)
        self.assertIn("tar --exclude=./.git --exclude=node_modules", script)
        self.assertEqual(patcheval.workdir_script({"workdir": "/workspace/Proj1/"}),
                         "test -d /workspace/Proj1/.git && echo /workspace/Proj1")
        self.assertIn("'/workspace/a b'", patcheval.workdir_script({"workdir": "/workspace/a b"}))

    def test_agent_archive_excludes_only_workspace_fix_patch(self):
        bash = shutil.which("bash")
        if os.name == "nt" and shutil.which("git"):
            git_bash = Path(shutil.which("git")).resolve().parents[1] / "bin/bash.exe"
            if git_bash.exists():
                bash = str(git_bash)
        if not bash:
            self.skipTest("archive preparation requires Bash")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for repo in ("workspace", "workspace/project"):
                (root / repo / ".git").mkdir(parents=True)
                (root / repo / "fix.patch").write_text(repo)
            for repo, expected in (("workspace", "./project/fix.patch"), ("workspace/project", "./fix.patch")):
                script = patcheval.prepare_script({"workdir": "/" + repo}).replace("/workspace", "./workspace")
                result = subprocess.run([bash, "-c", script], cwd=root, capture_output=True, check=True)
                with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
                    patches = [name for name in archive.getnames() if name.endswith("/fix.patch")]
                    self.assertEqual(patches, [expected])
            # Removed from the throwaway prepare container only when the project is /workspace itself.
            self.assertFalse((root / "workspace/fix.patch").exists())
            self.assertTrue((root / "workspace/project/fix.patch").is_file())

    def test_grading_matches_the_official_evaluator(self):
        path, content = patcheval.evaluation_input({}, "diff")
        self.assertEqual((path, content), ("/workspace/fix.patch", "diff\n"))
        self.assertEqual(patcheval.evaluate_script({}), "timeout 600 bash -lc 'cd /workspace && bash fix-run.sh'")
        self.assertEqual(patcheval.classify(True, "", "Go"), "Repair Success")
        self.assertEqual(patcheval.classify(False, "error: patch does not apply", "Go"), "apply_fail")
        self.assertEqual(patcheval.classify(False, "main.go:3:1: undefined: x", "Go"), "compilation_fail")
        self.assertEqual(patcheval.classify(False, "main.go:3:1: x\npanic: boom", "Go"), "validation_fail")
        self.assertEqual(patcheval.classify(False, "SyntaxError: bad", "Python"), "compilation_fail")
        self.assertEqual(patcheval.classify(False, "AssertionError", "JavaScript"), "validation_fail")


VUL4J_CSV = (
    "no,vul_id,cve_id,cwe_id,cwe_name,repo_slug,human_patch,failing_tests,warning\n"
    "1,VUL4J-10,CVE-2013-2186,CWE-20,Improper Input Validation,apache/commons-fileupload,https://x/commit/1,"
    "\"a.B#t1,a.B#t2\",\n"
    "80,VUL4J-80-S,CVE-2020-1,CWE-79,XSS,acme/web,https://x/commit/2,,W@a.B#c\n")


class Vul4JTests(unittest.TestCase):
    def test_only_entries_with_pov_tests_are_used(self):
        rows = vul4j.parse_dataset(VUL4J_CSV)
        self.assertEqual([r["vul_id"] for r in vul4j.select(rows)], ["VUL4J-10"])
        with self.assertRaises(ValueError):
            vul4j.select(rows, ids=["VUL4J-80-S"])

    def test_task_states_the_finding_and_failing_tests_but_not_the_fix(self):
        task = vul4j.task(vul4j.parse_dataset(VUL4J_CSV)[0])
        self.assertIn("CVE-2013-2186 (CWE-20: Improper Input Validation)", task["goal"])
        self.assertIn("- a.B#t1\n- a.B#t2", task["evidence"])
        self.assertNotIn("commit", json.dumps(task))
        self.assertIn("--exclude=./VUL4J", vul4j.prepare_script(task))

    def test_reading_vul4j_evaluate_output(self):
        self.assertEqual(vul4j.read_result(json.dumps([{"status": "PASSING", "candidates": []}])), (True, "PASSING"))
        failing = [{"status": "FAILING", "candidates": [{"status": "COMPILATION_ERROR"}]}]
        self.assertEqual(vul4j.read_result(json.dumps(failing)), (False, "COMPILATION_ERROR"))
        path, payload = vul4j.evaluation_input({"id": "VUL4J-10"}, "d\n")
        self.assertTrue(path.endswith("/VUL4J-10/candidates.json"))
        self.assertEqual(json.loads(payload), [{"vul_id": "VUL4J-10", "candidates": [{"name": "kido", "diff": "d\n"}]}])


class CompilerTransportTests(unittest.TestCase):
    def test_expired_worker_budget_prevents_provider_request(self):
        import time
        from unittest.mock import Mock
        from kido.bench.security.common import OpenRouterProvider
        from kido.providers.base import StreamCancelled

        provider = OpenRouterProvider("fixture", "unused", deadline=time.monotonic() - 1)
        request = Mock()
        with self.assertRaises(StreamCancelled):
            provider._replaying(request)
        request.assert_not_called()

    def test_deadline_works_from_an_attempt_thread(self):
        # Parallel attempts call the provider from worker threads, where signal.signal raises ValueError.
        import threading
        import time
        from kido.bench.security.common import OpenRouterProvider

        provider = OpenRouterProvider("fixture", "unused", timeout=300, deadline=time.monotonic() + 30)
        seen = {}

        def request():
            seen["timeout"] = provider.timeout
            return "reply"

        def attempt():
            try:
                seen["result"] = provider._replaying(request)
            except Exception as error:  # noqa: BLE001 - the test reports whatever the thread raised
                seen["error"] = error

        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(10)
        self.assertNotIn("error", seen)
        self.assertEqual(seen["result"], "reply")
        # A silent connection still ends by the deadline, not after the provider's 300s. Windows' coarse
        # clock can put the time left a hair over 30s, so the bound has room.
        self.assertLess(seen["timeout"], 31)
        self.assertEqual(provider.timeout, 300)    # and the provider's own timeout is restored

    def test_worker_returns_record_after_validation_channel_deadline(self):
        import contextlib
        import io
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from kido.bench.security import worker

        def solve(task, workspace, **kwargs):
            check = kwargs["validate"](workspace)
            self.assertEqual(check["status"], "unavailable")
            self.assertTrue(kwargs["deadline_event"].is_set())
            return {"status": "budget_exhausted"}

        with tempfile.TemporaryDirectory() as tmp:
            payload = Path(tmp) / "task.json"
            payload.write_text('{"task": {}, "validate": true}')
            output = io.StringIO()
            import os
            read_end, write_end = os.pipe()  # open and silent: the host never answers
            silent = os.fdopen(read_end, "r")
            try:
                with patch.object(worker, "solve", solve), patch.object(worker, "workspace_diff", return_value="diff"), \
                        patch.object(worker.sys, "stdin", silent), contextlib.redirect_stdout(output):
                    self.assertEqual(worker.main([str(payload), tmp, "1"]), 0)
            finally:
                os.close(write_end)
            self.assertIn(worker.RESULT_MARKER, output.getvalue())

    def test_worker_frames_split_across_reads(self):
        import io
        from unittest.mock import Mock
        from kido.bench.security.modal_backend import ModalBackend

        backend = object.__new__(ModalBackend)
        backend.agent_timeout = 600
        sandbox = Mock()
        process = sandbox.exec.return_value
        process.stdout = ['KIDO_VAL', 'IDATE {"id": 7, "patch": "first\\nsecond"}\nKIDO_SECURITY_', 'RESULT {}\n']
        process.stderr = io.StringIO("progress")
        process.wait.return_value = 0
        validate = Mock(return_value={"status": "passed"})
        code, result, errors = backend._worker_with_validation(sandbox, validate)
        validate.assert_called_once_with("first\nsecond")
        process.stdin.write.assert_called_once_with(b'{"id": 7, "reply": {"status": "passed"}}\n')
        self.assertEqual((code, result, errors), (0, "KIDO_SECURITY_RESULT {}", "progress"))


class FakeBackend:
    """Prepare hands out a small project; grading passes when the patch uses execFile."""

    def __init__(self, scripts, broken=()):
        self.scripts = scripts
        self.broken = set(broken)
        self.graded = {}

    def execute(self, image, script, files=None, binary=False, **resources):
        task_id = image.split(":")[-1]
        if binary:
            if task_id in self.broken:
                return {"code": 1, "stdout": b"", "stderr": "image pull failed", "seconds": 1.0}
            return {"code": 0, "stdout": tarball({"index.js": VULNERABLE}), "stderr": "", "seconds": 2.0}
        patch = next(iter((files or {}).values()), "")
        self.graded[task_id] = patch
        passed = "execFile" in patch
        return {"code": 0 if passed else 1, "stdout": "" if passed else "PoC still exploitable", "stderr": "",
                "seconds": 3.0}

    def run_agent(self, task, data, settings):
        with tempfile.TemporaryDirectory() as temp:
            workspace = extract(data, Path(temp) / "repo")
            record = common.solve(task, workspace, provider=ScriptedProvider(self.scripts[task["id"]]),
                                  settings=settings)
        record["usage"]["cost_usd"] = 0.01
        record["sandbox_usd"] = getattr(self, "sandbox_usd", 0.001)
        return record


def pe_task(task_id, language="JavaScript"):
    return {"benchmark": "patcheval", "id": task_id, "goal": patcheval.GOAL, "evidence": "injection",
            "language": language, "image": f"ghcr.io/x:{task_id}", "repo": "https://github.com/a/b"}


class RunnerTests(unittest.TestCase):
    def scripts(self):
        return {"CVE-A": [tool("edit_file", path="index.js", old_text=VULNERABLE, new_text=FIXED), final()],
                "CVE-B": [final("NO_CHANGE: nothing to do")]}

    def test_run_scores_resumes_and_writes_the_official_submission(self):
        tasks = [pe_task("CVE-A"), pe_task("CVE-B"), pe_task("CVE-C")]
        backend = FakeBackend(self.scripts(), broken={"CVE-C"})
        with tempfile.TemporaryDirectory() as out:
            summary = run(PatchEvalBench(), tasks, backend, out, settings={"self_review": False}, concurrency=2,
                          log=lambda *_: None)
            self.assertEqual((summary["scored"], summary["passed"], summary["errors"]), (2, 1, 1))
            self.assertEqual(summary["pass_rate"], 0.5)
            self.assertEqual(summary["pass_rate_all"], round(1 / 3, 4))
            self.assertEqual(summary["categories"], {"Repair Success": 1, "no_patch": 1})
            self.assertEqual(summary["error_phases"], {"prepare": 1})
            self.assertAlmostEqual(summary["model_cost_usd"], 0.02)
            self.assertNotIn("CVE-B", backend.graded)  # no patch: nothing to grade
            rows = [json.loads(l) for l in (Path(out) / "patcheval_patches.jsonl").read_text().splitlines()]
            self.assertEqual([r["cve"] for r in rows], ["CVE-A", "CVE-B"])
            self.assertIn("execFile", rows[0]["fix_patch"])
            self.assertEqual(rows[1]["fix_patch"], "")
            # A second run does only what errored, and only when asked.
            backend.broken.clear()
            run(PatchEvalBench(), tasks, backend, out, settings={"self_review": False}, log=lambda *_: None)
            self.assertEqual(len(load_records(out)), 3)
            self.assertEqual({r["id"]: r.get("status") for r in load_records(out)}["CVE-C"], "error")
            backend.scripts["CVE-C"] = self.scripts()["CVE-A"]
            summary = run(PatchEvalBench(), tasks, backend, out, settings={"self_review": False}, retry_errors=True,
                          log=lambda *_: None)
            self.assertEqual((summary["scored"], summary["passed"]), (3, 2))

    def test_spend_cap_stops_new_tasks(self):
        tasks = [pe_task("CVE-A"), pe_task("CVE-B")]
        with tempfile.TemporaryDirectory() as out:
            summary = run(PatchEvalBench(), tasks, FakeBackend(self.scripts()), out, settings={"self_review": False},
                          concurrency=1, max_cost=0.005, log=lambda *_: None)
        self.assertEqual(summary["finished"], 1)
        self.assertEqual(summary["tasks"], 2)

    def test_modal_cap_holds_back_a_reserve_for_running_tasks(self):
        from unittest import mock
        from kido.bench.security import runner
        tasks = [pe_task("CVE-A"), pe_task("CVE-B"), pe_task("CVE-A2")]
        scripts = {**self.scripts(), "CVE-A2": self.scripts()["CVE-A"]}
        with tempfile.TemporaryDirectory() as out:
            # The default reserve alone is over a tiny cap: nothing starts.
            summary = run(PatchEvalBench(), tasks, FakeBackend(scripts), out, settings={"self_review": False},
                          concurrency=1, max_modal_cost=0.1, log=lambda *_: None)
            self.assertEqual(summary["finished"], 0)
        backend = FakeBackend(scripts)
        backend.sandbox_usd = 0.05
        messages = []
        with tempfile.TemporaryDirectory() as out, mock.patch.object(runner, "MODAL_RESERVE_USD", 0.0):
            # After one task costing about $0.05, the reserve is 1.5x that: a second would pass $0.08.
            summary = run(PatchEvalBench(), tasks, backend, out, settings={"self_review": False}, concurrency=1,
                          max_modal_cost=0.08, log=messages.append)
        self.assertEqual(summary["finished"], 1)
        self.assertIn("2 not started", messages[-1])

    def test_reference_fix_rebuilt_from_the_dataset_functions(self):
        def fn(kind, path, start, end, snippet, number=1):
            return {"id": f"{kind}_go_1_{number}", "file_path": path, "start_line": start, "end_line": end,
                    "snippet": snippet}
        sample = {"cve_id": "CVE-X", "programming_language": "Go", "image_url": "img", "cve_description": "d",
                  "patch_url": ["https://github.com/a/b/commit/abc1234", "https://evil.example/x"],
                  "vul_func": [fn("vul", "a.go", 2, 3, "func A() {\n}"), fn("vul", "a.go", 5, 5, "func C() {}", 2)],
                  "fix_func": [fn("fix", "a.go", 2, 4, "func A() {\n\tcheck()\n}"),
                               fn("fix", "a.go", 6, 6, "func C() { check() }", 2)]}
        task = patcheval.task(sample)
        self.assertEqual(patcheval.commit_patch_urls(task), ["https://github.com/a/b/commit/abc1234.patch"])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "a.go"
            path.write_bytes(b"package a\r\nfunc A() {\r\n}\r\n\r\nfunc C() {}\r\n")
            patcheval.apply_reference_fix(task, temp)
            self.assertEqual(path.read_bytes(),
                             b"package a\r\nfunc A() {\r\n\tcheck()\r\n}\r\n\r\nfunc C() { check() }\r\n")
            path.write_text("package a\nfunc Z() {\n}\n", encoding="utf-8")
            with self.assertRaises(ValueError):  # the file does not hold the vulnerable function
                patcheval.apply_reference_fix(task, temp)
            # A function the fix adds has no exact place in the dataset: refuse rather than guess.
            added = patcheval.task({**sample, "fix_func": sample["fix_func"] + [fn("fix", "a.go", 9, 9, "func D() {}")]})
            with self.assertRaises(ValueError):
                patcheval.apply_reference_fix(added, temp)
        self.assertNotIn("vul_func", json.dumps({k: v for k, v in task.items() if k != "grading"}))

    def test_gold_keeps_source_files_the_commit_creates(self):
        patch = ("diff --git a/lib/strip.js b/lib/strip.js\nnew file mode 100644\n--- /dev/null\n+++ b/lib/strip.js\n"
                 "diff --git a/test/strip.js b/test/strip.js\nnew file mode 100644\n"
                 "diff --git a/lib/a.js b/lib/a.js\nindex 1..2 100644\n")
        self.assertEqual(patcheval.created_source_files(patch), {"lib/strip.js"})

    def test_vul4j_image_built_without_the_warm_up(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "Dockerfile").write_text("FROM ubuntu:22.04\nRUN vul4j status\nRUN vul4j-warmup\n"
                                                   "RUN rm -rf /root/vul4j_data/reproduction /root/vul4j_data/clone\n"
                                                   "WORKDIR /\n", encoding="utf-8")
            built = vul4j.dockerfile_without_warmup(temp)
            self.assertEqual(built.read_text(encoding="utf-8"), "FROM ubuntu:22.04\nRUN vul4j status\nWORKDIR /\n")
            with self.assertRaises(ValueError):
                vul4j.dockerfile_without_warmup(Path(temp) / "missing")

    def test_gold_control_prefers_the_fix_commit(self):
        from unittest import mock
        from kido.bench.security import runner
        commit = ("diff --git a/index.js b/index.js\n--- a/index.js\n+++ b/index.js\n@@ -1,2 +1,2 @@\n"
                  f"-{VULNERABLE.splitlines()[0]}\n+{FIXED.splitlines()[0]}\n {VULNERABLE.splitlines()[1]}\n")
        task = {**pe_task("CVE-A"), "grading": {"patch_url": ["https://github.com/a/b/commit/abc1234"]}}
        with mock.patch.object(runner, "fetch_text", return_value=commit) as fetch:
            patch = PatchEvalBench().reference_patch(task, tarball({"index.js": VULNERABLE}))
        fetch.assert_called_once_with("https://github.com/a/b/commit/abc1234.patch")
        self.assertIn(f"+{FIXED.splitlines()[0]}", patch)

    def test_empty_patch_control_grades_without_a_model(self):
        backend = FakeBackend({})
        with tempfile.TemporaryDirectory() as out:
            summary = run(PatchEvalBench(), [pe_task("CVE-A")], backend, out, control="empty", log=lambda *_: None)
        self.assertEqual((summary["scored"], summary["passed"]), (1, 0))
        self.assertEqual(backend.graded["CVE-A"], "\n")

    def test_gold_control_is_refused_where_there_is_no_reference(self):
        with tempfile.TemporaryDirectory() as out:
            summary = run(PatchEvalBench(), [pe_task("CVE-A")], FakeBackend({}), out, control="gold",
                          log=lambda *_: None)
        self.assertEqual(summary["errors"], 1)
        self.assertIsNotNone(Vul4JBench().gold_script({"id": "VUL4J-10"}))


class CliTests(unittest.TestCase):
    def test_vul4j_image_without_evaluate_stops_before_any_task(self):
        from kido.bench.security import __main__ as entry

        class NoEvaluate:
            def __init__(self):
                self.scripts = []

            def execute(self, image, script, **resources):
                self.scripts.append(script)
                return {"code": 2, "stdout": "", "stderr": "invalid choice: 'evaluate'", "seconds": 1.0}

        backend = NoEvaluate()
        with tempfile.TemporaryDirectory() as temp:
            dataset = Path(temp) / "vul4j.csv"
            dataset.write_text(VUL4J_CSV, encoding="utf-8")
            original = entry.make_backend
            entry.make_backend = lambda args: backend
            try:
                with self.assertRaises(SystemExit) as stopped:
                    entry.main(["vul4j", "--dataset", str(dataset), "--out", str(Path(temp) / "run")])
            finally:
                entry.make_backend = original
            self.assertFalse((Path(temp) / "run").exists())
        self.assertIn("vul4j evaluate", str(stopped.exception))
        self.assertEqual(backend.scripts, [vul4j.EVALUATE_PROBE])

    def test_dry_run_starts_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            dataset = Path(temp) / "patcheval_verified.json"
            dataset.write_text(json.dumps(SAMPLES), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli(["patcheval", "--dataset", str(dataset), "--sample", "4", "--out", str(Path(temp) / "run"),
                            "--dry-run"])
            self.assertEqual(code, 0)
            self.assertFalse((Path(temp) / "run").exists())
        text = output.getvalue()
        self.assertIn("4 patcheval task(s)", text)
        self.assertIn("providers ['deepinfra']", text)
        self.assertIn("openrouter.ai only", text)


if __name__ == "__main__":
    unittest.main()
