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

    def test_report_keeps_each_runs_changes_and_full_summary(self):
        scenario = load_scenarios(["requests-pip-pin"])
        summary = "Pinned requests 2.32.3. " + "Details. " * 60  # longer than the old 300-character cut
        script = [tool("edit_file", path="requirements.txt", old_text="requests==2.19.1", new_text="requests==2.32.3"),
                  final(summary)]
        run = run_bench(scenario, self_review=False, provider_factory=lambda s, a: ScriptedProvider(script))["runs"][0]
        self.assertEqual(run["summary"], summary)
        self.assertEqual([(c["path"], c["op"]) for c in run["changes"]], [("requirements.txt", "modify")])
        self.assertIn("+requests==2.32.3", run["changes"][0]["diff"])
        self.assertIn("-requests==2.19.1", run["changes"][0]["diff"])
        self.assertEqual((run["escalation"], run["review_issues"]), (None, []))

    def test_escalation_is_recorded_in_the_report(self):
        scenario = load_scenarios(["jenkinsfile-escalation"])
        content = ("pipeline {\n    agent any\n    tools {\n        maven 'maven-3.9'\n    }\n    stages {\n"
                   "        stage('Build') {\n            steps {\n                sh 'mvn -B verify'\n"
                   "            }\n        }\n    }\n}\n")
        script = [tool("propose_pipeline_change", path="Jenkinsfile", content=content, reason="use maven-3.9"),
                  final("Proposed")]
        run = run_bench(scenario, self_review=False, provider_factory=lambda s, a: ScriptedProvider(script))["runs"][0]
        self.assertEqual(run["escalation"], {"path": "Jenkinsfile", "reason": "use maven-3.9"})

    def test_errored_runs_are_reported_apart_from_failures(self):
        from kido.providers.base import ProviderUnavailable

        class QuotaUsedUp:
            def chat(self, messages, structured=False):
                raise ProviderUnavailable("HTTP 429: the provider asked to wait 6.7 h")

        scenario = load_scenarios(["requests-pip-pin"])
        good = [tool("edit_file", path="requirements.txt", old_text="requests==2.19.1", new_text="requests==2.32.3"),
                final("Pinned")]
        providers = iter([ScriptedProvider(good), QuotaUsedUp()])
        report = run_bench(scenario, repeat=2, self_review=False, provider_factory=lambda s, a: next(providers))
        agg = report["aggregate"]
        self.assertEqual((agg["runs"], agg["attempted"], agg["errors"], agg["passed"]), (2, 1, 1, 1))
        self.assertEqual((agg["pass_rate"], agg["pass_rate_all"]), (1.0, 0.5))
        self.assertEqual(agg["by_scenario"], {"requests-pip-pin": "1/1 (1 errored)"})
        self.assertGreater(agg["median_tokens"], 0)  # errored runs do not drag the medians to zero
        text = format_report(report)
        self.assertIn("ERROR", text)
        self.assertIn("! ProviderUnavailable: HTTP 429", text)
        self.assertIn("pass rate 1/1 (100%); 1 errored and not scored", text)

    def test_aggregate_when_every_run_errored(self):
        run = {"scenario": "s", "passed": False, "status": "error", "steps": 0, "seconds": 0.5,
               "prompt_tokens": 0, "completion_tokens": 0}
        agg = aggregate([run])
        self.assertEqual((agg["attempted"], agg["pass_rate"], agg["median_tokens"], agg["median_steps"]), (0, 0.0, 0, 0))


if __name__ == "__main__":
    unittest.main()
