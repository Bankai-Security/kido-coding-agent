"""Retrying model requests that fail for a passing reason: rate limits, overload, dropped connections."""

import email.utils
import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import httpx

from kido.providers.base import ProviderUnavailable, StreamCancelled
from kido.providers.openai_compatible import OpenAICompatibleProvider
from kido.providers.retry import server_wait

URL = "https://example.test/v1/chat/completions"
FINAL = {"choices": [{"finish_reason": "stop", "message": {"content": "{\"action\": \"final\", \"answer\": \"ok\"}"}}],
         "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


def reply(status=200, body=None, headers=None):
    return httpx.Response(status, json=body if body is not None else {"error": {"message": "nope"}},
                          headers=headers or {}, request=httpx.Request("POST", URL))


def streamed(*chunks):
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, content=text.encode(), request=httpx.Request("POST", URL))


class Script:
    """Answers each request with the next item: an httpx.Response, or an exception to raise."""

    def __init__(self, *items):
        self.items, self.calls = list(items), 0

    def next(self):
        self.calls += 1
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, *args, **kwargs):
        return self.next()

    @contextmanager
    def stream(self, *args, **kwargs):
        yield self.next()


def provider(**options):
    made = OpenAICompatibleProvider("https://example.test/v1", "m", **options)
    made.slept = []
    made.sleep = made.slept.append
    return made


class RetryTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("kido.providers.retry.random.uniform", return_value=1.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_chat(self, made, script, stream=False):
        with mock.patch("kido.providers.openai_compatible.httpx.post", script.post), \
                mock.patch("kido.providers.openai_compatible.httpx.stream", script.stream):
            return made.chat([{"role": "user", "content": "x"}], stream=stream)

    def test_rate_limit_waits_as_long_as_the_server_asks(self):
        made, script = provider(), Script(reply(429, headers={"retry-after": "3"}), reply(body=FINAL))
        self.assertIn("final", self.run_chat(made, script))
        self.assertEqual(sum(made.slept), 3)
        self.assertEqual((script.calls, made.last_retries), (2, 1))
        self.assertEqual(made.last_usage["prompt_tokens"], 3)

    def test_overload_backs_off_exponentially(self):
        made = provider()
        script = Script(reply(502), reply(503), httpx.ConnectError("refused"), reply(body=FINAL))
        events = []
        made.on_retry = events.append
        self.run_chat(made, script)
        self.assertEqual([e["wait"] for e in events], [2.0, 4.0, 8.0])
        self.assertEqual([e["reason"] for e in events], ["HTTP 502", "HTTP 503", "ConnectError"])
        self.assertEqual(sum(made.slept), 14)

    def test_streamed_request_is_retried_from_the_start(self):
        made = provider()
        script = Script(reply(429), streamed({"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}))
        self.assertEqual(self.run_chat(made, script, stream=True), "hi")
        self.assertEqual(made.last_finish_reason, "stop")

    def test_dropped_stream_is_retried(self):
        made = provider()
        script = Script(httpx.ReadTimeout("slow"), streamed({"choices": [{"delta": {"content": "ok"}}]}))
        self.assertEqual(self.run_chat(made, script, stream=True), "ok")

    def test_native_tool_requests_are_retried(self):
        made = provider()
        script = Script(reply(429, headers={"retry-after": "1"}),
                        streamed({"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}))
        with mock.patch("kido.providers.openai_compatible.httpx.stream", script.stream):
            turn = made.chat_tools([{"role": "user", "content": "x"}], [], stream=True)
        self.assertEqual(turn["content"], "done")

    def test_errors_that_would_repeat_are_not_retried(self):
        for status in (400, 401, 402, 403, 404):
            made, script = provider(), Script(reply(status))
            with self.assertRaises(httpx.HTTPStatusError):
                self.run_chat(made, script)
            self.assertEqual((script.calls, made.slept), (1, []))

    def test_gives_up_after_max_retries(self):
        made, script = provider(max_retries=2), Script(reply(500), reply(500), reply(500), reply(body=FINAL))
        with self.assertRaises(ProviderUnavailable) as caught:
            self.run_chat(made, script)
        self.assertIn("HTTP 500 after 2 retries", str(caught.exception))
        self.assertEqual(script.calls, 3)
        self.assertIsInstance(caught.exception, httpx.HTTPError)  # the CLI's model-error handler catches it

    def test_a_long_requested_wait_ends_the_request_at_once(self):
        reset_ms = str(int((time.time() + 3 * 3600) * 1000))  # a daily free-tier quota, say
        made, script = provider(), Script(reply(429, headers={"x-ratelimit-reset": reset_ms}), reply(body=FINAL))
        with self.assertRaises(ProviderUnavailable) as caught:
            self.run_chat(made, script)
        self.assertIn("asked to wait 3.0 h", str(caught.exception))
        self.assertEqual((script.calls, made.slept), (1, []))

    def test_no_retries_when_disabled(self):
        made, script = provider(max_retries=0), Script(reply(429), reply(body=FINAL))
        with self.assertRaises(ProviderUnavailable):
            self.run_chat(made, script)
        self.assertEqual(script.calls, 1)

    def test_cancel_stops_the_wait(self):
        made, script = provider(), Script(reply(429, headers={"retry-after": "30"}), reply(body=FINAL))
        made.should_stop = lambda: len(made.slept) >= 2
        with self.assertRaises(StreamCancelled):
            self.run_chat(made, script)
        self.assertEqual(sum(made.slept), 1.0)  # two half-second slices, not thirty seconds
        self.assertEqual(script.calls, 1)

    def test_server_wait_formats(self):
        now = 1_800_000_000.0
        self.assertEqual(server_wait(reply(429, headers={"retry-after": "7"}), now), 7)
        date = "Fri, 15 Jan 2027 08:00:10 GMT"
        at = email.utils.parsedate_to_datetime(date).timestamp()
        self.assertEqual(server_wait(reply(429, headers={"retry-after": date}), at - 10), 10)
        self.assertEqual(server_wait(reply(429, headers={"x-ratelimit-reset": str(int((now + 42) * 1000))}), now), 42)
        self.assertEqual(server_wait(reply(429, headers={"x-ratelimit-reset": "5"}), now), 5)
        self.assertIsNone(server_wait(reply(429), now))


class AgentRetryTests(unittest.TestCase):
    def test_retries_are_events_and_counted_and_cancel_reaches_the_wait(self):
        from kido.agent.engine import KidoAgent
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("kido.providers.retry.random.uniform", return_value=1.0):
            made = provider()
            script = Script(reply(429, headers={"retry-after": "2"}),
                            streamed({"choices": [{"delta": {"content": "Nothing to change."},
                                                   "finish_reason": "stop"}]}))
            agent = KidoAgent(root=temp, provider=made, tool_calling="native", lookup_client=False)
            events = []
            with mock.patch("kido.providers.openai_compatible.httpx.stream", script.stream):
                outcome = agent.run_structured("hi", callback=lambda e, d: events.append((e, d)))
            agent.close(purge=True)
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual([d for e, d in events if e == "retry"],
                         [{"attempt": 1, "of": 5, "reason": "HTTP 429", "wait": 2.0}])
        self.assertEqual(agent.usage_report()["retries"], 1)
        self.assertIsNone(made.on_retry)  # the run's hooks are removed when it ends
        self.assertIsNone(made.should_stop)

    def test_cancelled_run_stops_waiting(self):
        from kido.agent.engine import KidoAgent
        with tempfile.TemporaryDirectory() as temp:
            made = provider()
            script = Script(reply(429, headers={"retry-after": "60"}))
            agent = KidoAgent(root=temp, provider=made, tool_calling="native", lookup_client=False)
            made.sleep = lambda seconds: agent.cancel_event.set()
            with mock.patch("kido.providers.openai_compatible.httpx.stream", script.stream):
                outcome = agent.run_structured("hi", clear_cancel=True)
            agent.close(purge=True)
        self.assertEqual(outcome["status"], "cancelled")


class ErrorStepsTests(unittest.TestCase):
    def test_run_that_errors_keeps_its_step_count(self):
        from kido.api import run_task

        class Failing:
            last_usage = None

            def __init__(self):
                self.calls = 0

            def chat(self, messages, structured=False):
                self.calls += 1
                if self.calls == 3:
                    raise ProviderUnavailable("HTTP 429 after 5 retries over 62 s")
                return json.dumps({"action": "tool", "tool": "list_directory", "arguments": {"path": f"d{self.calls}"}})

        with tempfile.TemporaryDirectory() as temp:
            for name in ("d1", "d2"):
                (Path(temp) / name).mkdir()
            result = run_task(temp, "look around", provider=Failing(), lookup_client=False, tool_calling="json")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.steps, 3)
        self.assertIn("ProviderUnavailable: HTTP 429", result.summary)


class RetryConfigTests(unittest.TestCase):
    def test_settings_reach_the_provider_and_untrusted_workspaces_cannot_change_them(self):
        from kido.configuration import build_provider, load_config
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"APPDATA": temp}, clear=False):
            (Path(temp) / ".kido.toml").write_text("max_retries = 99\nmax_retry_wait = 86400\n", encoding="utf-8")
            untrusted = load_config(temp, trust_workspace=False)
            self.assertEqual((untrusted["max_retries"], untrusted["max_retry_wait"]), (5, 120))
            config = {**load_config(temp, trust_workspace=True), "provider": "openrouter", "model": "m"}
            made = build_provider(config)
            self.assertEqual((made.max_retries, made.max_retry_wait), (99, 86400.0))


if __name__ == "__main__":
    unittest.main()
