"""Working memory: update_notes, notes that survive compaction, and honest history sizing."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.context import ELIDED_PREFIX, compact_history, messages_chars, shrink_arguments
from kido.agent.engine import COMMANDS_LINE, NO_COMMANDS_LINE, KidoAgent
from kido.api import run_task
from kido.config import AUTONOMOUS_SYSTEM_PROMPT
from kido.tools.notes import GUIDANCE, MAX_NOTES_CHARS, UpdateNotesTool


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


class NotesToolTests(unittest.TestCase):
    def test_notes_replace_and_are_bounded(self):
        notes = UpdateNotesTool()
        self.assertEqual(notes.execute(notes=" Plan: fix parse() \n")["notes"], "Plan: fix parse()")
        self.assertEqual(notes.current, "Plan: fix parse()")
        for bad in ("", "  ", "x" * (MAX_NOTES_CHARS + 1), None):
            with self.assertRaises(ValueError):
                notes.execute(notes=bad)


def observation(content):
    return {"role": "user", "content": content}


class CompactionTests(unittest.TestCase):
    def test_latest_notes_survive_and_older_notes_are_marked_superseded(self):
        messages = [{"role": "system", "content": "s"}]
        index = {}
        for i, (name, text) in enumerate([("update_notes", "Plan: v1"), ("read_file", "x" * 1000),
                                          ("update_notes", "Plan: v2 " + "y" * 900), ("read_file", "x" * 1000),
                                          ("read_file", "x" * 1000), ("read_file", "x" * 1000)], start=1):
            messages.append(observation(text))
            index[i] = (name, f"sig{i}", f"{name} ok")
        dropped = compact_history(messages, index, budget=2000, keep_recent=2)
        self.assertEqual(dropped, ["sig1", "sig2", "sig4"])
        self.assertIn("replaced by a later update_notes", messages[1]["content"])
        self.assertTrue(messages[3]["content"].startswith("Plan: v2"))  # pinned, though older than keep_recent
        self.assertEqual(messages[6]["content"], "x" * 1000)

    def test_old_edit_arguments_shrink_in_all_three_formats(self):
        body = "z" * 2000
        native = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "create_file",
                                                          "arguments": json.dumps({"path": "a.py", "content": body})}},
            {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})}}],
            "provider_blocks": {"reasoning_content": "kept"}}
        shrunk = shrink_arguments(native)
        arguments = json.loads(shrunk["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(arguments["path"], "a.py")
        self.assertIn("elided", arguments)
        self.assertEqual(shrunk["tool_calls"][1], native["tool_calls"][1])
        self.assertEqual(shrunk["tool_calls"][0]["id"], "c1")
        self.assertEqual(shrunk["provider_blocks"], {"reasoning_content": "kept"})

        text = {"role": "assistant", "content": tool("edit_file", path="b.py", old_text=body, new_text=body)}
        action = json.loads(shrink_arguments(text)["content"])
        self.assertEqual((action["tool"], action["arguments"]["path"]), ("edit_file", "b.py"))

        claude = {"role": "assistant", "content": "", "provider_blocks": [
            {"type": "thinking", "thinking": "t", "signature": "s"},
            {"type": "tool_use", "id": "t1", "name": "edit_file", "input": {"path": "c.py", "new_text": body}}]}
        blocks = shrink_arguments(claude)["provider_blocks"]
        self.assertEqual(blocks[0], claude["provider_blocks"][0])
        self.assertEqual(blocks[1]["input"]["path"], "c.py")
        self.assertNotIn("new_text", blocks[1]["input"])

        small = {"role": "assistant", "content": tool("edit_file", path="d.py", old_text="a", new_text="b")}
        self.assertIs(shrink_arguments(small), small)

    def test_size_counts_arguments_but_not_reasoning(self):
        call = {"role": "assistant", "content": None, "provider_blocks": {"reasoning_content": "r" * 5000},
                "tool_calls": [{"function": {"name": "create_file", "arguments": "a" * 300}}]}
        self.assertEqual(messages_chars([call, {"role": "tool", "content": "o" * 10}]), 310)
        claude = {"role": "assistant", "content": "", "provider_blocks": [
            {"type": "thinking", "thinking": "t" * 5000}, {"type": "text", "text": "hi"}]}
        self.assertEqual(messages_chars([claude]), 2)

    def test_recent_edits_keep_their_arguments(self):
        body = "z" * 2000
        messages = [{"role": "system", "content": "s"},
                    {"role": "assistant", "content": tool("create_file", path="old.py", content=body)},
                    observation("x" * 1000),
                    {"role": "assistant", "content": tool("create_file", path="new.py", content=body)},
                    observation("x" * 1000)]
        index = {2: ("create_file", "a", "ok"), 4: ("create_file", "b", "ok")}
        compact_history(messages, index, budget=1000, keep_recent=1)
        self.assertIn("elided", messages[1]["content"])
        self.assertIn(body, messages[3]["content"])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        for i in range(6):
            (self.root / f"f{i}.py").write_text(f"# file {i}\n" + "x = 1\n" * 200, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_notes_outlive_compaction_in_a_real_run(self):
        reads = [tool("read_file", path=f"f{i}.py") for i in range(6)]
        provider = ScriptedProvider([tool("update_notes", notes="Facts: the bug is in f3.py line 9")] + reads
                                    + [final("NO_CHANGE: nothing to fix")])
        events = []
        run_task(self.root, "Find it", provider=provider, lookup_client=False, self_review=False,
                 budget={"history_char_budget": 3000}, on_event=lambda e, d: events.append(e))
        self.assertIn("context_compacted", events)
        last = provider.requests[-1]
        self.assertTrue(any("Facts: the bug is in f3.py line 9" in (m.get("content") or "") for m in last))
        self.assertTrue(any((m.get("content") or "").startswith(ELIDED_PREFIX) for m in last))

    def test_prompt_explains_notes_and_drops_the_no_commands_line_only_with_run_command(self):
        self.assertIn(NO_COMMANDS_LINE, AUTONOMOUS_SYSTEM_PROMPT)  # the replacement must keep matching
        plain = KidoAgent(root=self.root, provider=ScriptedProvider([]), autonomous=True)
        commands = KidoAgent(root=self.root, provider=ScriptedProvider([]), autonomous=True,
                             command_executor=lambda c, t: {"exit_code": 0, "output": ""})
        try:
            self.assertIn(GUIDANCE.splitlines()[0], plain.build_system_prompt())
            self.assertIn(NO_COMMANDS_LINE, plain.build_system_prompt())
            self.assertNotIn(NO_COMMANDS_LINE, commands.build_system_prompt())
            self.assertIn(COMMANDS_LINE, commands.build_system_prompt())
        finally:
            plain.close()
            commands.close()


if __name__ == "__main__":
    unittest.main()
