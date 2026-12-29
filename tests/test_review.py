import json
import tempfile
import unittest
from pathlib import Path

from kido.api import run_task

POM = """<project>
  <dependencies>
    <dependency><artifactId>log4j-core</artifactId><version>2.14.1</version></dependency>
  </dependencies>
</project>
"""


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


def review(verdict, issues=(), title="Upgrade log4j-core to 2.17.1"):
    return json.dumps({"verdict": verdict, "issues": list(issues),
                       "pr": {"title": title, "root_cause": "log4j-core 2.14.1 is vulnerable to CVE-2021-44228.",
                              "changes": "pom.xml: bump log4j-core.", "risk": "Patch release.",
                              "testing": "Run mvn verify."}})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append(list(messages))
        return next(self.responses)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "pom.xml").write_text(POM, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self, responses):
        provider = ScriptedProvider(responses)
        return run_task(self.root, "Fix log4j", provider=provider, lookup_client=False), provider

    def test_approve_produces_pr_description(self):
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped"), review("approve"),
        ])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.review["verdict"], "approve")
        self.assertIn("## Upgrade log4j-core to 2.17.1", result.pr_description)
        self.assertIn("**Root cause**", result.pr_description)
        self.assertIn("All edited files passed syntax checks.", result.pr_description)
        reviewer_input = provider.requests[-1][1]["content"]
        self.assertIn("-    <dependency><artifactId>log4j-core</artifactId><version>2.14.1", reviewer_input)

    def test_separate_reviewer_sees_live_context_and_validation(self):
        class Metered(ScriptedProvider):
            def chat(self, messages, structured=False):
                self.last_usage = {"prompt_tokens": 5, "completion_tokens": 3, "cost": 0.01}
                return super().chat(messages, structured)

        (self.root / "convert.py").write_text("def normalize(value):\n    return value.lower()\n")
        (self.root / "client.py").write_text("from convert import normalize\ndef render(v):\n    return normalize(v)\n")
        (self.root / "test_behavior.py").write_text("from convert import normalize\ndef test_behavior():\n    assert normalize('X') == 'x'\n")
        editor = Metered([tool("edit_file", path="convert.py", old_text="value.lower()", new_text="value.casefold()"), final()])
        reviewer = Metered([review("approve")])
        result = run_task(self.root, "Use Unicode case folding", provider=editor, reviewer_provider=reviewer,
                          lookup_client=False, validate=lambda _: {"status": "passed", "checks": ["pytest test_behavior.py"]})
        self.assertEqual(result.status, "completed")
        message = reviewer.requests[0][1]["content"]
        for detail in ("Edited normalize", "value.casefold()", "client.py:", "Related test test_behavior.py:",
                       "pytest test_behavior.py", '"status": "passed"'):
            self.assertIn(detail, message)
        self.assertEqual(len(editor.requests), 2)
        self.assertEqual(result.usage["total_tokens"], 24)
        self.assertAlmostEqual(result.usage["cost_usd"], 0.03)

    def test_revise_runs_exactly_one_more_round(self):
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.15.0"),
            final("Bumped to 2.15.0"),
            review("revise", ["2.15.0 is still affected by CVE-2021-45046; use 2.17.1"]),
            tool("edit_file", path="pom.xml", old_text="2.15.0", new_text="2.17.1"),
            final("Bumped to 2.17.1"),
            review("revise", ["nitpick"]),
        ])
        self.assertEqual(result.status, "completed")
        self.assertIn("2.17.1", (self.root / "pom.xml").read_text(encoding="utf-8"))
        self.assertEqual(result.summary, "Bumped to 2.17.1")
        self.assertEqual(result.review["revisions"], 1)
        feedback = [m["content"] for m in provider.requests[3] if m["role"] == "user"][-1]
        self.assertIn("CVE-2021-45046", feedback)
        self.assertIn("**Open review notes**", result.pr_description)

    def test_no_review_without_changes(self):
        result, provider = self.run_script([final("NO_CHANGE: nothing in the repository causes this")])
        self.assertEqual(result.status, "no_change")
        self.assertIsNone(result.review)
        self.assertEqual(len(provider.requests), 1)

    def test_broken_review_does_not_block(self):
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped"), "not json at all", "still not json",
        ])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.review["verdict"], "unavailable")
        self.assertEqual(result.review["error"], "ProtocolError: Invalid JSON response")
        self.assertIsNone(result.pr_description)
        self.assertIn("not a complete, valid JSON object", provider.requests[-1][-1]["content"])

    def test_truncated_review_is_retried_once(self):
        cut_off = review("approve")[:120]  # what a reply stopped by the output limit looks like
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped"), cut_off, review("approve"),
        ])
        self.assertEqual(result.review["verdict"], "approve")
        self.assertIn("## Upgrade log4j-core to 2.17.1", result.pr_description)
        retry = provider.requests[-1]
        self.assertEqual(retry[-2], {"role": "assistant", "content": cut_off})

    def test_review_gets_a_larger_output_limit_and_the_budget_reaches_the_provider(self):
        class LimitedProvider(ScriptedProvider):
            max_tokens = 1024  # the config default `kido serve` builds providers with

            def chat(self, messages, structured=False):
                self.limits = getattr(self, "limits", []) + [self.max_tokens]
                return super().chat(messages, structured)

        provider = LimitedProvider([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped"), review("approve"),
        ])
        result = run_task(self.root, "Fix log4j", provider=provider, lookup_client=False,
                          budget={"max_output_tokens": 2048})
        self.assertEqual(result.review["verdict"], "approve")
        self.assertEqual(provider.limits, [2048, 2048, 4096])  # two agent steps, then the review
        self.assertEqual(provider.max_tokens, 2048)


class RevisionBudgetTests(unittest.TestCase):
    """The reviewer only sends the agent back when the token budget can pay for the extra round."""

    class Agent:
        def __init__(self, used, calls, budget, reply):
            self.used, self.model_calls, self.budget = used, calls, {"max_total_tokens": budget}
            self.provider = ScriptedProvider([reply])

        def total_tokens(self):
            return self.used

        def record_usage(self, messages, raw):
            self.used += 1000

    def review(self, used, budget):
        from kido.agent.review import SelfReviewer
        agent = self.Agent(used, 25, budget, review("revise", ["Also bump the jake range"]))
        change = {"path": "package.json", "diff": "-  \"ejs\": \"3.1.6\"\n+  \"ejs\": \"3.1.7\""}
        reviewer = SelfReviewer(agent, "Fix ejs", collect_changes=lambda _agent: [change],
                                syntax_checks=lambda changes: [{"path": "package.json", "ok": True}])
        return reviewer, reviewer("Bumped ejs")

    def test_revises_when_the_budget_covers_another_round(self):
        # 25 calls averaging ~10.6k tokens: a late step costs ~16k, and 134k is left.
        reviewer, feedback = self.review(used=265_000, budget=400_000)
        self.assertIn("Also bump the jake range", feedback)
        self.assertIn("budget for about 8 more steps", feedback)
        self.assertEqual(reviewer.revisions, 1)

    def test_keeps_the_finished_fix_when_the_budget_cannot_cover_a_round(self):
        reviewer, feedback = self.review(used=330_000, budget=400_000)
        self.assertIsNone(feedback)
        self.assertEqual(reviewer.revisions, 0)
        self.assertEqual(reviewer.review, {"verdict": "revise", "issues": ["Also bump the jake range"], "revisions": 0,
                                           "revision_skipped": "token budget"})
        self.assertIn("**Open review notes**\n\n- Also bump the jake range", reviewer.pr_description)


if __name__ == "__main__":
    unittest.main()
