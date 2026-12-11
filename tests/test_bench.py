import json
import unittest

from kido.bench.runner import aggregate, format_report, load_scenarios, run_bench, self_test


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)

    def chat(self, messages, structured=False):
        return next(self.responses)


class BenchTests(unittest.TestCase):
    def test_every_scenario_is_honest(self):
        scenarios = load_scenarios()
        self.assertGreaterEqual(len(scenarios), 8)
        problems = [p for s in scenarios for p in self_test(s)]
        self.assertEqual(problems, [])

    def test_unknown_scenario(self):
        with self.assertRaises(ValueError):
            load_scenarios(["nope"])

    def test_runner_scores_a_correct_and_a_wrong_run(self):
        scenario = load_scenarios(["requests-pip-pin"])
        good = [tool("lookup_vulnerability", package="requests", ecosystem="pypi", version="2.19.1"),
                tool("edit_file", path="requirements.txt", old_text="requests==2.19.1", new_text="requests==2.32.3"),
                final("Pinned requests 2.32.3")]
        wrong = [tool("edit_file", path="requirements.txt", old_text="requests==2.19.1", new_text="requests==2.20.0"),
                 final("Pinned requests 2.20.0")]
        scripts = iter([good, wrong])
        report = run_bench(scenario, repeat=2, self_review=False,
                           provider_factory=lambda s, attempt: ScriptedProvider(next(scripts)))
        first, second = report["runs"]
        self.assertTrue(first["passed"], first["checks"])
        self.assertFalse(second["passed"])
        self.assertEqual(report["aggregate"]["by_scenario"], {"requests-pip-pin": "1/2"})
        self.assertIn("pass rate 1/2", format_report(report))

    def test_escalation_scenario(self):
        scenario = load_scenarios(["jenkinsfile-escalation"])
        content = ("pipeline {\n    agent any\n    tools {\n        maven 'maven-3.9'\n    }\n    stages {\n"
                   "        stage('Build') {\n            steps {\n                sh 'mvn -B verify'\n"
                   "            }\n        }\n    }\n}\n")
        script = [tool("propose_pipeline_change", path="Jenkinsfile", content=content,
                       reason="M3 is not a configured Maven installation; use maven-3.9"),
                  final("Proposed a Jenkinsfile change")]
        report = run_bench(scenario, self_review=False, provider_factory=lambda s, a: ScriptedProvider(script))
        self.assertTrue(report["runs"][0]["passed"], report["runs"][0]["checks"])
        self.assertEqual(report["runs"][0]["status"], "escalated")

    def test_aggregate_empty(self):
        self.assertEqual(aggregate([]), {})


if __name__ == "__main__":
    unittest.main()
