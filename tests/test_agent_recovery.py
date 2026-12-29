"""How the agent loop recovers from a stuck or confused model: repeated calls and failed edits."""

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses, delay=0.0):
        self.responses, self.delay = iter(responses), delay
        self.last_usage = None

    def chat(self, messages, structured=False):
        time.sleep(self.delay)
        return next(self.responses)


class RepeatLoopTests(unittest.TestCase):
    def workspace(self):
        temp = Path(tempfile.mkdtemp())
        (temp / "aaa").mkdir()
        for i in range(45):  # Enough early matches to fill the result limit before printing/latex.py.
            (temp / "aaa" / f"m{i:02d}.py").write_bytes(b"from printing import latex\n")
        (temp / "printing").mkdir()
        (temp / "printing" / "latex.py").write_bytes(b"def latex(e):\n    # latex printer\n    return latex_str(e)\n" * 3)
        return temp

    def test_search_reports_where_matches_concentrate(self):
        from kido.tools.search import SearchCodeTool
        from kido.tools.workspace import Workspace
        temp = self.workspace()
        results = SearchCodeTool(Workspace(temp)).execute("latex")
        note = results[-1]
        self.assertIn("showing 40 of", note["note"])
        self.assertEqual(note["files_named_like_query"], ["printing/latex.py"])
        self.assertTrue(note["files_with_most_matches"][0].startswith("printing/latex.py"))
        shutil.rmtree(temp, ignore_errors=True)

    def test_repeats_get_a_redirect_and_then_stop_the_run(self):
        from kido.agent.engine import KidoAgent
        temp = self.workspace()
        search = tool("search_code", query="latex")
        provider = ScriptedProvider([search, tool("search_code", query="pretty"), search, search, search,
                                     final("never reached")])
        agent = KidoAgent(root=temp, provider=provider, autonomous=True, lookup_client=False,
                          budget={"max_steps": 10})
        events = []
        outcome = agent.run_structured("fix latex", callback=lambda e, d: events.append((e, d)))
        agent.close(purge=True)
        self.assertEqual(outcome["status"], "gave_up")
        self.assertIn("repeating tool calls", outcome["answer"])
        self.assertEqual(outcome["steps"], 5)  # Stopped after the third repeat, not at the step budget.
        failures = [d for e, d in events if e == "tool_result" and not d["success"]]
        self.assertEqual(len(failures), 3)  # Repeats count as failed tool calls in the metrics.
        self.assertIn("printing/latex.py", failures[0]["error"])
        shutil.rmtree(temp, ignore_errors=True)

    def test_a_new_call_resets_the_repeat_count(self):
        from kido.agent.engine import KidoAgent
        temp = self.workspace()
        search = tool("search_code", query="latex")
        provider = ScriptedProvider([search, search, search, tool("read_file", path="printing/latex.py"),
                                     search, search, final("done")])
        agent = KidoAgent(root=temp, provider=provider, autonomous=True, lookup_client=False,
                          budget={"max_steps": 10})
        outcome = agent.run_structured("fix latex")
        agent.close(purge=True)
        self.assertEqual(outcome["status"], "completed")
        shutil.rmtree(temp, ignore_errors=True)

    def test_stalled_step_hands_the_existing_conversation_to_strong_provider(self):
        from kido.agent.engine import KidoAgent
        search = tool("search_code", query="latex")
        for responses in ([search] * 4, ["invalid"] * 3):
            with self.subTest(response=responses[0]), tempfile.TemporaryDirectory() as temp:
                agent = KidoAgent(root=Path(temp), provider=ScriptedProvider(responses), autonomous=True,
                                  lookup_client=False, budget={"max_steps": 8, "max_protocol_errors": 2})
                agent.strong_provider = ScriptedProvider([final("recovered")])
                try:
                    outcome = agent.run_structured("inspect project")
                    self.assertEqual(outcome["answer"], "recovered")
                    self.assertEqual(agent.usage["strong_model_calls"], 1)
                finally:
                    agent.close(purge=True)



class EditErrorTests(unittest.TestCase):
    """The edit failures seen in the SWE-bench pilot, each answered with what to do next."""

    def setUp(self):
        from kido.agent.engine import KidoAgent
        self.temp = Path(tempfile.mkdtemp())
        (self.temp / "pkg").mkdir()
        (self.temp / "pkg" / "pipeline.py").write_bytes(
            b"class Pipeline:\n    def __init__(self, steps):\n        self.steps = steps\n\n"
            b"    def fit(self):\n        return self\n\n    def score(self):\n        return self\n")
        (self.temp / "pkg" / "forms.py").write_bytes(b'help_text = help_text.format("../password/")\n')
        self.agent = KidoAgent(root=self.temp, provider=ScriptedProvider([]), autonomous=True,
                               lookup_client=False)
        self.edit = self.agent.registry.tools["edit_file"]

    def tearDown(self):
        self.agent.close(purge=True)
        shutil.rmtree(self.temp, ignore_errors=True)

    def error(self, **arguments):
        with self.assertRaises(ValueError) as caught:
            self.edit.execute(**arguments)
        return str(caught.exception)

    def test_missing_old_text_explains_how_to_add_code(self):
        message = self.error(path="pkg/pipeline.py", new_text="    def __len__(self):\n        return 1")
        self.assertIn("old_text is missing", message)
        self.assertIn("To add new code", message)

    def test_wrong_indentation_shows_the_real_lines(self):
        message = self.error(path="pkg/pipeline.py", old_text="def fit(self):\n\treturn self",
                             new_text="x")
        self.assertIn("line 5", message)
        self.assertIn("    def fit(self):\n        return self", message)

    def test_text_from_another_file_is_pointed_at(self):
        message = self.error(path="pkg/pipeline.py", old_text='help_text = help_text.format("../password/")',
                             new_text="x")
        self.assertIn("pkg/forms.py", message)

    def test_ambiguous_match_lists_the_lines(self):
        message = self.error(path="pkg/pipeline.py", old_text="        return self", new_text="x")
        self.assertIn("matches 2 places", message)
        self.assertIn("lines 6, 9", message)

    def test_nothing_is_applied_on_a_guess(self):
        self.error(path="pkg/pipeline.py", old_text="def fit(self):\n\treturn self", new_text="x")
        self.assertNotIn(b"x", (self.temp / "pkg" / "pipeline.py").read_bytes().replace(b"\n", b""))


if __name__ == "__main__":
    unittest.main()
