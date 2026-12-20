"""Localization from evidence, reverting a failed approach, multiple attempts and batched compaction."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.context import ELIDED_PREFIX, build_repo_brief, compact_history
from kido.agent.engine import KidoAgent, REPRODUCE_NOTE, RETRY_NOTE
from kido.agent.localize import evidence_locations, tested_sources
from kido.api import attempt_score, run_task, RunResult
from kido.providers.openai_compatible import _usage


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.temperature = 0.1
        self.temperatures = []

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        self.temperatures.append(self.temperature)
        return next(self.responses)


FILES = {"src/app/parse.py": "import re\n\ndef parse(v):\n    return v.strip()\n",
         "tests/test_parse.py": "from src.app.parse import parse\n",
         "app/Parser.java": "", "src/main/java/com/ex/Parser.java": "a\nb\nreturn x;\n",
         "lib/util.js": "x\ny\n", "lib/util.test.js": "const u = require('./util')\n",
         "pkg/codec/decode.go": "", "pkg/codec/encode.go": "", "pkg/codec/decode_test.go": ""}
EVIDENCE = '''Traceback (most recent call last):
  File "/usr/lib/python3.12/site-packages/pytest.py", line 3, in main
  File "/home/runner/work/proj/proj/tests/test_parse.py", line 9, in test_none
  File "/home/runner/work/proj/proj/src/app/parse.py", line 4, in parse
AttributeError: 'NoneType' object has no attribute 'strip'
    at com.ex.Parser.parse(Parser.java:3)
    at java.base/java.lang.Thread.run(Thread.java:833)
    at Object.<anonymous> (/app/lib/util.js:2:5)
FAIL lib/util.test.js
FAILED tests/test_parse.py::test_none - AttributeError
'''


class LocalizationTests(unittest.TestCase):
    def test_project_frames_and_failing_tests(self):
        lines = evidence_locations(EVIDENCE, list(FILES), FILES.__getitem__)
        self.assertEqual(lines, [
            "src/app/parse.py:4 in parse (stack frame): return v.strip()",
            "src/main/java/com/ex/Parser.java:3 in com.ex.Parser.parse (stack frame): return x;",
            "lib/util.js:2 in Object.<anonymous> (stack frame): y",
            "tests/test_parse.py fails; it exercises src/app/parse.py",
            "lib/util.test.js fails; it exercises lib/util.js"])
        self.assertFalse(any("site-packages" in line or "Thread.java" in line for line in lines))

    def test_go_and_java_tests_map_by_name(self):
        self.assertEqual(tested_sources("pkg/codec/decode_test.go", list(FILES), FILES.__getitem__)[0],
                         "pkg/codec/decode.go")
        files = ["src/main/java/a/Codec.java", "src/test/java/a/CodecTest.java"]
        self.assertEqual(tested_sources(files[1], files, lambda p: ""), [files[0]])

    def test_nothing_from_plain_prose_or_unknown_paths(self):
        self.assertEqual(evidence_locations("The parser crashes on empty input.", list(FILES), FILES.__getitem__), [])
        self.assertEqual(evidence_locations('File "/x/other.py", line 3, in f', list(FILES), FILES.__getitem__), [])

    def test_brief_puts_the_locations_first(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for path, text in FILES.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
            agent = KidoAgent(root=root, provider=ScriptedProvider([]))
            try:
                agent.registry.index.index()
                brief = build_repo_brief(agent.registry.workspace, agent.registry.index, "Fix it", EVIDENCE)
            finally:
                agent.close()
        self.assertIn("Locations the evidence points at", brief)
        self.assertIn("src/app/parse.py:4 in parse", brief)


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_bytes(b"def parse(value):\n    return value.strip()\n")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()


EDIT = tool("edit_file", path="app.py", old_text="return value.strip()", new_text="return (value or '').strip()")
SECOND = tool("edit_file", path="app.py", old_text="return (value or '').strip()",
              new_text="return str(value or '').strip()")


class RevertTests(RepoCase):
    def test_revert_restores_files_and_remembers_why(self):
        provider = ScriptedProvider([
            EDIT, tool("create_file", path="helper.py", content="x = 1\n"),
            tool("revert_changes", reason="Guarding None did not fix the crash; the bug is in the caller"),
            final("NO_CHANGE: the problem is outside this repository")])
        result = run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False)
        self.assertEqual(result.status, "no_change")
        self.assertEqual((self.root / "app.py").read_bytes(), b"def parse(value):\n    return value.strip()\n")
        self.assertFalse((self.root / "helper.py").exists())
        observation = provider.requests[3][-1]["content"]
        self.assertIn("the bug is in the caller", observation)
        self.assertIn("update_notes", observation)

    def test_first_edit_before_reproducing_is_refused_once_and_stacked_failing_fixes_get_a_note(self):
        third = tool("edit_file", path="app.py", old_text="return str(value or '').strip()",
                     new_text="return str(value or '').strip() or ''")
        failing = lambda command, timeout: {"exit_code": 1, "output": "AssertionError"}
        provider = ScriptedProvider([
            EDIT, EDIT, tool("run_command", command="pytest -q"), SECOND, tool("run_command", command="pytest -q -x"),
            third, tool("run_command", command="pytest -q -k parse"), final("Done"), final("Done; no test")])
        run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False,
                 command_executor=failing)
        observations = [r[-1]["content"] for r in provider.requests[1:]]
        # The first edit is refused and not applied; the same edit sent again goes through.
        self.assertIn(json.dumps(REPRODUCE_NOTE)[1:-1], observations[0])
        self.assertIn('"success": false', observations[0].replace('"success":false', '"success": false'))
        self.assertNotIn(json.dumps(REPRODUCE_NOTE)[1:-1], observations[1])
        self.assertFalse(any(json.dumps(RETRY_NOTE)[1:-1] in o for o in observations[:6]))
        self.assertIn(json.dumps(RETRY_NOTE)[1:-1], observations[6])

    def test_no_refusal_once_a_command_has_run_or_without_commands(self):
        ran = lambda command, timeout: {"exit_code": 1, "output": "AttributeError"}
        provider = ScriptedProvider([tool("run_command", command="python repro.py"), EDIT, final("Done"),
                                     final("Done; no test"), final("Done; nothing to compare")])
        run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False,
                 command_executor=ran)
        self.assertNotIn(json.dumps(REPRODUCE_NOTE)[1:-1], provider.requests[2][-1]["content"])
        self.assertIn("(value or '')", (self.root / "app.py").read_text(encoding="utf-8"))
        (self.root / "app.py").write_bytes(b"def parse(value):\n    return value.strip()\n")
        plain = ScriptedProvider([EDIT, final("Done")])
        self.assertEqual(run_task(self.root, "Fix parse", provider=plain, lookup_client=False,
                                  self_review=False).status, "completed")
        self.assertNotIn(json.dumps(REPRODUCE_NOTE)[1:-1], plain.requests[1][-1]["content"])


class AttemptTests(RepoCase):
    def test_keeps_the_best_attempt_and_steers_later_ones(self):
        def validate(workspace):
            text = (Path(workspace) / "app.py").read_text(encoding="utf-8")
            return {"status": "passed" if "str(" in text else "failed", "diagnostics": "None still crashes"}

        provider = ScriptedProvider([EDIT, final("Fixed"), final("Fixed again"),
                                     tool("edit_file", path="app.py", old_text="return value.strip()",
                                          new_text="return str(value or '').strip()"), final("Fixed")])
        events = []
        result = run_task(self.root, "Fix parse", provider=provider, lookup_client=False, self_review=False,
                          validate=validate, attempts=3, on_event=lambda kind, data: events.append(kind))
        self.assertEqual(result.chosen_attempt, 2)
        self.assertEqual(len(result.attempts), 2)  # the second passed every check, so the third never ran
        self.assertEqual(result.attempts[0]["validation"], "failed")
        self.assertIn("str(value or '')", (self.root / "app.py").read_text(encoding="utf-8"))
        self.assertIn("attempt 1 changed app.py and the project check failed", provider.requests[3][1]["content"]
                      + provider.requests[3][-1]["content"])
        self.assertEqual(provider.temperatures[0], 0.1)
        self.assertEqual(provider.temperatures[-1], 0.7)
        self.assertEqual(provider.temperature, 0.1)
        self.assertEqual(events.count("attempt"), 2)
        self.assertEqual(result.usage["model_calls"], 5)

    def test_score_prefers_checked_finished_small_changes(self):
        change = lambda n: [{"path": "a", "diff": "+x\n" * n}]
        good = RunResult("completed", "", changed_files=change(1), validation={"status": "passed"})
        big = RunResult("completed", "", changed_files=change(9), validation={"status": "passed"})
        failed = RunResult("completed", "", changed_files=change(1), validation={"status": "failed"})
        unfinished = RunResult("budget_exhausted", "", changed_files=change(1), validation={"status": "passed"})
        rejected = RunResult("guard_rejected", "", changed_files=change(1))
        ranked = sorted([rejected, failed, unfinished, big, good], key=attempt_score, reverse=True)
        self.assertEqual(ranked, [good, big, unfinished, failed, rejected])

    def test_attempts_refuse_checkpoints(self):
        with self.assertRaises(ValueError):
            run_task(self.root, "Fix", provider=ScriptedProvider([]), attempts=2, checkpoint=lambda d: None)


class CacheFriendlyCompactionTests(unittest.TestCase):
    def test_compacts_in_one_batch_down_to_the_target(self):
        messages = [{"role": "system", "content": "s"}] + [{"role": "user", "content": "x" * 1000} for _ in range(10)]
        index = {i: ("read_file", f"sig{i}", "ok") for i in range(1, 11)}
        self.assertEqual(compact_history(messages, index, budget=10500), [])
        messages.append({"role": "user", "content": "x" * 1000})
        index[11] = ("read_file", "sig11", "ok")
        dropped = compact_history(messages, index, budget=10500)
        # Oldest first, only until history is at most 60% of the budget; recent observations stay whole.
        self.assertEqual(dropped, [f"sig{i}" for i in range(1, 7)])
        self.assertTrue(messages[6]["content"].startswith(ELIDED_PREFIX))
        self.assertEqual(messages[7]["content"], "x" * 1000)
        # The next steps add output without rewriting anything earlier.
        messages.append({"role": "user", "content": "x" * 1000})
        index[12] = ("read_file", "sig12", "ok")
        self.assertEqual(compact_history(messages, index, budget=10500), [])

    def test_cache_hits_are_read_from_deepseek_and_openai_usage(self):
        self.assertEqual(_usage({"prompt_tokens": 100, "completion_tokens": 5,
                                 "prompt_cache_hit_tokens": 80})["cache_read_tokens"], 80)
        self.assertEqual(_usage({"prompt_tokens": 100, "completion_tokens": 5,
                                 "prompt_tokens_details": {"cached_tokens": 60}})["cache_read_tokens"], 60)


if __name__ == "__main__":
    unittest.main()
