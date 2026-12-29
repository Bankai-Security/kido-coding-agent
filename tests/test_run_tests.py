import json
import sys
import tempfile
import unittest
from pathlib import Path

from kido.agent.engine import KidoAgent
from kido.agent.workflow import CommandRunner
from kido.tools.testing import RunTestsTool, resolve_test_command, skipping_argument
from kido.tools.workspace import Workspace


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append(list(messages))
        return next(self.responses)


def tool_call(tool, arguments=None):
    return json.dumps({"action": "tool", "tool": tool, "arguments": arguments or {}})


FINAL = json.dumps({"action": "final", "answer": "done"})


class RunTestsToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = Workspace(self.root)
        self.approved = []

    def tearDown(self):
        self.temp.cleanup()

    def tool(self, command, approve=True):
        def prompt(argv):
            self.approved.append(argv)
            return approve
        return RunTestsTool(CommandRunner(self.workspace, prompt, timeout=30), lambda: command)

    def test_passing_and_failing_runs(self):
        passed = self.tool([sys.executable, "-c", "print('4 passed')"]).execute()
        self.assertEqual(passed["status"], "passed")
        self.assertIn("4 passed", passed["output"])
        failed = self.tool([sys.executable, "-c", "import sys; print('boom'); sys.exit(1)"]).execute()
        self.assertEqual(failed["status"], "tests_failed")
        self.assertEqual(failed["returncode"], 1)
        self.assertIn("boom", failed["output"])

    def test_args_are_appended_and_shown_to_the_approver(self):
        result = self.tool([sys.executable, "-c", "import sys; print(sys.argv[1:])"]).execute(args=["tests/test_a.py"])
        self.assertIn("tests/test_a.py", result["output"])
        self.assertEqual(self.approved[-1][-1], "tests/test_a.py")

    def test_declined_run_is_not_a_pass(self):
        result = self.tool([sys.executable, "-c", "print('x')"], approve=False).execute()
        self.assertEqual(result["status"], "rejected")
        self.assertIn("declined", result["error"])

    def test_skipping_arguments_are_refused_before_approval(self):
        tool = self.tool([sys.executable, "-c", "print('x')"])
        for args in (["-DskipTests"], ["-Dmaven.test.skip=true"], ["--collect-only"], ["-x", "test"], ["-run", "^$"]):
            with self.assertRaises(ValueError, msg=args):
                tool.execute(args=args)
        self.assertEqual(self.approved, [])
        # Ordinary narrowing arguments that merely resemble skip flags are fine.
        self.assertIsNone(skipping_argument(["--color=yes", "-x", "tests/test_a.py", "-k", "list"]))

    def test_missing_command_and_executable(self):
        self.assertIn("validation_commands", self.tool(None).execute()["error"])
        missing = self.tool(["kido-no-such-test-runner"]).execute()
        self.assertEqual(missing["status"], "failed")
        self.assertIn("not found", missing["error"])
        self.assertEqual(self.approved, [])

    def test_timeout_is_reported_as_failure(self):
        tool = RunTestsTool(CommandRunner(self.workspace, lambda argv: True, timeout=0.2),
                            lambda: [sys.executable, "-c", "import time; time.sleep(5)"])
        result = tool.execute()
        self.assertEqual(result["status"], "failed")
        self.assertIn("timed out", result["error"])

    def test_resolve_test_command(self):
        self.assertEqual(resolve_test_command(["pytest -q tests"], ["npm", "test"]), ["pytest", "-q", "tests"])
        self.assertEqual(resolve_test_command([["mvn", "test"]], None), ["mvn", "test"])
        self.assertEqual(resolve_test_command([], ["go", "test", "./..."]), ["go", "test", "./..."])
        self.assertIsNone(resolve_test_command([], None))
        with self.assertRaises(ValueError):
            resolve_test_command([42], None)


class AgentRunTestsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        command = json.dumps([sys.executable, "-c", "print('3 passed')"])
        (self.root / ".kido.toml").write_text(f"validation_commands = [{command}]\nlookups = false\n", encoding="utf-8")
        self.approved = []

    def tearDown(self):
        self.temp.cleanup()

    def agent(self, responses, mode="agent", command_prompt=True):
        prompt = (lambda argv: self.approved.append(argv) or True) if command_prompt else None
        agent = KidoAgent(root=self.root, provider=ScriptedProvider(responses), mode=mode, command_prompt=prompt,
                          lookup_client=False)
        self.addCleanup(agent.close)
        return agent

    def test_agent_runs_tests_with_approval(self):
        agent = self.agent([tool_call("run_tests"), FINAL])
        self.assertIn("run_tests", agent.build_system_prompt())
        self.assertEqual(agent.run("check the tests"), "done")
        self.assertEqual(len(self.approved), 1)
        observation = agent.provider.requests[-1][-1]["content"]
        self.assertIn("passed", observation)
        self.assertIn("3 passed", observation)

    def test_tool_is_absent_without_an_approver(self):
        agent = self.agent([FINAL], command_prompt=False)
        self.assertNotIn("run_tests", agent.registry.tools)

    def test_read_only_modes_cannot_run_tests(self):
        agent = self.agent([tool_call("run_tests"), FINAL], mode="explore")
        agent.run("check the tests")
        self.assertEqual(self.approved, [])
        self.assertIn("cannot run commands", agent.provider.requests[-1][-1]["content"])

    def test_configured_timeout_reaches_the_runner(self):
        with (self.root / ".kido.toml").open("a", encoding="utf-8") as stream:
            stream.write("command_timeout = 42\n")
        self.assertEqual(self.agent([FINAL]).registry.command_runner.timeout, 42)


if __name__ == "__main__":
    unittest.main()
