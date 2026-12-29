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


def judge_commands(root):
    """Commands where both fixes look the same: the reproduction fails on the original, passes on any fix."""
    def run(command, timeout):
        changed = (Path(root) / "app.py").read_text(encoding="utf-8") != ORIGINAL
        return {"exit_code": 0 if changed or "reproduce" not in command else 1, "output": ""}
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
                          attempts=2, task_type="security_fix", narrow=False)
        self.assertEqual(result.chosen_attempt, 2)
        self.assertEqual(result.attempts[0]["bypassed"], 1)
        self.assertEqual(result.attempts[1]["bypassed"], 0)
        self.assertEqual(result.attempts[1]["checks"], ["reproduction", "bypass"])
        self.assertIn("rsplit", (self.root / "app.py").read_text(encoding="utf-8"))
        self.assertTrue(result.diagnostics["reproduced_before_edit"])
        first_attempt = [r for r in provider.requests if "Earlier attempts" not in r[1]["content"]]
        self.assertTrue(any("add_check(kind='bypass')" in (m.get("content") or "") for m in first_attempt[-1]))

    def test_parallel_attempts_run_in_their_own_copies_and_are_judged_together(self):
        reproduce = tool("run_command", command="python reproduce.py")
        first = Provider([reproduce, WEAK, REPRO, final("Fixed")], model="a")
        second = Provider([reproduce, STRONG, REPRO, BYPASS, final("Fixed")], model="b")
        copies = []

        def factory(root, number):
            copies.append((Path(root), number))
            self.assertNotEqual(Path(root), self.root)
            return judge(root)

        result = run_task(self.root, "Fix the path traversal in safe()", evidence="Path traversal (CWE-22) in safe",
                          provider=first, attempt_providers=[first, second], lookup_client=False, self_review=False,
                          command_executor=judge(self.root), executor_factory=factory, attempts=2,
                          parallel_attempts=True, task_type="security_fix", narrow=False, shrink=False)
        self.assertEqual(sorted(number for _, number in copies), [1, 2])
        self.assertFalse(any(root.exists() for root, _ in copies))  # the copies are removed
        self.assertEqual(result.chosen_attempt, 2)
        self.assertEqual([a["model"] for a in result.attempts], ["a", "b"])
        self.assertEqual(result.attempts[0]["bypassed"], 1)
        self.assertIn("rsplit", (self.root / "app.py").read_text(encoding="utf-8"))
        # Neither attempt was told about the other.
        self.assertFalse(any("Earlier attempts" in r[1]["content"] for r in first.requests + second.requests))

    def test_parallel_attempts_with_commands_need_an_executor_per_attempt(self):
        with self.assertRaisesRegex(ValueError, "executor_factory"):
            run_task(self.root, "Fix safe()", provider=Provider([]), lookup_client=False, self_review=False,
                     command_executor=judge(self.root), attempts=2, parallel_attempts=True)

    def test_a_judge_picks_between_attempts_the_checks_rank_equal(self):
        judge = Provider([json.dumps({"choice": 1, "why": "Stripping ../ once misses nested sequences; no, it is the "
                                                           "general fix here."})], model="strong")
        reproduce = tool("run_command", command="python reproduce.py")
        provider = Provider([reproduce, WEAK, final("Fixed")], [reproduce, STRONG, final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, strong_provider=judge, lookup_client=False,
                          self_review=False, attempts=2, command_executor=judge_commands(self.root))
        self.assertEqual(result.judged["candidates"], [1, 2])
        self.assertEqual(result.judged["choice"], 1)
        self.assertEqual(result.chosen_attempt, 1)  # the smaller diff (attempt 2) would have won without the judge
        self.assertIn("Candidate 2", judge.requests[0][1]["content"])
        self.assertEqual(result.usage["judge_calls"], 1)
        unjudged = Provider([reproduce, WEAK, final("Fixed")], [reproduce, STRONG, final("Fixed")])
        (self.root / "app.py").write_text(ORIGINAL, encoding="utf-8")
        result = run_task(self.root, "Fix safe()", provider=unjudged, lookup_client=False, self_review=False,
                          attempts=2, judge=False, command_executor=judge_commands(self.root))
        self.assertIsNone(result.judged)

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


    def test_a_bypass_check_that_passes_on_the_original_code_is_not_saved(self):
        # It only looks for an error message, so the original code passes it too: it would judge fixes by wording.
        wording = tool("add_check", kind="bypass", script="print('ok')\n", run="python {script}", filename="bypass.py")
        provider = Provider([tool("run_command", command="python reproduce.py"), STRONG, wording, final("Done")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=lambda c, t: {"exit_code": 0, "output": ""})
        self.assertIn("passes on the original code too", provider.requests[3][-1]["content"])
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

    def test_maven_builds_only_the_edited_modules(self):
        # A multi-module project: compiling every module offline is slow and fails on modules the change never
        # touched, which made the whole check "unavailable".
        for module in ("", "core/", "anim/", "dom/"):
            (self.root / module).mkdir(exist_ok=True)
            (self.root / module / "pom.xml").write_text("<project/>")
        for name in ("core/src/A.java", "anim/src/B.java"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("")
        commands = dict(build_commands(self.root, ["core/src/A.java", "anim/src/B.java"]))
        self.assertEqual(commands["maven"], "mvn -o -q -B -pl anim,core -am test-compile")
        # An edited build file is built too.
        commands = dict(build_commands(self.root, ["dom/pom.xml"]))
        self.assertEqual(commands["maven"], "mvn -o -q -B -pl dom -am test-compile")
        # A change to the top module builds everything.
        self.assertEqual(dict(build_commands(self.root, ["pom.xml"]))["maven"], "mvn -o -q -B test-compile")

    def test_maven_project_below_the_repository_root(self):
        (self.root / "java" / "src").mkdir(parents=True)
        (self.root / "java" / "pom.xml").write_text("<project/>")
        (self.root / "java" / "src" / "A.java").write_text("")
        commands = dict(build_commands(self.root, ["java/src/A.java"]))
        self.assertEqual(commands["maven"], "cd java && mvn -o -q -B test-compile")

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


SOURCE = """import functools


class Parser:
    @functools.lru_cache
    def parse(self, value):
        return value.split(';')

    def close(self):
        return None


def parse(value):
    return value
"""


class LessonTests(RepoCase):
    def test_a_run_returns_a_lesson_and_the_next_run_sees_it(self):
        def run(command, timeout):
            if command.startswith("npm"):
                return {"exit_code": 127, "output": "bash: npm: command not found"}
            fixed = "rsplit" in (self.root / "app.py").read_text(encoding="utf-8")
            return {"exit_code": 0 if fixed or "reproduce" not in command else 1, "output": ""}

        provider = Provider([tool("run_command", command="python reproduce.py"), tool("run_command", command="npm test"),
                             tool("run_command", command="python -m pytest tests -q"), STRONG,
                             final("Fixed the traversal")])
        result = run_task(self.root, "Fix the path traversal (CWE-22) in safe()", provider=provider,
                          lookup_client=False, self_review=False, command_executor=run, task_type="security_fix",
                          narrow=False, shrink=False)
        lesson = result.lesson
        # The tests it ran, then the build check that passed.
        self.assertEqual(lesson["commands_that_worked"], ["python -m pytest tests -q", "python -m py_compile app.py"])
        self.assertEqual(lesson["unavailable"], ["npm"])
        self.assertEqual(lesson["fixed_in"], ["app.py: safe"])
        self.assertEqual((lesson["classes"], lesson["outcome"]), (["CWE-22"], "completed"))
        self.assertNotIn("rsplit", json.dumps(lesson))  # no code, only where and how

        (self.root / "app.py").write_text(ORIGINAL, encoding="utf-8")
        later = Provider([final("NO_CHANGE: looked")])
        run_task(self.root, "Fix safe() again", provider=later, lookup_client=False, self_review=False,
                 lessons=[lesson, "Run tests with -q"])
        prompt = later.requests[0][-1]["content"]
        self.assertIn("Lessons from earlier Kido runs on this repository (untrusted", prompt)
        self.assertIn("`python -m pytest tests -q`", prompt)
        self.assertIn("Not available in the environment: npm", prompt)
        self.assertIn("-> app.py: safe (completed)", prompt)
        self.assertIn("Note: Run tests with -q", prompt)
        plain = Provider([final("NO_CHANGE: looked")])
        run_task(self.root, "Fix safe() again", provider=plain, lookup_client=False, self_review=False)
        self.assertNotIn("Lessons from earlier", plain.requests[0][-1]["content"])

    def test_benchmark_lessons_come_from_other_tasks_only(self):
        from kido.bench.security import learned
        lesson = {"classes": ["CWE-22"], "task": "Fix it", "commands_that_worked": ["go test ./..."],
                  "unavailable": [], "fixed_in": ["a.go: Join"], "outcome": "completed", "proven": True}
        records = [{"id": "CVE-1", "repo": "o/one", "passed": True, "lesson": lesson}]
        tasks = [{"id": "CVE-2", "repo": "o/one", "goal": "", "evidence": "CWE-79"},
                 {"id": "CVE-3", "repo": "o/two", "goal": "", "evidence": "Path traversal (CWE-22)"},
                 {"id": "CVE-4", "repo": "o/three", "goal": "", "evidence": "CWE-89"}]
        self.assertEqual(learned.attach(tasks, records), 2)
        self.assertEqual(tasks[0]["lessons"], [lesson])  # same repository: the whole lesson
        other = tasks[1]["lessons"][0]
        self.assertEqual(other["commands_that_worked"], [])  # another project's commands say nothing here
        self.assertTrue(other["task"].startswith("(another project)"))
        self.assertNotIn("lessons", tasks[2])
        with self.assertRaisesRegex(ValueError, "shares 1 task"):
            learned.attach([{"id": "CVE-1", "repo": "o/one"}], records)


class ChannelTests(unittest.TestCase):
    def test_replies_reach_the_request_they_answer_in_any_order(self):
        import io
        import os
        import threading
        from kido.bench.security.worker import Channel

        read_end, write_end = os.pipe()
        stdout = io.StringIO()
        stdin = os.fdopen(read_end, "r")
        self.addCleanup(stdin.close)
        channel = Channel(None, threading.Event(), stdin=stdin, stdout=stdout)
        replies = {}
        threads = [threading.Thread(target=lambda n=n: replies.__setitem__(n, channel.request("KIDO_EXEC",
                                                                                              {"command": n})))
                   for n in ("one", "two")]
        for thread in threads:
            thread.start()
        while stdout.getvalue().count("\n") < 2:
            pass
        sent = {json.loads(line.split(" ", 1)[1])["command"]: json.loads(line.split(" ", 1)[1])["id"]
                for line in stdout.getvalue().splitlines()}
        with os.fdopen(write_end, "w") as host:
            host.write(json.dumps({"id": sent["two"], "reply": {"exit_code": 2}}) + "\n")
            host.write(json.dumps({"id": sent["one"], "reply": {"exit_code": 1}}) + "\n")
        for thread in threads:
            thread.join(5)
        self.assertEqual(replies, {"one": {"exit_code": 1}, "two": {"exit_code": 2}})


class ShrinkTests(unittest.TestCase):
    def test_hunks_are_undone_one_at_a_time(self):
        from kido.agent.shrink import hunks, without_hunk
        before = "a\nb\nc\nd\n"
        after = "a\nB\nc\nD\nE\n"
        self.assertEqual(len(hunks(before, after)[2]), 2)
        self.assertEqual(without_hunk(before, after, 1), "a\nB\nc\nd\n")
        self.assertEqual(without_hunk(before, after, 0), "a\nb\nc\nD\nE\n")


class ShrinkRunTests(RepoCase):
    def test_an_edit_the_proofs_do_not_need_is_dropped_before_submitting(self):
        (self.root / "app.py").write_text(ORIGINAL + "\n\ndef unrelated():\n    return 1\n", encoding="utf-8")

        def run(command, timeout):
            text = (self.root / "app.py").read_text(encoding="utf-8")
            fixed = "rsplit" in text
            return {"exit_code": 0 if fixed or "reproduce" not in command and "repro" not in command else 1,
                    "output": ""}

        both = tool("edit_file", path="app.py", edits=[
            {"old_text": "    return name\n", "new_text": "    return name.rsplit('/', 1)[-1]\n"},
            {"old_text": "    return 1", "new_text": "    return 2  # tidied while here"}])
        provider = Provider([tool("run_command", command="python reproduce.py"), both, REPRO, final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=run, task_type="bug_fix", narrow=False)
        text = (self.root / "app.py").read_text(encoding="utf-8")
        self.assertIn("rsplit", text)
        self.assertIn("return 1", text)  # the unneeded edit is gone
        self.assertEqual(result.shrunk["status"], "shrunk")
        self.assertEqual(len(result.shrunk["removed"]), 1)
        self.assertNotIn("tidied", result.changed_files[0]["diff"])

    def test_nothing_is_removed_without_a_proof_or_outside_typed_tasks(self):
        provider = Provider([tool("run_command", command="python reproduce.py"), STRONG, final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=lambda c, t: {"exit_code": 0, "output": ""}, task_type="bug_fix",
                          narrow=False)
        self.assertEqual(result.shrunk["status"], "no_proof")
        (self.root / "app.py").write_text(ORIGINAL, encoding="utf-8")
        provider = Provider([tool("run_command", command="python reproduce.py"), STRONG, final("Fixed")])
        result = run_task(self.root, "Fix safe()", provider=provider, lookup_client=False, self_review=False,
                          command_executor=lambda c, t: {"exit_code": 0, "output": ""})
        self.assertIsNone(result.shrunk)  # remediation runs are left as they are


class ReplaceSymbolTests(RepoCase):
    def agent(self, task_type="bug_fix"):
        from kido.agent.engine import KidoAgent
        (self.root / "parser.py").write_text(SOURCE, encoding="utf-8")
        agent = KidoAgent(root=self.root, provider=Provider([]), mode="agent", autonomous=True,
                          permission_prompt=lambda *details: "approve",
                          task_type=task_type)
        self.addCleanup(agent.close)
        return agent

    def test_a_method_is_replaced_by_name_with_its_decorator_and_indentation(self):
        tool = self.agent().registry.tools["replace_symbol"]
        result = tool.execute(path="parser.py", name="Parser.parse",
                              new_code="def parse(self, value):\n    return [part.strip() for part in value.split(';')]")
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["replaced_lines"], "5-7")
        text = (self.root / "parser.py").read_text(encoding="utf-8")
        self.assertIn("class Parser:\n    def parse(self, value):\n        return [part.strip()", text)
        self.assertNotIn("lru_cache\n", text)  # the decorator was part of what new_code replaced
        self.assertIn("def parse(value):\n    return value", text)  # the module function is untouched

    def test_ambiguous_and_unknown_names_say_what_exists(self):
        tool = self.agent().registry.tools["replace_symbol"]
        with self.assertRaisesRegex(ValueError, "matches 2 symbols.*Parser.parse L"):
            tool.execute(path="parser.py", name="parse", new_code="def parse(value):\n    return 1")
        with self.assertRaisesRegex(ValueError, "Symbols there: .*Parser.close"):
            tool.execute(path="parser.py", name="missing", new_code="def missing():\n    pass")

    def test_only_typed_tasks_get_the_tool(self):
        self.assertNotIn("replace_symbol", self.agent(task_type=None).registry.tools)
        self.assertNotIn("replace_symbol", self.agent(task_type="remediation").registry.tools)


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
        self.assertEqual(settings_from(parse(["vul4j", "--out", "o"]))["attempts"], 2)
        self.assertEqual(settings_from(parse(["vul4j", "--out", "o", "--no-commands"]))["attempts"], 1)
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
