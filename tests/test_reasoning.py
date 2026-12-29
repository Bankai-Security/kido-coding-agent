"""Reasoning models: replies cut off by the output limit, the reasoning setting, and streamed reasoning."""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from kido.agent.engine import CUT_OFF_NOTE, MAX_CUT_OFF_REPLIES, MAX_OUTPUT_CEILING, KidoAgent
from kido.providers.openai_compatible import OpenAICompatibleProvider


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


def call(call_id, name, arguments):
    return {"id": call_id, "name": name, "arguments": arguments}


class CutOffProvider:
    """Replays (reply, finish_reason) pairs and records the output limit of every request."""

    def __init__(self, replies, max_tokens=4096):
        self.replies = iter(replies)
        self.max_tokens = max_tokens
        self.last_usage = None
        self.last_finish_reason = None
        self.limits, self.requests = [], []

    def _next(self, messages):
        self.limits.append(getattr(self, "max_tokens", "unset"))
        self.requests.append(list(messages))
        reply, self.last_finish_reason = next(self.replies)
        return reply

    def chat(self, messages, structured=False):
        return self._next(messages)

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        return self._next(messages)


class EngineCutOffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "a.txt").write_text("alpha\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def agent(self, provider, mode="json", **budget):
        agent = KidoAgent(root=self.root, provider=provider, tool_calling=mode, lookup_client=False,
                          permission_prompt=lambda *a: "approve", budget={"max_steps": 12, **budget})
        self.addCleanup(agent.close, True)
        return agent

    def test_native_cut_off_reply_is_retried_with_more_room_and_its_calls_do_not_run(self):
        half_written = call("c1", "create_file", '{"path": "b.txt", "content": "be')
        provider = CutOffProvider([
            ({"content": "", "tool_calls": [half_written]}, "length"),
            ({"content": "", "tool_calls": [call("c2", "read_file", '{"path": "a.txt"}')]}, "tool_calls"),
            ({"content": "Read a.txt.", "tool_calls": []}, "stop"),
        ])
        agent = self.agent(provider, mode="native")
        events = []
        outcome = agent.run_structured("read a.txt", callback=lambda e, d: events.append((e, d)))
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(provider.limits, [4096, 8192, 8192])  # doubled once, kept for the rest of the run
        self.assertEqual(provider.max_tokens, 4096)  # and restored when the run ends
        self.assertFalse((self.root / "b.txt").exists())
        self.assertNotIn("create_file", [d["tool"] for e, d in events if e == "tool_call"])
        # The retry is the same request: the cut-off reply is not added to the conversation.
        self.assertEqual(len(provider.requests[1]), len(provider.requests[0]))
        self.assertEqual(agent.usage_report()["cut_off_replies"], 1)

    def test_cut_off_json_reply_is_not_a_protocol_error(self):
        provider = CutOffProvider([('{"action": "tool", "tool": "read_fi', "length")] * 2
                                  + [(final("ok"), "stop")])
        outcome = self.agent(provider, max_protocol_errors=1).run_structured("hi")
        self.assertEqual(outcome, {"status": "completed", "answer": "ok", "steps": 3})

    def test_limit_grows_to_the_ceiling_then_the_model_is_asked_to_be_brief(self):
        provider = CutOffProvider([("", "length")] * (MAX_CUT_OFF_REPLIES - 1) + [(final("ok"), "stop")])
        outcome = self.agent(provider).run_structured("hi")
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(provider.limits, [4096, 8192, 16384, MAX_OUTPUT_CEILING, MAX_OUTPUT_CEILING])
        self.assertEqual(provider.requests[-1][-1], {"role": "user", "content": CUT_OFF_NOTE})
        self.assertNotIn(CUT_OFF_NOTE, json.dumps(provider.requests[-2]))

    def test_run_gives_up_after_consecutive_cut_off_replies(self):
        provider = CutOffProvider([("", "length")] * MAX_CUT_OFF_REPLIES + [(final("never"), "stop")])
        agent = self.agent(provider)
        outcome = agent.run_structured("hi")
        self.assertEqual(outcome["status"], "gave_up")
        self.assertIn("hit the output limit", outcome["answer"])
        self.assertEqual(outcome["steps"], MAX_CUT_OFF_REPLIES)
        self.assertEqual(agent.usage_report()["cut_off_replies"], MAX_CUT_OFF_REPLIES)

    def test_a_complete_reply_resets_the_count(self):
        cut = ("", "length")
        provider = CutOffProvider([cut] * (MAX_CUT_OFF_REPLIES - 1) + [(tool("read_file", path="a.txt"), "stop")]
                                  + [cut] * (MAX_CUT_OFF_REPLIES - 1) + [(final("ok"), "stop")], max_tokens=None)
        self.assertEqual(self.agent(provider, max_steps=20).run_structured("hi")["status"], "completed")

    def test_unknown_limit_jumps_to_the_ceiling(self):
        provider = CutOffProvider([("", "length"), (final("ok"), "stop")], max_tokens=None)
        self.agent(provider).run_structured("hi")
        self.assertEqual(provider.limits, [None, MAX_OUTPUT_CEILING])
        self.assertIsNone(provider.max_tokens)

    def test_provider_without_an_output_limit_gets_the_brevity_note(self):
        provider = CutOffProvider([("", "length"), (final("ok"), "stop")])
        del provider.max_tokens  # e.g. a provider class that has no output limit setting
        self.assertEqual(self.agent(provider).run_structured("hi")["status"], "completed")
        self.assertEqual(provider.requests[1][-1]["content"], CUT_OFF_NOTE)


class ReviewCutOffTests(unittest.TestCase):
    def test_cut_off_review_is_retried_with_twice_the_room(self):
        from kido.agent.review import SelfReviewer
        verdict = json.dumps({"verdict": "approve", "issues": [], "pr": {"title": "t"}})
        provider = CutOffProvider([('{"verdict": "appr', "length"), (verdict, "stop")], max_tokens=16384)
        agent = mock.Mock(provider=provider, model_calls=0)
        data = SelfReviewer(agent, "goal")._ask([{"role": "user", "content": "review"}])
        self.assertEqual(data["verdict"], "approve")
        self.assertEqual(provider.limits, [16384, MAX_OUTPUT_CEILING])
        self.assertEqual(provider.max_tokens, 16384)


class FakeStream:
    def __init__(self, lines):
        self.lines, self.status_code = lines, 200

    def raise_for_status(self):
        pass

    def iter_lines(self):
        return iter(self.lines)


def sse(*chunks):
    return [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]


class ProviderReasoningTests(unittest.TestCase):
    def stream(self, provider, lines, method="chat_tools"):
        sent = {}

        @contextmanager
        def fake_stream(verb, url, **kwargs):
            sent.update(kwargs["json"])
            yield FakeStream(lines)

        chunks = []
        with mock.patch("kido.providers.openai_compatible.httpx.stream", fake_stream):
            if method == "chat_tools":
                result = provider.chat_tools([{"role": "user", "content": "x"}], [], stream=True, on_chunk=chunks.append)
            else:
                result = provider.chat([{"role": "user", "content": "x"}], stream=True, on_chunk=chunks.append)
        return result, sent, chunks

    def test_streamed_reasoning_and_finish_reason_are_kept(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m", reasoning_effort="low")
        lines = sse({"choices": [{"delta": {"reasoning": "Think "}}]},
                    {"choices": [{"delta": {"reasoning": "more"}, "finish_reason": "length"}]})
        result, sent, chunks = self.stream(provider, lines)
        self.assertEqual(result, {"content": "", "tool_calls": [], "provider_blocks": {"reasoning": "Think more"}})
        self.assertEqual(sent["reasoning"], {"effort": "low"})
        self.assertEqual(provider.last_finish_reason, "length")
        self.assertEqual(provider.last_reasoning, "Think more")
        self.assertEqual(chunks, ["Think ", "more"])  # reasoning keeps cancellation checks running

    def test_reasoning_content_alias_and_reset_between_requests(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        self.stream(provider, sse({"choices": [{"delta": {"reasoning_content": "hmm"}, "finish_reason": "length"}]}),
                    method="chat")
        self.assertEqual(provider.last_reasoning, "hmm")
        text, sent, _ = self.stream(provider, sse({"choices": [{"delta": {"content": "{}"}, "finish_reason": "stop"}]}),
                                    method="chat")
        self.assertEqual(text, "{}")
        self.assertNotIn("reasoning", sent)  # unset: the model's default applies
        self.assertEqual((provider.last_finish_reason, provider.last_reasoning), ("stop", ""))

    def test_non_streamed_reply(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "length",
                                                   "message": {"content": "", "reasoning": "long thought"}}]}
        with mock.patch("kido.providers.openai_compatible.httpx.post", return_value=response):
            self.assertEqual(provider.chat([{"role": "user", "content": "x"}]), "")
        self.assertEqual((provider.last_finish_reason, provider.last_reasoning), ("length", "long thought"))

    def test_deepseek_reasoning_goes_back_in_its_own_field(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        turn, _, _ = self.stream(provider, sse(
            {"choices": [{"delta": {"reasoning_content": "Read "}}]},
            {"choices": [{"delta": {"reasoning_content": "a.py", "tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]},
                "finish_reason": "tool_calls"}]}))
        self.assertEqual(turn["provider_blocks"], {"reasoning_content": "Read a.py"})
        history = [{"role": "user", "content": "x"},
                   {"role": "assistant", "content": None, "tool_calls": [], "provider_blocks": turn["provider_blocks"]},
                   {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
        sent = provider._payload(history, False)
        self.assertEqual(sent["messages"][1], {"role": "assistant", "content": None, "tool_calls": [],
                                               "reasoning_content": "Read a.py"})
        self.assertNotIn("provider_blocks", sent["messages"][1])
        self.assertIn("provider_blocks", history[1])  # the engine's history is not changed

    def test_openrouter_reasoning_details_are_merged_and_sent_back(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        turn, _, _ = self.stream(provider, sse(
            {"choices": [{"delta": {"reasoning": "Plan", "reasoning_details": [
                {"type": "reasoning.text", "text": "Plan", "index": 0, "signature": None}]}}]},
            {"choices": [{"delta": {"reasoning": " it", "reasoning_details": [
                {"type": "reasoning.text", "text": " it", "index": 0, "signature": "sig"}]}}]},
            {"choices": [{"delta": {"reasoning_details": [
                {"type": "reasoning.encrypted", "data": "xyz", "index": 1}]}, "finish_reason": "stop"}]}))
        self.assertEqual(turn["provider_blocks"], {"reasoning": "Plan it", "reasoning_details": [
            {"type": "reasoning.text", "text": "Plan it", "index": 0, "signature": "sig"},
            {"type": "reasoning.encrypted", "data": "xyz", "index": 1}]})

    def test_other_providers_blocks_are_not_sent(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        sent = provider._payload([{"role": "assistant", "content": "a", "provider_blocks": [{"type": "thinking"}]}], False)
        self.assertEqual(sent["messages"], [{"role": "assistant", "content": "a"}])

    def test_a_server_that_rejects_replayed_reasoning_gets_requests_without_it(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        history = [{"role": "user", "content": "x"},
                   {"role": "assistant", "content": "{}", "provider_blocks": {"reasoning_content": "r"}},
                   {"role": "user", "content": "y"}]
        rejected = mock.Mock(status_code=400, text="Unknown field reasoning_content")
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}]}
        sent = []
        def post(url, json, **kwargs):
            sent.append(json["messages"][1])
            return rejected if len(sent) == 1 else ok
        with mock.patch("kido.providers.openai_compatible.httpx.post", post):
            self.assertEqual(provider.chat(history), "done")
            self.assertEqual(provider.chat(history), "done")
        self.assertEqual(sent, [{"role": "assistant", "content": "{}", "reasoning_content": "r"},
                                {"role": "assistant", "content": "{}"}, {"role": "assistant", "content": "{}"}])

    def test_engine_keeps_reasoning_with_each_reply(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        (Path(temp.name) / "a.txt").write_text("alpha\n", encoding="utf-8")
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        replies = iter([
            sse({"choices": [{"delta": {"reasoning_content": "look first", "tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}}]},
                "finish_reason": "tool_calls"}]}),
            sse({"choices": [{"delta": {"content": "Nothing to change."}, "finish_reason": "stop"}]})])
        requests = []

        @contextmanager
        def fake_stream(verb, url, **kwargs):
            requests.append(kwargs["json"]["messages"])
            yield FakeStream(next(replies))

        agent = KidoAgent(root=temp.name, provider=provider, tool_calling="native", lookup_client=False)
        with mock.patch("kido.providers.openai_compatible.httpx.stream", fake_stream):
            agent.run_structured("Check a.txt")
        assistant = [m for m in requests[1] if m["role"] == "assistant"]
        self.assertEqual(assistant[-1]["reasoning_content"], "look first")
        self.assertNotIn("provider_blocks", assistant[-1])

    def test_unknown_effort_is_rejected(self):
        with self.assertRaises(ValueError):
            OpenAICompatibleProvider("https://example.test/v1", "m", reasoning_effort="extreme")


class ReasoningConfigTests(unittest.TestCase):
    def test_untrusted_workspace_cannot_raise_reasoning_effort(self):
        from kido.configuration import load_config
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"APPDATA": temp}, clear=False):
            os.environ.pop("KIDO_REASONING_EFFORT", None)
            (Path(temp) / ".kido.toml").write_text('reasoning_effort = "max"\n', encoding="utf-8")
            self.assertIsNone(load_config(temp, trust_workspace=False)["reasoning_effort"])
            self.assertEqual(load_config(temp, trust_workspace=True)["reasoning_effort"], "max")
            with mock.patch.dict(os.environ, {"KIDO_REASONING_EFFORT": "low"}):
                self.assertEqual(load_config(temp, trust_workspace=False)["reasoning_effort"], "low")

    def test_setting_reaches_the_provider(self):
        from kido.configuration import build_provider, load_config
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"APPDATA": temp}, clear=False):
            config = {**load_config(temp), "provider": "openrouter", "model": "m", "reasoning_effort": "none"}
            self.assertEqual(build_provider(config).reasoning_effort, "none")


if __name__ == "__main__":
    unittest.main()


class TrimReasoningTests(unittest.TestCase):
    def history(self, reasoning):
        return [{"role": "system", "content": "s"}, {"role": "user", "content": "task"},
                {"role": "assistant", "content": "a1", "provider_blocks": {"reasoning_content": reasoning}},
                {"role": "user", "content": "observation 1"},
                {"role": "assistant", "content": "a2", "provider_blocks": [{"type": "thinking"}]},
                {"role": "user", "content": "observation 2"},
                {"role": "assistant", "content": "a3", "provider_blocks": {"reasoning_content": "current turn"}},
                {"role": "tool", "content": "result"}]

    def test_earlier_turns_lose_their_reasoning_in_one_batch(self):
        from kido.agent.context import TRIMMED_KEY, trim_reasoning
        small = self.history("short")
        self.assertEqual(trim_reasoning(small, threshold=100), 0)  # not worth breaking the cache yet
        self.assertIn("provider_blocks", small[2])
        messages = self.history("r" * 150)
        self.assertEqual(trim_reasoning(messages, threshold=100), 150)
        self.assertEqual(messages[2][TRIMMED_KEY], {"reasoning_content": "r" * 150})
        self.assertNotIn("provider_blocks", messages[2])
        self.assertEqual(messages[4]["provider_blocks"], [{"type": "thinking"}])  # Claude's: its API drops them
        self.assertEqual(messages[6]["provider_blocks"], {"reasoning_content": "current turn"})  # the live turn

    def test_trimmed_reasoning_is_not_sent_unless_the_server_asks_for_it(self):
        provider = OpenAICompatibleProvider("https://example.test/v1", "m")
        history = [{"role": "user", "content": "x"},
                   {"role": "assistant", "content": "{}", "trimmed_blocks": {"reasoning_content": "old"}},
                   {"role": "user", "content": "y"}]
        rejected = mock.Mock(status_code=400, text="Missing reasoning_content in assistant message")
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}]}
        sent = []
        def post(url, json, **kwargs):
            sent.append(json["messages"][1])
            return rejected if len(sent) == 1 else ok
        with mock.patch("kido.providers.openai_compatible.httpx.post", post):
            self.assertEqual(provider.chat(history), "done")
            self.assertEqual(provider.chat(history), "done")
        self.assertEqual(sent, [{"role": "assistant", "content": "{}"},
                                {"role": "assistant", "content": "{}", "reasoning_content": "old"},
                                {"role": "assistant", "content": "{}", "reasoning_content": "old"}])
        self.assertFalse(provider.trim_reasoning)
        self.assertTrue(provider.replay_reasoning)  # it wanted the reasoning back, not none

    def test_the_engine_trims_for_a_provider_that_allows_it(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        (Path(temp.name) / "a.txt").write_text("alpha\n", encoding="utf-8")

        class Reasoner:
            model, temperature, trim_reasoning = "m", 0.1, True

            def __init__(self):
                self.requests, self.replies = [], iter([tool("read_file", path="a.txt", start=n) for n in (1, 2, 3)]
                                                        + [final("NO_CHANGE: nothing to do")])

            def chat(self, messages, structured=False):
                self.requests.append([dict(m) for m in messages])
                self.last_replay = {"reasoning_content": "x" * 20000}
                return next(self.replies)

        provider = Reasoner()
        agent = KidoAgent(root=temp.name, provider=provider, tool_calling="json", lookup_client=False)
        agent.run_structured("Check a.txt")
        replayed = [sum("provider_blocks" in m for m in r) for r in provider.requests]
        # 20k, then 40k characters of earlier reasoning: past the 30k threshold, so it is set aside at once.
        self.assertEqual(replayed, [0, 1, 0, 1])
        self.assertEqual(agent.usage["reasoning_trimmed_chars"], 40000)
