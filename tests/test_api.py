import json
import tempfile
import threading
import unittest
from pathlib import Path

from kido.api import KidoSession, git_blob_sha, run_task
from kido.tools.guard import check_test_weakening, is_test_file
from kido.tools.policy import EditPolicy


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append(list(messages))
        return next(self.responses)


POM = """<project>
  <dependencies>
    <dependency><artifactId>log4j-core</artifactId><version>2.14.1</version></dependency>
  </dependencies>
</project>
"""
JENKINSFILE = "pipeline { agent any\n stages { stage('Test') { steps { sh './mvnw test' } } } }\n"
TEST_JAVA = """class AppTest {
    @Test public void works() { assertEquals(1, 1); }
}
"""


class RunTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "pom.xml").write_text(POM, encoding="utf-8")
        (self.root / "Jenkinsfile").write_text(JENKINSFILE, encoding="utf-8")
        tests = self.root / "src" / "test" / "java"
        tests.mkdir(parents=True)
        (tests / "AppTest.java").write_text(TEST_JAVA, encoding="utf-8")
        (self.root / ".env").write_text("SECRET=1", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self, responses, **options):
        provider = ScriptedProvider(responses)
        options.setdefault("self_review", False)
        options.setdefault("lookup_client", False)
        return run_task(self.root, "Fix log4j", provider=provider, **options), provider

    def test_bumps_manifest_and_reports_change(self):
        original = (self.root / "pom.xml").read_bytes()
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped log4j-core to 2.17.1"),
        ], evidence="CVE-2021-44228 in log4j-core 2.14.1")
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.changed_files), 1)
        change = result.changed_files[0]
        self.assertEqual((change["path"], change["op"]), ("pom.xml", "modify"))
        self.assertIn("2.17.1", change["content"])
        self.assertEqual(change["before_sha"], git_blob_sha(original))
        self.assertNotIn("before", change)
        prompt = provider.requests[0][-1]["content"]
        self.assertIn("<evidence>", prompt)
        self.assertIn("CVE-2021-44228", prompt)

    def test_compile_diagnostic_drives_one_correction(self):
        checks = iter([{"status": "failed", "diagnostics": "User.java:12: missing method"},
                       {"status": "passed"}])
        result, provider = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.16.0"), final(),
            tool("edit_file", path="pom.xml", old_text="2.16.0", new_text="2.17.1"), final(),
        ], validate=lambda _: next(checks))
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.validation["status"], "passed")
        self.assertIn("User.java:12", provider.requests[2][-1]["content"])

    def test_budget_restores_compiled_candidate_after_review_revision(self):
        result, _ = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"), final(),
            json.dumps({"verdict": "revise", "issues": ["Inspect compatibility"]}),
            tool("edit_file", path="pom.xml", old_text="2.17.1", new_text="2.18.0"),
        ], validate=lambda _: {"status": "passed"}, self_review=True, budget={"max_steps": 3})
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.validation["status"], "passed")
        self.assertIn("2.17.1", (self.root / "pom.xml").read_text())
        self.assertIn("restored checked candidate", result.summary)

    def test_no_change_when_agent_edits_nothing(self):
        result, _ = self.run_script([final("Nothing to do"), final("NO_CHANGE: the build failure is a Jenkins agent problem")])
        self.assertEqual(result.status, "no_change")
        self.assertEqual(result.changed_files, [])
        self.assertEqual(result.summary, "the build failure is a Jenkins agent problem")

    def test_a_plan_without_an_edit_is_sent_back_once(self):
        # The model stops mid-way with a plan; asked again, it applies the fix.
        result, provider = self.run_script([
            final("The fix is to bump log4j-core. The minimal, safe change that keeps"),
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final("Bumped log4j-core to 2.17.1"),
        ])
        self.assertEqual(result.status, "completed")
        self.assertEqual([c["path"] for c in result.changed_files], ["pom.xml"])
        self.assertIn("Describing a fix does not apply it", provider.requests[1][-1]["content"])

    def test_an_explicit_no_change_ends_the_run_at_once(self):
        result, provider = self.run_script([final("NO_CHANGE: the registry credentials are wrong")])
        self.assertEqual((result.status, result.summary), ("no_change", "the registry credentials are wrong"))
        self.assertEqual(len(provider.requests), 1)

    def test_the_model_is_asked_only_once(self):
        result, provider = self.run_script([final("Plan A"), final("Plan B")])
        self.assertEqual((result.status, result.summary), ("no_change", "Plan B"))
        self.assertEqual(len(provider.requests), 2)

    def test_edits_that_cancel_out_are_not_reported(self):
        result, _ = self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            tool("edit_file", path="pom.xml", old_text="2.17.1", new_text="2.14.1"),
            final(), final(),
        ])
        self.assertEqual(result.status, "no_change")

    def test_jenkinsfile_is_escalated_not_written(self):
        proposed = JENKINSFILE.replace("./mvnw test", "./mvnw -B test")
        result, _ = self.run_script([
            tool("edit_file", path="Jenkinsfile", old_text="./mvnw test", new_text="./mvnw -B test"),
            tool("propose_pipeline_change", path="Jenkinsfile", content=proposed, reason="batch mode"),
            final("Proposed a Jenkinsfile change"),
        ])
        self.assertEqual((self.root / "Jenkinsfile").read_text(encoding="utf-8"), JENKINSFILE)
        self.assertEqual(result.status, "escalated")
        self.assertEqual(result.escalation["path"], "Jenkinsfile")
        self.assertEqual(result.escalation["proposed_content"], proposed)

    def test_propose_rejects_non_pipeline_files(self):
        result, provider = self.run_script([
            tool("propose_pipeline_change", path="pom.xml", content="x", reason="nope"),
            final(), final(),
        ])
        self.assertIsNone(result.escalation)
        observation = provider.requests[1][-1]["content"]
        self.assertIn("Only CI pipeline files", observation)

    def test_secrets_stay_protected(self):
        result, _ = self.run_script([tool("edit_file", path=".env", old_text="1", new_text="2"), final(), final()])
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), "SECRET=1")
        self.assertEqual(result.status, "no_change")

    def test_guard_rejects_ignored_test(self):
        result, _ = self.run_script([
            tool("edit_file", path="src/test/java/AppTest.java", old_text="    @Test public",
                 new_text="    @Ignore @Test public"),
            final("Tests pass now"),
        ])
        self.assertEqual(result.status, "guard_rejected")
        self.assertTrue(any("disables a test" in v for v in result.violations))

    def test_guard_rejects_skip_tests_in_pom(self):
        result, _ = self.run_script([
            tool("edit_file", path="pom.xml", old_text="<dependencies>",
                 new_text="<properties><skipTests>true</skipTests></properties>\n  <dependencies>"),
            final(),
        ])
        self.assertEqual(result.status, "guard_rejected")

    def test_budget_exhausted(self):
        responses = [tool("read_file", path="pom.xml")] + [tool("list_directory", path=str(i)) for i in range(5)]
        result, _ = self.run_script(responses, budget={"max_steps": 3})
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.steps, 3)

    def test_provider_failure_becomes_error_result(self):
        class Broken:
            def chat(self, messages, structured=False):
                raise ConnectionError("model offline")
        result = run_task(self.root, "Fix", provider=Broken(), lookup_client=False)
        self.assertEqual(result.status, "error")
        self.assertIn("model offline", result.summary)

    def test_cancel_event(self):
        cancel = threading.Event()
        cancel.set()
        result, _ = self.run_script([final()], cancel_event=cancel)
        self.assertEqual(result.status, "cancelled")

    def test_events_include_diff(self):
        events = []
        self.run_script([
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            final(),
        ], on_event=lambda event, data: events.append((event, data)))
        diffs = [data for event, data in events if event == "diff"]
        self.assertEqual(diffs[0]["path"], "pom.xml")
        self.assertIn("+", diffs[0]["diff"])


class SessionTests(unittest.TestCase):
    def test_interactive_session_asks_before_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            asked = []

            def prompt(operation, path, diff):
                asked.append(path)
                return "reject" if len(asked) == 1 else "approve"

            provider = ScriptedProvider([
                tool("edit_file", path="app.py", old_text="x = 1", new_text="x = 2"),
                final("Rejected"),
                tool("edit_file", path="app.py", old_text="x = 1", new_text="x = 3"),
                final("Applied"),
            ])
            session = KidoSession(root, permission_prompt=prompt, provider=provider)
            try:
                first = session.send("set x to 2")
                self.assertEqual(first.status, "no_change")
                second = session.send("set x to 3")
                self.assertEqual(second.status, "completed")
                self.assertEqual([c["path"] for c in session.changes()], ["app.py"])
                # The second turn sees the first turn's history.
                self.assertTrue(any(m["content"] == "set x to 2" for m in provider.requests[-1]))
            finally:
                session.close()
            self.assertEqual(asked, ["app.py", "app.py"])


class PolicyAndGuardTests(unittest.TestCase):
    def test_policy_modes(self):
        remediation = EditPolicy.for_mode("remediation")
        self.assertEqual(remediation.classify("pom.xml")[0], "allow")
        self.assertEqual(remediation.classify("requirements-dev.txt")[0], "allow")
        self.assertEqual(remediation.classify("Jenkinsfile")[0], "escalate")
        self.assertEqual(remediation.classify(".github/workflows/ci.yml")[0], "escalate")
        pipeline = EditPolicy.for_mode("pipeline")
        self.assertEqual(pipeline.classify("Jenkinsfile")[0], "allow")
        self.assertEqual(pipeline.classify("Dockerfile")[0], "allow")
        self.assertEqual(pipeline.classify("src/App.java")[0], "deny")
        limited = EditPolicy.from_dict({"mode": "remediation", "allow_globs": ["src/*"], "deny_globs": ["src/gen/*"]})
        self.assertEqual(limited.classify("src/App.java")[0], "allow")
        self.assertEqual(limited.classify("src/gen/X.java")[0], "deny")
        self.assertEqual(limited.classify("docs/a.md")[0], "deny")
        with self.assertRaises(ValueError):
            EditPolicy.from_dict({"mode": "remediation", "surprise": True})

    def test_test_file_detection(self):
        for path in ("src/test/java/AppTest.java", "tests/test_x.py", "web/a.spec.ts", "pkg/x_test.go"):
            self.assertTrue(is_test_file(path), path)
        self.assertFalse(is_test_file("src/main/java/App.java"))

    def test_guard_flags_removed_assertions_and_deleted_tests(self):
        violations = check_test_weakening([
            {"path": "tests/test_x.py", "op": "modify", "before": "def test():\n    assert f() == 1\n",
             "after": "def test():\n    pass\n"},
            {"path": "tests/test_y.py", "op": "delete", "before": "x", "after": None},
        ])
        self.assertEqual(len(violations), 2)

    def test_guard_allows_real_fix(self):
        self.assertEqual(check_test_weakening([
            {"path": "src/main/java/UserLookup.java", "op": "modify",
             "before": 'stmt.execute("SELECT * FROM users WHERE id=" + id);',
             "after": 'PreparedStatement ps = conn.prepareStatement("SELECT * FROM users WHERE id=?");'},
        ]), [])


if __name__ == "__main__":
    unittest.main()
