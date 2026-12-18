import json
import unittest
import tempfile

from pathlib import Path

from kido.agent.engine import KidoAgent
from kido.agent.protocol import AgentProtocol, ProtocolError


class MockProvider:

    def __init__(self, responses):

        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):

        self.requests.append(
            list(messages)
        )

        return next(self.responses)


class StreamingMockProvider(MockProvider):
    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        response=next(self.responses)
        if stream and on_chunk:
            for part in (response[:5],response[5:]): on_chunk(part)
        return response


class TestAgent(unittest.TestCase):

    def setUp(self):

        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

        (self.root / "main.py").write_text(
            "print('Hello World')",
            encoding="utf-8"
        )

    def tearDown(self):
        if hasattr(self, "agent"):
            self.agent.close()
        self.temp.cleanup()

    def test_direct_answer(self):

        provider = MockProvider([
            json.dumps({
                "action": "final",
                "answer": "Hello!"
            })
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        result = agent.run("Hello")

        self.assertEqual(result, "Hello!")

    def test_streaming_buffers_before_parsing(self):
        provider=StreamingMockProvider([json.dumps({"action":"final","answer":"done"})])
        agent=KidoAgent(root=self.root,provider=provider)
        chunks=[]
        self.assertEqual(agent.run("go",callback=lambda e,d: chunks.append(d) if e=="model_chunk" else None),"done")
        self.assertEqual(len(chunks),2)
        agent.close()

    def test_cancel_aborts_stream_before_action_execution(self):
        action=json.dumps({"action":"tool","tool":"create_file","arguments":{"path":"streamed.py","content":"must-not-run"}})
        provider=StreamingMockProvider([action])
        agent=KidoAgent(root=self.root,provider=provider)
        def cancel_on_first_chunk(event,data):
            if event=="model_chunk": agent.cancel_event.set()
        self.assertEqual(agent.run("create",callback=cancel_on_first_chunk),"Workflow cancelled.")
        self.assertFalse((self.root/"streamed.py").exists())
        agent.close()

    def test_explore_mode_cannot_modify(self):
        provider=MockProvider([json.dumps({"action":"tool","tool":"create_file","arguments":{"path":"x.py","content":"x"}}),json.dumps({"action":"final","answer":"denied"})])
        agent=KidoAgent(root=self.root,provider=provider,mode="explore")
        agent.run("create file")
        self.assertFalse((self.root/"x.py").exists())
        self.assertIn("cannot modify",provider.requests[1][-1]["content"])
        agent.close()

    def test_tool_execution(self):

        provider = MockProvider([
            json.dumps({
                "action": "tool",
                "tool": "read_file",
                "arguments": {
                    "path": "main.py"
                }
            }),
            json.dumps({
                "action": "final",
                "answer": "The file prints Hello World."
            })
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        result = agent.run("Read main.py")

        self.assertEqual(
            result,
            "The file prints Hello World."
        )

        observation = provider.requests[1][-1]["content"]

        self.assertIn(
            "Hello World",
            observation
        )

    def test_invalid_json(self):

        with self.assertRaises(ProtocolError):

            AgentProtocol.parse("Invalid response")

    def test_invalid_action(self):

        with self.assertRaises(ProtocolError):

            AgentProtocol.parse(
                '{"action": "invalid"}'
            )

    def test_tool_named_in_action_is_accepted_for_registered_tools(self):

        decision = AgentProtocol.parse('{"action": "search_code", "query": "latex", "glob": "*.py"}',
                                       tool_names={"search_code"})
        self.assertEqual(decision, {"action": "tool", "tool": "search_code",
                                    "arguments": {"query": "latex", "glob": "*.py"}})
        with self.assertRaises(ProtocolError):
            AgentProtocol.parse('{"action": "search_code", "query": "x"}')  # No registry: not guessed.
        with self.assertRaises(ProtocolError):
            AgentProtocol.parse('{"action": "rm_rf"}', tool_names={"search_code"})
        self.assertEqual(AgentProtocol.parse('{"action": "finish", "answer": "ok"}')["action"], "final")

    def test_protocol_recovery(self):

        provider = MockProvider([
            "Invalid response",
            json.dumps({
                "action": "final",
                "answer": "Recovered successfully."
            })
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        result = agent.run("Hello")

        self.assertEqual(
            result,
            "Recovered successfully."
        )

    def test_duplicate_tool_call(self):

        call = json.dumps({
            "action": "tool",
            "tool": "read_file",
            "arguments": {
                "path": "main.py"
            }
        })

        provider = MockProvider([
            call,
            call,
            json.dumps({
                "action": "final",
                "answer": "Completed."
            })
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        agent.run("Read main.py")

        observation = provider.requests[2][-1]["content"]

        self.assertIn(
            "already executed",
            observation
        )

    def test_step_limit(self):

        from kido.config import MAX_AGENT_STEPS

        # Distinct calls: identical repeats are stopped earlier (see test_agent_recovery.RepeatLoopTests).
        provider = MockProvider([
            json.dumps({
                "action": "tool",
                "tool": "search_code",
                "arguments": {"query": f"term{step}"}
            })
            for step in range(MAX_AGENT_STEPS)
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        result = agent.run("Explore endlessly")

        self.assertIn(
            "Maximum agent steps",
            result
        )

    def test_clear_history(self):

        provider = MockProvider([
            json.dumps({
                "action": "final",
                "answer": "Hello!"
            })
        ])

        agent = KidoAgent(
            root=self.root,
            provider=provider
        )

        agent.run("Hello")

        self.assertTrue(agent.history)

        agent.reset()

        self.assertEqual(agent.history, [])


if __name__ == "__main__":
    unittest.main()
