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


class TestAgent(unittest.TestCase):

    def setUp(self):

        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

        (self.root / "main.py").write_text(
            "print('Hello World')",
            encoding="utf-8"
        )

    def tearDown(self):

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

        provider = MockProvider([
            json.dumps({
                "action": "tool",
                "tool": "list_directory",
                "arguments": {}
            })
        ] * MAX_AGENT_STEPS)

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