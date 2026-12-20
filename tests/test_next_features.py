"""compare_tests, vulnerability playbooks, handing off to a stronger model, and the SWE-bench adapter."""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.engine import KidoAgent, RETRY_NOTE
from kido.agent.playbooks import render, select
from kido.api import COMPARE_TESTS_REQUEST, run_task


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses, name="base"):
        self.responses = iter(responses)
        self.requests = []
        self.name = name

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        return next(self.responses)


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_bytes(b"def parse(value):\n    return value.strip()\n")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()


EDIT = tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()")


def pytest_like(root, failing_with_fix, failing_before):
    """Reports pytest-style failures depending on whether app.py holds the fix."""
    def run(command, timeout):
        fixed = "(value or '')" in (Path(root) / "app.py").read_text(encoding="utf-8")
        failing = failing_with_fix if fixed else failing_before
        lines = [f"FAILED tests/test_app.py::{name} - AssertionError" for name in failing]
        summary = f"=== {len(failing)} failed, 3 passed in 0.1s ===" if failing else "=== 4 passed in 0.1s ==="
        return {"exit_code": 1 if failing else 0, "output": "\n".join(lines + [summary])}
    return run


class CompareTestsTests(RepoCase):
    def run_compare(self, executor, extra=()):
        provider = ScriptedProvider([EDIT, EDIT, tool("compare_tests", command="pytest tests"), *extra,
                                     final("Done"), final("Done; no regression test possible")])
        result = run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False,
                          command_executor=executor)
        return result, provider.requests[3][-1]["content"]

    def test_only_failures_the_change_caused_count(self):
        result, observation = self.run_compare(pytest_like(self.root, ["test_old", "test_strip"], ["test_old"]))
        self.assertIn('"status":"new_failures"', observation)
        self.assertEqual(result.test_comparison["new_failures"], ["test_strip"])
        self.assertEqual(result.test_comparison["already_failing"], ["test_old"])
        self.assertEqual((self.root / "app.py").read_bytes(), b"def parse(value):\n    return (value or '').strip()\n")

    def test_pre_existing_failures_alone_are_not_new(self):
        result, observation = self.run_compare(pytest_like(self.root, ["test_old"], ["test_old", "test_none"]))
        self.assertIn('"status":"no_new_failures"', observation)
        self.assertIn('"fixed":["test_none"]', observation)

    def test_exit_codes_when_the_output_names_no_tests(self):
        def run(command, timeout):
            if command.startswith("python -m py_compile"):  # the finish gate's build check
                return {"exit_code": 0, "output": ""}
            fixed = "(value or '')" in (self.root / "app.py").read_text(encoding="utf-8")
            return {"exit_code": 2 if fixed else 0, "output": "Segmentation fault"}
        result, _ = self.run_compare(run)
        self.assertEqual(result.test_comparison["status"], "new_failures")

    def test_finish_asks_for_a_comparison_once(self):
        provider = ScriptedProvider([EDIT, EDIT, final("Fixed"), final("Fixed; no harness here")])
        run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False,
                 command_executor=lambda c, t: {"exit_code": 0, "output": ""})
        self.assertIn(COMPARE_TESTS_REQUEST, provider.requests[3][-1]["content"])


class PlaybookTests(unittest.TestCase):
    def test_selection_by_cwe_then_words(self):
        self.assertEqual([t for t, _ in select("Fix CVE-2024-1", "Improper Limitation of a Pathname (CWE-22)")],
                         ["Path traversal"])
        self.assertEqual([t for t, _ in select("Fix it", "prototype pollution via __proto__ in merge()")],
                         ["Prototype pollution"])
        self.assertEqual(len(select("x", "CWE-78 CWE-22 CWE-79 CWE-1321")), 2)
        self.assertEqual(render("Fix the typo in the README"), "")

    def test_the_prompt_carries_the_playbook(self):
        with tempfile.TemporaryDirectory() as temp:
            agent = KidoAgent(root=temp, provider=ScriptedProvider([]))
            try:
                prompt = agent.build_prompt("Fix CVE-2025-9", evidence="Zip Slip in the archive extractor")
            finally:
                agent.close()
        self.assertIn("Repair playbook (Path traversal", prompt)


class StrongModelTests(RepoCase):
    def test_takes_over_after_fixes_keep_failing_then_hands_back(self):
        second = tool("edit_file", path="app.py", old_text="return (value or '').strip()",
                      new_text="return str(value or '').strip()")
        third = tool("edit_file", path="app.py", old_text="return str(value or '').strip()",
                     new_text="return str(value or '').strip() or ''")
        base = ScriptedProvider([EDIT, EDIT, tool("run_command", command="pytest -q"), second,
                                 tool("run_command", command="pytest -q -x"), third,
                                 tool("run_command", command="pytest -k parse"), final("Base again")], "base")
        strong = ScriptedProvider([tool("revert_changes", reason="Guarding None is not the bug")]
                                  + [tool("read_file", path="app.py", start=1, end=n) for n in range(1, 6)], "strong")
        events = []
        result = run_task(self.root, "Fix parse", provider=base, strong_provider=strong, lookup_client=False,
                          self_review=False, command_executor=lambda c, t: {"exit_code": 1, "output": "boom"},
                          budget={"max_steps": 14}, on_event=lambda kind, data: events.append(kind))
        self.assertIn(json.dumps(RETRY_NOTE)[1:-1], strong.requests[0][-1]["content"])
        self.assertEqual(len(strong.requests), 6)  # STRONG_STEPS steps, then the regular model again
        self.assertEqual(len(base.requests), 8)
        self.assertEqual(result.usage["strong_model_calls"], 6)
        self.assertEqual(events.count("strong_model"), 6)

    def test_a_failed_project_check_hands_the_correction_to_the_strong_model(self):
        base = ScriptedProvider([EDIT, final("Fixed")])
        strong = ScriptedProvider([tool("edit_file", path="app.py", old_text="return (value or '').strip()",
                                        new_text="return str(value or '').strip()"), final("Corrected")])
        result = run_task(self.root, "Fix parse", provider=base, strong_provider=strong, lookup_client=False,
                          self_review=False, validate=lambda root: {
                              "status": "passed" if "str(" in (Path(root) / "app.py").read_text() else "failed",
                              "diagnostics": "TypeError"})
        self.assertEqual(result.status, "completed")
        self.assertIn("project check failed", strong.requests[0][-1]["content"])
        self.assertEqual(result.usage["escalations"], 1)

    def test_without_a_strong_model_nothing_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            agent = KidoAgent(root=temp, provider=ScriptedProvider([]))
            try:
                self.assertFalse(agent.escalate("stuck"))
                self.assertEqual(agent.strong_steps, 0)
            finally:
                agent.close()


HAS_SWEBENCH = importlib.util.find_spec("swebench") is not None
EVAL_SCRIPT = ("#!/bin/bash\nset -uxo pipefail\ncd /testbed\ngit checkout abc tests/test_w.py\n"
               "git apply -v - <<'EOF_114329324912'\ndiff --git a/tests/test_w.py b/tests/test_w.py\nEOF_114329324912\n"
               ": '>>>>> Start Test Output'\npytest -rA tests/test_w.py\n: '>>>>> End Test Output'\n"
               "git checkout abc tests/test_w.py\n")
INSTANCE = {"instance_id": "acme__widgets-1", "repo": "acme/widgets", "version": "1.0",
            "FAIL_TO_PASS": json.dumps(["tests/test_w.py::test_none"]),
            "PASS_TO_PASS": json.dumps(["tests/test_w.py::test_strip"]), "log_parser": "parse_log_pytest",
            "eval_type": "pass_and_fail", "eval_script": EVAL_SCRIPT, "problem_statement": "parse(None) crashes",
            "patch": "diff --git a/w.py b/w.py\n--- a/w.py\n+++ b/w.py\n@@ -1 +1 @@\n-x\n+y\n"}


def log(none="PASSED", strip="PASSED", exit_code=0, applied=True):
    head = ">>>>> Applied Patch\n" if applied else ">>>>> Patch Apply Failed\n"
    return (head + "+ : '>>>>> Start Test Output'\n=== short test summary info ===\n"
            f"{none} tests/test_w.py::test_none\n{strip} tests/test_w.py::test_strip\n"
            f"+ : '>>>>> End Test Output'\n>>>>> Test Exit Code: {exit_code}\n")


@unittest.skipUnless(HAS_SWEBENCH, "needs pip install 'swebench>=5'")
class SWEBenchTests(unittest.TestCase):
    def setUp(self):
        from kido.bench.security import swe
        self.swe = swe
        self.task = swe.task(INSTANCE)

    def test_task_keeps_grading_data_apart(self):
        self.assertEqual(self.task["image"], "swebench/sweb.eval.x86_64.acme_1776_widgets-1:latest")
        self.assertEqual(self.task["evidence"], "parse(None) crashes")
        self.assertIn("patch", self.task["grading"])
        self.assertNotIn("FAIL_TO_PASS", {k for k in self.task if k != "grading"})

    def test_grading_follows_the_official_report(self):
        patch = INSTANCE["patch"]
        self.assertEqual(self.swe.grade(self.task, patch, log()), (True, "resolved"))
        self.assertEqual(self.swe.grade(self.task, patch, log(none="FAILED", exit_code=1)), (False, "unresolved"))
        self.assertEqual(self.swe.grade(self.task, patch, log(strip="FAILED", exit_code=1)), (False, "unresolved"))
        self.assertFalse(self.swe.grade(self.task, patch, log(applied=False))[0])

    def test_eval_script_applies_like_the_harness_then_runs_the_instance_script(self):
        script = self.swe.evaluate_script(self.task)
        for command in self.swe.APPLY_COMMANDS:
            self.assertIn(f"{command} /tmp/patch.diff", script)
        self.assertIn("base64 -d > /tmp/eval.sh", script)
        self.assertIn("git apply --check --reverse", script)

    def test_test_files_are_not_submitted(self):
        patch = ("diff --git a/w.py b/w.py\n--- a/w.py\n+++ b/w.py\n@@ -1 +1 @@\n-x\n+y\n"
                 "diff --git a/tests/test_w.py b/tests/test_w.py\n--- a/tests/test_w.py\n+++ b/tests/test_w.py\n"
                 "@@ -1 +1,2 @@\n x\n+y\n")
        kept, dropped = self.swe.strip_tests(patch)
        self.assertEqual(dropped, ["tests/test_w.py"])
        self.assertTrue(kept.startswith("diff --git a/w.py") and "tests/test_w.py" not in kept)

    def test_runner_grades_without_kidos_tests_and_never_sends_grading_data(self):
        from kido.bench.security.runner import SWEBench, process

        seen = {}

        class Backend:
            def execute(self, image, script, files=None, binary=False, **resources):
                if binary:
                    return {"code": 0, "stdout": b"tar", "stderr": "", "seconds": 1.0}
                seen["graded"] = next(iter(files.values()))
                return {"code": 0, "stdout": log(), "stderr": "", "seconds": 2.0}

            def run_agent(self, task, data, settings):
                seen["task"] = task
                return {"status": "completed", "usage": {}, "patch": (
                    INSTANCE["patch"] + "diff --git a/tests/test_new.py b/tests/test_new.py\nnew file mode 100644\n"
                    "--- /dev/null\n+++ b/tests/test_new.py\n@@ -0,0 +1 @@\n+x\n")}

        record = process(SWEBench(), self.task, Backend(), {}, None)
        self.assertEqual((record["passed"], record["category"]), (True, "resolved"))
        self.assertEqual(record["test_files_not_submitted"], ["tests/test_new.py"])
        self.assertNotIn("test_new.py", seen["graded"])

    def test_agent_payload_drops_grading(self):
        from kido.bench.security import modal_backend
        with unittest.mock.patch.object(modal_backend, "solve", return_value={"status": "ok"}) as solve, \
                unittest.mock.patch.object(modal_backend, "extract", return_value=Path(".")):
            modal_backend.LocalAgent().run_agent(self.task, b"", {})
        self.assertNotIn("grading", solve.call_args.args[0])


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
