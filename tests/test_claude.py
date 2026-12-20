"""The Claude provider: request shape, caching, thinking blocks across history edits, errors and retries."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import anthropic
    import httpx2
    from anthropic.types.beta import BetaMessage
except ImportError:  # the `anthropic` extra is optional
    anthropic = None

from kido.providers.base import ProviderUnavailable

if anthropic is not None:
    from kido.providers.claude import AnthropicProvider, ModelRefused, _to_anthropic

URL = "https://api.anthropic.com/v1/messages"


def message(content, stop="end_turn", **usage):
    return BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": content,
        "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 0, **usage}})


THINK = {"type": "thinking", "thinking": "", "signature": "sig-1"}


def tool_use(name="read_file", arguments=None, call_id="toolu_1"):
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments or {"path": "a.py"}}


class Stream:
    def __init__(self, final, events=()):
        self.final, self.events = final, list(events)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.final


class FakeClient:
    """Answers each stream request with the next item: a BetaMessage, a Stream, or an exception to raise."""

    def __init__(self, *items):
        self.items, self.requests = list(items), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def stream(self, **params):
        self.requests.append(json.loads(json.dumps(params)))
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, Stream) else Stream(item)


def api_error(cls, status, text="nope", headers=None):
    response = httpx2.Response(status, headers=headers or {}, request=httpx2.Request("POST", URL))
    return cls(text, response=response, body=None)


def provider(*items, **options):
    made = AnthropicProvider(client=FakeClient(*items), **options)
    made.slept = []
    made.sleep = made.slept.append
    return made


TOOLS = [{"type": "function", "function": {"name": "read_file", "description": "Read a file",
                                           "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


@unittest.skipIf(anthropic is None, "the anthropic extra is not installed")
class RequestTests(unittest.TestCase):
    def test_request_shape_caching_and_reply(self):
        made = provider(message([THINK, {"type": "text", "text": "Reading."}, tool_use()], stop="tool_use",
                                cache_read_input_tokens=800, cache_creation_input_tokens=200),
                        reasoning_effort="high")
        turn = made.chat_tools([{"role": "system", "content": "You are Kido."},
                                {"role": "user", "content": "fix it"}], TOOLS, stream=True)
        request = made.client.requests[0]
        self.assertEqual(request["model"], "claude-opus-5-5")
        self.assertNotIn("temperature", request)
        self.assertGreaterEqual(request["max_tokens"], 64000)
        self.assertEqual(request["cache_control"], {"type": "ephemeral"})
        self.assertEqual(request["system"], [{"type": "text", "text": "You are Kido.",
                                              "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(request["tools"][0]["input_schema"]["properties"], {"path": {"type": "string"}})
        self.assertEqual(request["output_config"], {"effort": "high"})
        self.assertEqual(request["fallbacks"], "default")
        self.assertEqual(turn["content"], "Reading.")
        self.assertEqual(turn["tool_calls"], [{"id": "toolu_1", "name": "read_file", "arguments": '{"path": "a.py"}'}])
        self.assertEqual(turn["provider_blocks"][0], THINK)
        self.assertEqual(made.last_finish_reason, "tool_calls")
        self.assertEqual(made.last_usage, {"prompt_tokens": 1010, "completion_tokens": 5,
                                           "cache_read_tokens": 800, "cache_write_tokens": 200})

    def test_no_fallback_or_effort_where_not_supported(self):
        made = provider(message([{"type": "text", "text": "ok"}]), model="claude-haiku-5-5")
        self.assertEqual(made.chat([{"role": "user", "content": "hi"}]), "ok")
        request = made.client.requests[0]
        self.assertNotIn("fallbacks", request)
        self.assertNotIn("output_config", request)
        with self.assertRaises(ValueError):
            AnthropicProvider(reasoning_effort="minimal")

    def test_conversion_merges_tool_results_and_keeps_blocks(self):
        _, converted = _to_anthropic([
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "provider_blocks": [THINK, tool_use(), tool_use(call_id="toolu_2")],
             "tool_calls": []},
            {"role": "tool", "tool_call_id": "toolu_1", "content": "file body"},
            {"role": "tool", "tool_call_id": "toolu_2", "content": '{"success":false,"error":"missing"}'},
            {"role": "user", "content": "Your previous reply hit the output limit"},
            {"role": "assistant", "content": "plain", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "b"}'}}]},
        ])
        self.assertEqual([m["role"] for m in converted], ["user", "assistant", "user", "assistant"])
        self.assertEqual(converted[1]["content"][0], THINK)
        results = converted[2]["content"]
        self.assertEqual([b["type"] for b in results], ["tool_result", "tool_result", "text"])
        self.assertTrue(results[1]["is_error"])
        self.assertNotIn("is_error", results[0])
        self.assertEqual(converted[3]["content"][1]["input"], {"path": "b"})

    def test_cut_off_and_refusal(self):
        made = provider(message([tool_use()], stop="max_tokens"),
                        message([{"type": "text", "text": ""}], stop="refusal"))
        made.chat_tools([{"role": "user", "content": "x"}], TOOLS)
        self.assertEqual(made.last_finish_reason, "length")
        with self.assertRaises(ModelRefused):
            made.chat_tools([{"role": "user", "content": "x"}], TOOLS)

    def test_streamed_text_reaches_the_callback_and_cancel_stops_it(self):
        events = [SimpleNamespace(type="text", text="Hel"), SimpleNamespace(type="input_json", partial_json='{"p'),
                  SimpleNamespace(type="content_block_stop")]
        chunks = []
        made = provider(Stream(message([{"type": "text", "text": "Hel"}]), events))
        made.chat([{"role": "user", "content": "x"}], on_chunk=chunks.append)
        self.assertEqual(chunks, ["Hel", '{"p'])
        stopped = provider(Stream(message([{"type": "text", "text": "x"}]), events))
        stopped.should_stop = lambda: True
        from kido.providers.base import StreamCancelled
        with self.assertRaises(StreamCancelled):
            stopped.chat([{"role": "user", "content": "x"}])


@unittest.skipIf(anthropic is None, "the anthropic extra is not installed")
class ThinkingBlockTests(unittest.TestCase):
    """Thinking blocks are bound to the conversation before them; history compaction edits it."""

    def history(self, first_result="file body"):
        return [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"},
                {"role": "assistant", "content": "", "tool_calls": [],
                 "provider_blocks": [{**THINK, "signature": "early"}, tool_use()]},
                {"role": "tool", "tool_call_id": "toolu_1", "content": first_result},
                {"role": "assistant", "content": "", "tool_calls": [],
                 "provider_blocks": [{**THINK, "signature": "late"}, tool_use(call_id="toolu_2")]},
                {"role": "tool", "tool_call_id": "toolu_2", "content": "second body"}]

    @staticmethod
    def signatures(request):
        return [b["signature"] for m in request["messages"] for b in m["content"] if b["type"] == "thinking"]

    def test_append_only_history_keeps_every_block(self):
        reply = message([{"type": "text", "text": "done"}])
        made = provider(reply, reply)
        made.chat_tools(self.history()[:4], TOOLS)
        made.chat_tools(self.history(), TOOLS)
        self.assertEqual(self.signatures(made.client.requests[1]), ["early", "late"])

    def test_blocks_after_a_compacted_message_are_dropped_for_good(self):
        reply = message([{"type": "text", "text": "done"}])
        made = provider(reply, reply, reply)
        made.chat_tools(self.history(), TOOLS)
        compacted = self.history(first_result="[earlier output elided]: read_file(a.py) ok")
        made.chat_tools(compacted, TOOLS)
        self.assertEqual(self.signatures(made.client.requests[1]), ["early"])
        # The next, append-only request does not bring the invalidated block back.
        made.chat_tools(compacted + [{"role": "user", "content": "go on"}], TOOLS)
        self.assertEqual(self.signatures(made.client.requests[2]), ["early"])

    def test_a_rejected_block_is_dropped_and_the_request_retried_once(self):
        rejected = api_error(anthropic.BadRequestError, 400, "messages.2.content.0: Invalid `signature` in `thinking` "
                                                             "block. The block is bound to a different conversation.")
        made = provider(rejected, message([{"type": "text", "text": "ok"}]))
        self.assertEqual(made.chat_tools(self.history(), TOOLS)["content"], "ok")
        self.assertEqual(self.signatures(made.client.requests[1]), [])


@unittest.skipIf(anthropic is None, "the anthropic extra is not installed")
class ErrorTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("kido.providers.retry.random.uniform", return_value=1.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rate_limit_and_overload_are_retried_with_events(self):
        events = []
        made = provider(api_error(anthropic.RateLimitError, 429, headers={"retry-after": "3"}),
                        api_error(anthropic.InternalServerError, 529, "Overloaded"),
                        anthropic.APIConnectionError(request=httpx2.Request("POST", URL)),
                        message([{"type": "text", "text": "ok"}]))
        made.on_retry = events.append
        self.assertEqual(made.chat([{"role": "user", "content": "x"}]), "ok")
        self.assertEqual(sum(made.slept), 3 + 4 + 8)  # asked wait, then backoff 2 s doubled
        self.assertEqual([e["reason"] for e in events], ["HTTP 429", "HTTP 529", "TransportError"])

    def test_errors_that_would_repeat_are_not_retried(self):
        made = provider(api_error(anthropic.AuthenticationError, 401, "bad key"))
        with self.assertRaises(Exception) as caught:
            made.chat([{"role": "user", "content": "x"}])
        self.assertIn("401", str(caught.exception))
        self.assertEqual(made.slept, [])

    def test_retries_run_out(self):
        made = provider(*[api_error(anthropic.InternalServerError, 529, "Overloaded")] * 2, max_retries=1)
        with self.assertRaises(ProviderUnavailable):
            made.chat([{"role": "user", "content": "x"}])


@unittest.skipIf(anthropic is None, "the anthropic extra is not installed")
class AgentAndConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "a.py").write_text("print('hi')\n", encoding="utf-8")
        (self.root / ".kido.toml").write_text("lookups = false\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_agent_round_trip_sends_thinking_back_and_counts_cache_tokens(self):
        from kido.agent.engine import KidoAgent
        made = provider(message([THINK, tool_use()], stop="tool_use", cache_creation_input_tokens=50),
                        message([{"type": "text", "text": "All done."}], cache_read_input_tokens=40))
        agent = KidoAgent(root=self.root, provider=made, lookup_client=False)
        self.addCleanup(agent.close)
        self.assertTrue(agent.native)
        self.assertEqual(agent.run("read a.py"), "All done.")
        second = made.client.requests[1]["messages"]
        self.assertEqual(second[1]["content"][0], THINK)
        self.assertEqual(second[2]["content"][0]["type"], "tool_result")
        self.assertIn("print('hi')", second[2]["content"][0]["content"])
        self.assertEqual(agent.usage["cache_read_tokens"], 40)
        self.assertEqual(agent.usage["cache_write_tokens"], 50)

    def test_configuration(self):
        from kido.configuration import build_provider, check_service_config, load_config
        # Keep the user's own global config and KIDO_* variables out of the test.
        isolated = {key: value for key, value in os.environ.items()
                    if not key.startswith(("KIDO_", "ANTHROPIC_"))}
        isolated.update(APPDATA=str(self.root / "appdata"), KIDO_PROVIDER="anthropic")
        with mock.patch.dict(os.environ, {**isolated, "ANTHROPIC_API_KEY": "sk-test"}, clear=True):
            config = load_config(self.root)
            self.assertEqual(config["model"], "claude-opus-5-5")
            self.assertIsNone(config["endpoint"])
            self.assertEqual(check_service_config(config), [])
            built = build_provider(config)
        self.assertIsInstance(built, AnthropicProvider)
        self.assertTrue(built.native_default)
        with mock.patch.dict(os.environ, isolated, clear=True):
            self.assertTrue(any("KIDO_API_KEY" in p for p in check_service_config(load_config(self.root))))


if __name__ == "__main__":
    unittest.main()
