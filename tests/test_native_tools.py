import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from kido.agent.engine import KidoAgent
from kido.providers.base import ToolsUnsupported
from kido.providers.openai_compatible import OpenAICompatibleProvider


def call(call_id, name, **arguments):
    return {"id": call_id, "name": name, "arguments": json.dumps(arguments)}


class NativeProvider:
    def __init__(self, turns, refuse=False, json_replies=()):
        self.turns = iter(turns)
        self.json_replies = iter(json_replies)
        self.refuse = refuse
        self.requests = []
        self.tool_requests = []

    def chat(self, messages, structured=False):
        self.requests.append(list(messages))
        return next(self.json_replies)

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        if self.refuse:
            raise ToolsUnsupported("model does not support tools")
        self.tool_requests.append((list(messages), tools))
        return next(self.turns)


class NativeLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "a.txt").write_text("alpha\n", encoding="utf-8")
        (self.root / "b.txt").write_text("beta\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def agent(self, provider, mode="native"):
        agent = KidoAgent(root=self.root, provider=provider, tool_calling=mode, lookup_client=False,
                          permission_prompt=lambda *a: "approve")
        self.addCleanup(agent.close, True)
        return agent

    def test_parallel_calls_and_tool_messages(self):
        provider = NativeProvider([
            {"content": "", "tool_calls": [call("c1", "read_file", path="a.txt"), call("c2", "read_file", path="b.txt")]},
            {"content": "Both files read.", "tool_calls": []},
        ])
        agent = self.agent(provider)
        outcome = agent.run_structured("read both")
        self.assertEqual(outcome, {"status": "completed", "answer": "Both files read.", "steps": 2})
        messages, tools = provider.tool_requests[1]
        tool_messages = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["c1", "c2"])
        self.assertIn("alpha", tool_messages[0]["content"])
        self.assertIn("beta", tool_messages[1]["content"])
        assistant = next(m for m in messages if m.get("tool_calls"))
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "read_file")
        # The text protocol and the tool catalog are not sent in native mode.
        system = messages[0]["content"]
        self.assertNotIn("Respond using exactly one JSON object", system)
        self.assertNotIn("Available tools", system)
        self.assertTrue(any(t["function"]["name"] == "read_file" for t in tools))

    def test_bad_arguments_are_reported_to_the_model(self):
        provider = NativeProvider([
            {"content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": "{not json"}]},
            {"content": "Gave up on that.", "tool_calls": []},
        ])
        self.agent(provider).run_structured("read")
        tool_message = next(m for m in provider.tool_requests[1][0] if m["role"] == "tool")
        self.assertIn("not a JSON object", tool_message["content"])

    def test_falls_back_to_json_protocol(self):
        provider = NativeProvider([], refuse=True, json_replies=[json.dumps({"action": "final", "answer": "ok"})])
        agent = self.agent(provider)
        outcome = agent.run_structured("hi")
        self.assertEqual(outcome["status"], "completed")
        self.assertFalse(agent.native)
        self.assertIn("Respond using exactly one JSON object", provider.requests[0][0]["content"])

    def test_json_mode_ignores_chat_tools(self):
        provider = NativeProvider([], json_replies=[json.dumps({"action": "final", "answer": "ok"})])
        self.assertEqual(self.agent(provider, mode="json").run_structured("hi")["answer"], "ok")
        self.assertEqual(provider.tool_requests, [])

    def test_auto_uses_provider_default(self):
        provider = NativeProvider([{"content": "done", "tool_calls": []}])
        provider.native_default = True
        self.assertTrue(self.agent(provider, mode="auto").native)
        provider = NativeProvider([])
        self.assertFalse(self.agent(provider, mode="auto").native)


class FakeStream:
    def __init__(self, lines, status=200, text=""):
        self.lines, self.status_code, self.text = lines, status, text

    def read(self):
        return self.text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_lines(self):
        return iter(self.lines)


class OpenAIStreamingTests(unittest.TestCase):
    def test_accumulates_streamed_tool_calls(self):
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "read_", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "file", "arguments": "{\"path\":"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": " \"a.txt\"}"}},
                                                   {"index": 1, "id": "call_b", "function": {"name": "list_files", "arguments": "{}"}}]}}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        ]
        lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]

        @contextmanager
        def fake_stream(method, url, **kwargs):
            self.assertEqual(kwargs["json"]["tool_choice"], "auto")
            yield FakeStream(lines)

        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        with mock.patch("kido.providers.openai_compatible.httpx.stream", fake_stream):
            turn = provider.chat_tools([{"role": "user", "content": "x"}], [], stream=True)
        self.assertEqual(turn["tool_calls"], [{"id": "call_a", "name": "read_file", "arguments": "{\"path\": \"a.txt\"}"},
                                              {"id": "call_b", "name": "list_files", "arguments": "{}"}])
        self.assertEqual(provider.last_usage["prompt_tokens"], 10)

    def test_rejection_raises_tools_unsupported(self):
        @contextmanager
        def fake_stream(method, url, **kwargs):
            yield FakeStream([], status=400, text='{"error": "This model does not support tools"}')

        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        with mock.patch("kido.providers.openai_compatible.httpx.stream", fake_stream):
            with self.assertRaises(ToolsUnsupported):
                provider.chat_tools([{"role": "user", "content": "x"}], [], stream=True)


if __name__ == "__main__":
    unittest.main()
