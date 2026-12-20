"""Checks that judge attempts, build checks, the planner, and the evaluation metrics."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from kido.agent.engine import PLAN_HANDOFF, PLAN_REFUSAL
from kido.api import BUILD_BROKEN, run_task
from kido.bench.security import diagnose
from kido.bench.security.__main__ import build_parser, main as cli, settings_from
from kido.tools.buildcheck import build_commands
from kido.tools.checks import check_command


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class Provider:
    """Scripted replies, one script per attempt (later attempts are told about earlier ones); then finishes."""

    def __init__(self, *scripts, model="m"):
        self.scripts = [iter(script) for script in scripts]
        self.requests = []
        self.temperature = 0.1
        self.model = model

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        attempt = 1 if "Earlier attempts at this task were discarded" in messages[1]["content"] else 0
        return next(self.scripts[min(attempt, len(self.scripts) - 1)], final("Done; nothing more is possible here"))


ORIGINAL = "def safe(name):\n    return name\n"
WEAK = tool("edit_file", path="app.py", old_text="    return name", new_text="    return name.replace('../', '')")
STRONG = tool("edit_file", path="app.py", old_text="    return name", new_text="    return name.rsplit('/', 1)[-1]")
REPRO = tool("add_check", kind="reproduction", script="from app import safe\nassert safe('../x') == 'x'\n",
             run="python {script}", filename="repro.py")
BYPASS = tool("add_check", kind="bypass", script="from app import safe\nassert '/' not in safe('....//x')\n",
              run="python {script}", filename="bypass.py")


def judge(root):
    """Pretends to run commands: checks and repros look at app.py as it is when the command runs."""
    def run(command, timeout):
        text = (Path(root) / "app.py").read_text(encoding="utf-8")
        if "bypass" in command:
            ok = "rsplit" in text
        elif "repro" in command or "reproduce" in command:
            ok = text != ORIGINAL
        else:
            ok = True
        return {"exit_code": 0 if ok else 1, "output": "ok" if ok else "AssertionError"}
    return run


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text(ORIGINAL, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()


class CheckTests(RepoCase):
    def test_check_command_carries_its_script(self):
        command = check_command("print(1)\n", "python {script}", "1-repro.py")
        self.assertIn("cat > /tmp/kido-checks/1-repro.py <<'KIDO_CHECK_EOF'\nprint(1)\nKIDO_CHECK_EOF\n", command)
        self.assertTrue(command.endswith("python /tmp/kido-checks/1-repro.py"))

    def test_a_bypass_check_from_one_attempt_sinks_the_weaker_fix(self):
        reproduce = tool("run_command", command="python reproduce.py")
        provider = Provider([reproduce, WEAK, REPRO, final("Fixed")],
                            [reproduce, STRONG, REPRO, BYPASS, final("Fixed")])
        result = run_task(self.root, "Fix the path traversal in safe()", evidence="Path traversal (CWE-22) in safe",
                          provider=provider, lookup_client=False, self_review=False, command_executor=judge(self.root),
                          attempts=2, task_type="security_fix")
        self.assertEqual(result.chosen_attempt, 2)
        self.assertEqual(result.attempts[0]["bypassed"], 1)
        self.assertEqual(result.attempts[1]["bypassed"], 0)
        self.assertEqual(result.attempts[1]["checks"], ["reproduction", "bypass"])
        self.assertIn("rsplit", (self.root / "app.py").read_text(encoding="utf-8"))
        self.assertTrue(result.diagnostics["reproduced_before_edit"])
        first_attempt = [r for r in provider.requests if "Earlier attempts" not in r[1]["content"]]
        self.assertTrue(any("add_check(kind='bypass')" in (m.get("content") or "") for m in first_attempt[-1]))

    def test_a_check_must_reproduce_and_needs_a_fix(self):
        reproduce = tool("run_command", command="python reproduce.py")
        lazy = tool("add_check", kind="reproduction", script="print('fine')\n", run="python {script}")
        provider = Provider([reproduce, lazy, WEAK, lazy, final("Done")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=lambda c, t: {"exit_code": 0, "output": ""})
        observations = [r[-1]["content"] for r in provider.requests[1:]]
        self.assertIn("make your fix first", observations[1])
        self.assertIn("does not reproduce the problem", observations[3])
        self.assertIsNone(result.reproduction_checks)


class BuildCheckTests(RepoCase):
    def test_commands_for_each_toolchain(self):
        for name in ("go.mod", "pom.xml", "tsconfig.json", "Cargo.toml"):
            (self.root / name).write_text("")
        (self.root / "pkg").mkdir()
        for name in ("pkg/a.go", "B.java", "c.ts", "d.rs", "e.js", "f.php"):
            (self.root / name).write_text("")
        commands = dict(build_commands(self.root, ["app.py", "pkg/a.go", "B.java", "c.ts", "d.rs", "e.js", "f.php",
                                                   "gone.py"]))
        self.assertEqual(commands["python"], "python -m py_compile app.py")
        self.assertEqual(commands["go"], "go build ./... && go test -count=1 -run '^$' ./pkg")
        self.assertEqual(commands["maven"], "mvn -o -q -B test-compile")
        self.assertEqual(commands["tsc"], "npx --no-install tsc --noEmit -p .")
        self.assertEqual(commands["cargo"], "cargo check --offline --all-targets -q")
        self.assertEqual(commands["node"], "node --check e.js")
        self.assertEqual(commands["php"], "php -l f.php")
        self.assertEqual(build_commands(self.root, ["README.md"]), [])

    def test_errors_the_change_adds_go_back_before_finishing(self):
        def compile_(command, timeout):
            text = (self.root / "app.py").read_text(encoding="utf-8")
            if "py_compile" in command and "BAD" in text:
                return {"exit_code": 1, "output": 'File "app.py", line 2\nNameError: name BAD is not defined'}
            return {"exit_code": 1 if "reproduce" in command and text == ORIGINAL else 0, "output": ""}

        bad = tool("edit_file", path="app.py", old_text="    return name", new_text="    return name  # BAD")
        good = tool("edit_file", path="app.py", old_text="    return name  # BAD", new_text="    return name.strip()")
        provider = Provider([tool("run_command", command="python reproduce.py"), bad, final("Fixed"), good,
                             final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=compile_)
        feedback = [m["content"] for r in provider.requests for m in r if BUILD_BROKEN[:40] in (m.get("content") or "")]
        self.assertTrue(feedback)
        self.assertEqual(result.build_check["status"], "ok")
        self.assertIn("name.strip()", (self.root / "app.py").read_text(encoding="utf-8"))

    def test_a_project_that_never_builds_is_not_blamed(self):
        def broken(command, timeout):
            return {"exit_code": 1 if "py_compile" in command else 0, "output": "ModuleNotFoundError: no module x"}

        provider = Provider([tool("run_command", command="python reproduce.py"), WEAK, final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=broken)
        self.assertEqual(result.build_check["status"], "unavailable")
        self.assertFalse(any(BUILD_BROKEN[:40] in (m.get("content") or "") for r in provider.requests for m in r))


class PlannerTests(RepoCase):
    def test_the_planner_investigates_and_the_coder_edits(self):
        planner = Provider([tool("read_file", path="app.py"), WEAK,
                            tool("update_notes", notes="Plan: strip ../ in app.py safe(). Facts: app.py:2")],
                           model="planner")
        coder = Provider([WEAK, final("Fixed")], model="coder")
        result = run_task(self.root, "Fix safe()", provider=coder, planner_provider=planner, lookup_client=False,
                          self_review=False)
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(planner.requests), 3)
        self.assertIn(PLAN_REFUSAL, planner.requests[2][-1]["content"])
        self.assertIn("Planning phase", planner.requests[0][-1]["content"])
        self.assertEqual(coder.requests[0][-1]["content"], PLAN_HANDOFF)
        self.assertEqual(result.usage["planner_calls"], 3)
        self.assertIn("replace('../', '')", (self.root / "app.py").read_text(encoding="utf-8"))

    def test_a_planner_that_answers_in_prose_hands_that_over(self):
        planner = Provider([final("The bug is in app.py safe(): strip ../")], model="planner")
        coder = Provider([WEAK, final("Fixed")], model="coder")
        result = run_task(self.root, "Fix safe()", provider=coder, planner_provider=planner, lookup_client=False,
                          self_review=False)
        self.assertEqual(result.status, "completed")
        self.assertIn("The planner's summary:\nThe bug is in app.py", coder.requests[0][-1]["content"])


PATCH = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -10,3 +10,3 @@ def safe(name):
 def safe(name):
-    return name
+    return clean(name)
     # done
diff --git a/tests/test_app.py b/tests/test_app.py
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -1,1 +1,2 @@
 x = 1
+y = 2
"""


class DiagnoseTests(unittest.TestCase):
    def test_touched_lines_and_localization(self):
        self.assertEqual(diagnose.touched_lines(PATCH), {"src/app.py": {11}, "tests/test_app.py": {2}})
        functions = diagnose.reference_from_functions([{"file_path": "src/app.py", "start_line": 9, "end_line": 12}])
        self.assertEqual(diagnose.localization(functions, PATCH),
                         {"reference_files": ["src/app.py"], "file_hit": True, "region_hit": True})
        elsewhere = diagnose.reference_from_functions([{"file_path": "src/app.py", "start_line": 40, "end_line": 50}])
        self.assertFalse(diagnose.localization(elsewhere, PATCH)["region_hit"])
        self.assertEqual(diagnose.reference_from_patch(PATCH), {"src/app.py": [(3, 19)]})  # tests left out
        self.assertFalse(diagnose.localization({"lib/other.py": [(1, 5)]}, PATCH)["file_hit"])
        self.assertIsNone(diagnose.localization(None, PATCH))

    def test_failure_modes_and_summary(self):
        mode = diagnose.failure_mode
        self.assertIsNone(mode({"passed": True}))
        self.assertEqual(mode({"status": "budget_exhausted", "patch": ""}), "out_of_budget")
        self.assertEqual(mode({"status": "gave_up", "patch": ""}), "no_patch")
        self.assertEqual(mode({"status": "completed", "patch": "x", "category": "compilation_fail"}), "compile_error")
        self.assertEqual(mode({"status": "completed", "patch": "x", "localization": {"file_hit": False}}), "wrong_spot")
        self.assertEqual(mode({"status": "completed", "patch": "x", "localization": {"file_hit": True}}), "wrong_fix")
        records = [{"passed": True, "patch": "x", "localization": {"file_hit": True, "region_hit": True},
                    "commands_run": 3, "diagnostics": {"edited": True, "checked_before_edit": True,
                                                       "reproduced_before_edit": True}},
                   {"passed": False, "status": "completed", "patch": "x", "commands_run": 2,
                    "localization": {"file_hit": False, "region_hit": False},
                    "diagnostics": {"edited": True, "checked_before_edit": True, "reproduced_before_edit": False}}]
        summary = diagnose.summarize(records)
        self.assertEqual((summary["file_hit_rate"], summary["region_hit_rate"]), (0.5, 0.5))
        self.assertEqual((summary["checked_before_edit_rate"], summary["reproduction_rate"]), (1.0, 0.5))
        self.assertEqual(summary["failure_modes"], {"wrong_spot": 1})


class CliTests(unittest.TestCase):
    def test_attempts_default_with_commands_and_the_eval_set(self):
        parse = build_parser().parse_args
        self.assertEqual(settings_from(parse(["patcheval", "--dataset", "d", "--out", "o"]))["attempts"], 2)
        self.assertEqual(settings_from(parse(["patcheval", "--dataset", "d", "--out", "o", "--no-commands"]))["attempts"], 1)
        self.assertEqual(settings_from(parse(["vul4j", "--out", "o"]))["attempts"], 1)
        settings = settings_from(parse(["swebench", "--out", "o", "--attempt-models", "a/x, b/y",
                                        "--planner-model", "p/z"]))
        self.assertEqual((settings["attempt_models"], settings["planner_model"]), (["a/x", "b/y"], "p/z"))
        with tempfile.TemporaryDirectory() as temp:
            dataset = Path(temp) / "d.json"
            dataset.write_text(json.dumps([{"cve_id": f"CVE-{i}", "programming_language": "Go", "image_url": "i",
                                            "cve_description": "x"} for i in range(45)]), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                cli(["patcheval", "--dataset", str(dataset), "--out", str(Path(temp) / "o"), "--eval", "--dry-run"])
        self.assertTrue(out.getvalue().startswith("30 patcheval task(s)"))
        self.assertIn("attempts: up to 2 per task", out.getvalue())


if __name__ == "__main__":
    unittest.main()
