import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

try:
    from starlette.testclient import TestClient
    from kido.server.app import create_app
    from kido.api import RunResult
    from kido.server.runs import RunError, clone_repository, remove_tree, run_options
    from kido.tools.executors import sandbox_status
except ImportError:  # The server extra is optional.
    TestClient = None

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)

    def chat(self, messages, structured=False):
        return next(self.responses)


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipIf(TestClient is None, "server extra not installed")
class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.origin = Path(self.temp.name) / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "pom.xml").write_text("<version>2.14.1</version>\n", encoding="utf-8")
        (self.origin / "Jenkinsfile").write_text("pipeline {}\n", encoding="utf-8")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-q", "-m", "init")
        self.sha = git(self.origin, "rev-parse", "HEAD")
        self.results = str(Path(self.temp.name) / "results")
        os.makedirs(self.results)
        self.scripts = []
        self.app = create_app(TOKEN, provider_factory=lambda model: ScriptedProvider(self.scripts.pop(0)),
                              allow_local_repos=True, approval_timeout=5, results_dir=self.results)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.state.manager.shutdown()
        self.client.close()
        remove_tree(self.temp.name)
        try: self.temp.cleanup()
        except OSError: pass

    def start(self, **body):
        payload = {"mode": "remediation", "repo": {"clone_url": str(self.origin), "ref": "main", "sha": self.sha},
                   "goal": "Fix log4j", "self_review": False, **body}
        response = self.client.post("/v1/runs", json=payload, headers=AUTH)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["id"]

    def wait_for(self, run_id, predicate, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            summary = self.client.get(f"/v1/runs/{run_id}", headers=AUTH).json()
            if predicate(summary):
                return summary
            time.sleep(0.05)
        self.fail(f"Timed out; last state {summary}")

    def test_requires_token(self):
        self.assertEqual(self.client.get("/v1/health").status_code, 200)
        self.assertEqual(self.client.post("/v1/runs", json={}).status_code, 401)
        self.assertEqual(self.client.post("/v1/runs", json={}, headers={"Authorization": "Bearer wrong"}).status_code, 401)

    def test_capabilities_report_options_and_the_sandbox(self):
        self.assertEqual(self.client.get("/v1/capabilities").status_code, 401)
        with mock.patch.dict(os.environ, {"KIDO_SANDBOX_IMAGE": ""}):
            body = self.client.get("/v1/capabilities", headers=AUTH).json()
        self.assertEqual(body["schema_version"], "1.0")
        self.assertEqual(body["run_options"], {"task_types": ["bug_fix", "feature", "remediation", "security_fix"],
                                               "max_attempts": 3, "max_lessons": 6, "stop_when_proven": True})
        self.assertEqual(body["sandbox"], {"ready": False, "reason": "KIDO_SANDBOX_IMAGE is not set"})

    def test_sandbox_is_ready_only_when_the_engine_answers(self):
        environ = {"KIDO_SANDBOX_IMAGE": "node:22", "KIDO_SANDBOX_ENGINE": "docker"}
        def answers(code):
            return lambda args, **_: subprocess.CompletedProcess(args, code)
        def missing(args, **_):
            raise FileNotFoundError(args[0])
        def hangs(args, **_):
            raise subprocess.TimeoutExpired(args, 10)
        self.assertEqual(sandbox_status(environ, answers(0)), {"ready": True, "reason": None})
        for runner in (answers(1), missing, hangs):
            self.assertEqual(sandbox_status(environ, runner),
                             {"ready": False, "reason": "the container engine does not answer"})
        with mock.patch("kido.tools.executors.detect_engine", return_value=None):
            status = sandbox_status({"KIDO_SANDBOX_IMAGE": "node:22"}, answers(0))
        self.assertEqual(status, {"ready": False, "reason": "docker or podman is not on PATH"})

    def test_rejects_non_https_without_local_mode(self):
        with self.assertRaises(RunError):
            clone_repository({"clone_url": str(self.origin), "sha": self.sha}, str(Path(self.temp.name) / "x"))
        with self.assertRaises(RunError):
            clone_repository({"clone_url": "https://user:pw@example.invalid/r.git", "sha": self.sha},
                             str(Path(self.temp.name) / "y"))

    def test_validates_body(self):
        bad = self.client.post("/v1/runs", json={"mode": "remediation", "repo": {"clone_url": str(self.origin), "sha": self.sha}}, headers=AUTH)
        self.assertEqual(bad.status_code, 400)
        self.assertIn("goal", bad.json()["error"])
        local_only = create_app(TOKEN, provider_factory=lambda model: None, results_dir=self.results)
        with TestClient(local_only) as client:
            refused = client.post("/v1/runs", json={"repo": {"clone_url": "file:///etc", "sha": "a"}, "goal": "x"},
                                  headers=AUTH)
        self.assertEqual(refused.status_code, 400)
        self.assertIn("https", refused.json()["error"])

    def test_remediation_run_returns_changes_and_streams_events(self):
        self.scripts.append([tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
                             final("Bumped log4j")])
        run_id = self.start(evidence="CVE-2021-44228")
        summary = self.wait_for(run_id, lambda s: s["status"] == "completed")
        self.assertEqual(summary["head_sha"], self.sha)
        result = self.client.get(f"/v1/runs/{run_id}/result", headers=AUTH).json()
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["changed_files"][0]["path"], "pom.xml")
        self.assertIn("2.17.1", result["changed_files"][0]["content"])

        with self.client.stream("GET", f"/v1/runs/{run_id}/events", headers=AUTH) as stream:
            body = "".join(stream.iter_text())
        names = [line[7:] for line in body.splitlines() if line.startswith("event: ")]
        for expected in ("cloned", "tool_call", "diff", "done"):
            self.assertIn(expected, names)
        # Origin is untouched and the clone is gone.
        self.assertIn("2.14.1", (self.origin / "pom.xml").read_text(encoding="utf-8"))
        self.assertIsNone(self.app.state.manager.get(run_id).workdir)

    def test_escalation_is_returned(self):
        self.scripts.append([tool("propose_pipeline_change", path="Jenkinsfile", content="pipeline { agent any\n stages { stage('t') { steps { echo 'x' } } } }\n",
                                  reason="needs an agent"), final("Proposed")])
        run_id = self.start()
        self.wait_for(run_id, lambda s: s["status"] == "completed")
        result = self.client.get(f"/v1/runs/{run_id}/result", headers=AUTH).json()["result"]
        self.assertEqual(result["status"], "escalated")
        self.assertEqual(result["escalation"]["path"], "Jenkinsfile")

    def test_run_options_are_validated(self):
        for body, field in (({"task_type": "nonsense"}, "task_type"), ({"lessons": "x"}, "lessons"),
                            ({"attempts": 9}, "attempts"), ({"attempts": True}, "attempts"),
                            ({"strong_model": ""}, "strong_model")):
            payload = {"mode": "remediation", "repo": {"clone_url": str(self.origin), "sha": self.sha}, "goal": "g", **body}
            response = self.client.post("/v1/runs", json=payload, headers=AUTH)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn(field, response.json()["error"])

    def test_run_options_defaults(self):
        options = run_options({}, environ={"KIDO_STRONG_MODEL": " big ", "KIDO_PLANNER_MODEL": ""})
        self.assertEqual(options, {"task_type": None, "lessons": None, "attempts": 1, "stop_when_proven": False,
                                   "strong_model": "big", "planner_model": None})
        options = run_options({"strong_model": "mine", "lessons": [{"a": 1}, 5, "x" * 5000, "note"] + ["n"] * 10},
                              environ={"KIDO_STRONG_MODEL": "big"})
        self.assertEqual(options["strong_model"], "mine")
        self.assertEqual(options["lessons"], [{"a": 1}, "note", "n", "n", "n", "n"])

    def test_run_options_reach_the_agent(self):
        seen = {}

        def fake_run_task(workspace, goal, **kwargs):
            seen.update(kwargs)
            return RunResult(status="no_change", summary="nothing", lesson={"version": 1})

        self.scripts.extend([[], [], []])  # editor, strong and planner providers
        with mock.patch("kido.server.runs.run_task", fake_run_task):
            run_id = self.start(task_type="security_fix", lessons=[{"version": 1, "commands_that_worked": ["pytest"]}],
                                strong_model="strong", planner_model="planner")
            self.wait_for(run_id, lambda s: s["status"] == "completed")
        self.assertEqual(seen["task_type"], "security_fix")
        self.assertEqual(seen["lessons"][0]["commands_that_worked"], ["pytest"])
        self.assertIsNotNone(seen["strong_provider"])
        self.assertIsNotNone(seen["planner_provider"])
        self.assertIsNotNone(seen["checkpoint"])
        result = self.client.get(f"/v1/runs/{run_id}/result", headers=AUTH).json()["result"]
        self.assertEqual(result["lesson"], {"version": 1})

    def test_several_attempts_are_not_checkpointed(self):
        seen = {}

        def fake_run_task(workspace, goal, **kwargs):
            seen.update(kwargs)
            return RunResult(status="no_change", summary="nothing")

        self.scripts.append([])
        with mock.patch("kido.server.runs.run_task", fake_run_task):
            run_id = self.start(attempts=2, stop_when_proven=True)
            self.wait_for(run_id, lambda s: s["status"] == "completed")
        self.assertEqual(seen["attempts"], 2)
        self.assertTrue(seen["stop_when_proven"])
        self.assertIsNone(seen["checkpoint"])

    def test_result_survives_restart(self):
        self.scripts.append([tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"), final("Bumped")])
        run_id = self.start()
        self.wait_for(run_id, lambda s: s["status"] == "completed")
        restarted = create_app(TOKEN, provider_factory=lambda model: None, results_dir=self.results)
        with TestClient(restarted) as client:
            summary = client.get(f"/v1/runs/{run_id}", headers=AUTH).json()
            self.assertTrue(summary["restored"])
            result = client.get(f"/v1/runs/{run_id}/result", headers=AUTH).json()
            self.assertEqual(result["changed_files"][0]["path"], "pom.xml")
            self.assertEqual(client.get("/v1/runs/" + "f" * 32, headers=AUTH).status_code, 404)
            self.assertEqual(client.get("/v1/runs/../../etc", headers=AUTH).status_code, 404)

    def test_bad_sha_fails_cleanly(self):
        run_id = self.start(repo={"clone_url": str(self.origin), "sha": "0" * 40})
        summary = self.wait_for(run_id, lambda s: s["status"] == "failed")
        self.assertEqual(summary["result"]["status"], "error")

    def test_interactive_session_with_approval(self):
        self.scripts.append([tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
                             final("Bumped")])
        response = self.client.post("/v1/runs", json={"mode": "interactive", "repo": {"clone_url": str(self.origin),
                                                                                      "sha": self.sha}}, headers=AUTH)
        run_id = response.json()["id"]
        self.wait_for(run_id, lambda s: s["status"] == "idle")
        self.assertEqual(self.client.post(f"/v1/runs/{run_id}/messages", json={"message": "bump log4j"},
                                          headers=AUTH).status_code, 202)
        summary = self.wait_for(run_id, lambda s: s["pending_approvals"])
        change_id = summary["pending_approvals"][0]["change_id"]
        self.assertIn("2.17.1", summary["pending_approvals"][0]["diff"])
        self.client.post(f"/v1/runs/{run_id}/approvals", json={"change_id": change_id, "decision": "approve"},
                         headers=AUTH)
        self.wait_for(run_id, lambda s: s["status"] == "idle" and s["result"])
        changes = self.client.get(f"/v1/runs/{run_id}/result", headers=AUTH).json()["changed_files"]
        self.assertEqual([c["path"] for c in changes], ["pom.xml"])
        closed = self.client.post(f"/v1/runs/{run_id}/cancel", headers=AUTH).json()
        self.assertEqual(closed["status"], "cancelled")
        self.assertEqual(closed["result"]["changed_files"][0]["path"], "pom.xml")


if __name__ == "__main__":
    unittest.main()
