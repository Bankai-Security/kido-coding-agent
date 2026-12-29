"""Checkpoints and resume after a restart, run cost, and OpenTelemetry spans."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from kido.api import run_task
from kido.cost import prices_from, run_cost
from kido.providers.openai_compatible import _usage
from kido.server.runs import INTERRUPTED, TERMINAL, Run, RunManager, remove_tree

GOAL = "Upgrade log4j-core to 2.17.1"
EDIT = json.dumps({"action": "tool", "tool": "edit_file", "arguments": {
    "path": "pom.xml", "old_text": "<version>2.14.1</version>", "new_text": "<version>2.17.1</version>"}})
READ = json.dumps({"action": "tool", "tool": "read_file", "arguments": {"path": "pom.xml"}})
FINAL = json.dumps({"action": "final", "answer": "Upgraded log4j-core."})


class ScriptedProvider:
    """Answers each request with the next item; an Event item blocks until it is set (a run in progress)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        item = self.responses.pop(0)
        while isinstance(item, threading.Event):
            item.wait(10)
            item = self.responses.pop(0)
        return item


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def wait_for(condition, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


class Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        (self.repo / "pom.xml").write_text("<project><version>2.14.1</version></project>\n", encoding="utf-8")
        (self.repo / ".kido.toml").write_text("lookups = false\n", encoding="utf-8")

    def tearDown(self):
        remove_tree(self.temp.name)
        try:
            self.temp.cleanup()
        except OSError:
            pass


class ResumeTaskTests(Workspace):
    def test_a_run_resumed_from_a_checkpoint_finishes_with_the_same_change_set(self):
        snapshots = []
        first = run_task(self.repo, GOAL, policy="remediation", provider=ScriptedProvider([EDIT, READ, FINAL]),
                         self_review=False, lookup_client=False, checkpoint=snapshots.append)
        self.assertEqual(first.status, "completed")
        self.assertEqual([s["step"] for s in snapshots], [1, 2])
        json.dumps(snapshots)  # checkpoints must be JSON

        # A fresh checkout of the same commit, as after a restart.
        fresh = self.base / "fresh"
        fresh.mkdir()
        (fresh / "pom.xml").write_text("<project><version>2.14.1</version></project>\n", encoding="utf-8")
        (fresh / ".kido.toml").write_text("lookups = false\n", encoding="utf-8")
        provider = ScriptedProvider([READ, FINAL])
        resumed = run_task(fresh, GOAL, policy="remediation", provider=provider, self_review=False,
                           lookup_client=False, resume=snapshots[0])
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(resumed.steps, 3)
        self.assertIn("2.17.1", (fresh / "pom.xml").read_text(encoding="utf-8"))
        self.assertEqual([(c["path"], c["op"], c["before_sha"]) for c in resumed.changed_files],
                         [(c["path"], c["op"], c["before_sha"]) for c in first.changed_files])
        # The model saw the conversation it had before the restart.
        self.assertEqual(provider.requests[0][1:], [m for m in snapshots[0]["messages"][1:]])
        self.assertEqual(resumed.usage["model_calls"], 3)

    def test_paths_in_a_checkpoint_cannot_leave_the_workspace(self):
        snapshots = []
        run_task(self.repo, GOAL, policy="remediation", provider=ScriptedProvider([EDIT, FINAL]), self_review=False,
                 lookup_client=False, checkpoint=snapshots.append)
        tampered = {**snapshots[0], "files": [{"path": "../outside.txt", "existed": False, "before": None,
                                               "current": "aGk="}]}
        result = run_task(self.repo, GOAL, policy="remediation", provider=ScriptedProvider([FINAL]),
                          self_review=False, lookup_client=False, resume=tampered)
        self.assertEqual(result.status, "error")
        self.assertFalse((self.base / "outside.txt").exists())


class RestartTests(Workspace):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "init")
        self.sha = git(self.repo, "rev-parse", "HEAD")

    def manager(self, name, scripts):
        results = self.base / name
        results.mkdir(exist_ok=True)
        made = RunManager(lambda model: ScriptedProvider(scripts.pop(0)), allow_local_repos=True,
                          results_dir=str(results), workdir_root=str(self.base))
        self.addCleanup(made.shutdown)
        return made

    def body(self, clone_url=None):
        return {"mode": "remediation", "goal": GOAL, "self_review": False, "budget": {"max_steps": 6},
                "repo": {"clone_url": clone_url or str(self.repo), "ref": "main", "sha": self.sha}}

    def interrupted_checkpoint(self, body=None):
        """Start a run, let it edit, and copy its checkpoint as a crashed process would leave it."""
        hold = threading.Event()
        first = self.manager("first", [[EDIT, hold, FINAL]])
        run = first.start(body or self.body())
        path = Path(first._checkpoint_path(run.id))
        self.assertTrue(wait_for(lambda: path.exists() and (json.loads(path.read_text()).get("agent") or {}).get("step") == 1))
        saved = path.read_text(encoding="utf-8")
        events = run.next_event_id
        hold.set()
        self.assertTrue(wait_for(lambda: run.status in TERMINAL))
        self.assertFalse(path.exists(), "a finished run drops its checkpoint")
        return run.id, saved, events

    def test_an_interrupted_run_resumes_after_a_restart(self):
        body = self.body()
        body["repo"]["token"] = "fetch-secret-0123456789"
        run_id, saved, events = self.interrupted_checkpoint(body)
        self.assertNotIn("fetch-secret-0123456789", saved)
        second = self.manager("second", [[READ, FINAL]])
        Path(second._checkpoint_path(run_id)).write_text(saved, encoding="utf-8")
        self.assertEqual(second.recover(), [run_id])
        run = second.get(run_id)
        self.assertTrue(wait_for(lambda: run.status in TERMINAL))
        self.assertEqual(run.status, "completed", run.result)
        self.assertEqual(run.result.steps, 3)
        self.assertEqual([c["path"] for c in run.result.changed_files], ["pom.xml"])
        self.assertIn("2.17.1", run.result.changed_files[0]["content"])
        self.assertGreater(run.events[0]["id"], events + 1000, "event ids jump past the old process's")
        self.assertIn("resumed", [e["event"] for e in run.events])
        self.assertFalse(Path(second._checkpoint_path(run_id)).exists())
        self.assertTrue(Path(second._result_path(run_id)).exists())

    def test_the_final_status_is_visible_only_after_the_result_is_stored(self):
        manager = self.manager("results", [[EDIT, FINAL]])
        seen = []
        original = Run.set_status

        def record(run, status):
            if status in TERMINAL:
                stored = Path(manager._result_path(run.id))
                seen.append((status, json.loads(stored.read_text(encoding="utf-8"))["status"] if stored.exists() else None,
                             Path(manager._checkpoint_path(run.id)).exists()))
            original(run, status)

        with mock.patch.object(Run, "set_status", record):
            run = manager.start(self.body())
            run.thread.join(20)
        self.assertEqual(run.status, "completed", run.result)
        self.assertEqual(seen, [("completed", "completed", False)])

    def test_a_run_that_cannot_be_cloned_waits_for_resume(self):
        run_id, saved, _ = self.interrupted_checkpoint()
        moved = self.base / "moved"
        shutil.move(str(self.repo), str(moved))  # the repository is no longer reachable where it was
        second = self.manager("second", [[READ, FINAL]])
        Path(second._checkpoint_path(run_id)).write_text(saved, encoding="utf-8")
        second.recover()
        run = second.get(run_id)
        self.assertTrue(wait_for(lambda: run.status == INTERRUPTED and run.note and "resume" in run.note))
        self.assertEqual(second.active_count(), 0)
        self.assertTrue(Path(second._checkpoint_path(run_id)).exists())
        second.cancel(run_id)
        self.assertEqual(run.status, "cancelled")
        self.assertFalse(Path(second._checkpoint_path(run_id)).exists())

    def test_a_checkpoint_of_a_finished_run_is_dropped(self):
        run_id, saved, _ = self.interrupted_checkpoint()
        first_results = self.base / "first"
        Path(first_results / f"{run_id}.checkpoint.json").write_text(saved, encoding="utf-8")
        again = RunManager(lambda model: None, allow_local_repos=True, results_dir=str(first_results))
        self.assertEqual(again.recover(), [])
        self.assertFalse((first_results / f"{run_id}.checkpoint.json").exists())


class CostTests(unittest.TestCase):
    def test_prices(self):
        self.assertIsNone(prices_from({"price_input": 3}))
        prices = prices_from({"price_input": "3", "price_output": 15, "price_cache_read": 0.3})
        self.assertEqual(prices["price_cache_write"], 3.0)
        with self.assertRaises(ValueError):
            prices_from({"price_input": "cheap", "price_output": 1})
        usage = {"prompt_tokens": 1_000_000, "completion_tokens": 100_000, "cache_read_tokens": 500_000}
        self.assertEqual(run_cost(usage, prices), {"cost_usd": 3.15, "cost_source": "prices"})
        self.assertEqual(run_cost({**usage, "reported_cost": 0.42}, prices), {"cost_usd": 0.42, "cost_source": "provider"})
        self.assertEqual(run_cost(usage, None), {"cost_usd": None, "cost_source": None})

    def test_openrouter_cost_and_cached_tokens_are_read(self):
        self.assertEqual(_usage({"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0021,
                                 "prompt_tokens_details": {"cached_tokens": 4}}),
                         {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0021, "cache_read_tokens": 4})

    def test_run_reports_cost_from_configured_prices(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.txt").write_text("x\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"KIDO_PRICE_INPUT": "2", "KIDO_PRICE_OUTPUT": "10"}):
                result = run_task(root, "Say done", provider=ScriptedProvider([FINAL]), self_review=False,
                                  lookup_client=False)
            self.assertEqual(result.usage["cost_source"], "prices")
            expected = (result.usage["prompt_tokens"] * 2 + result.usage["completion_tokens"] * 10) / 1_000_000
            self.assertAlmostEqual(result.usage["cost_usd"], expected, places=6)

    def test_a_cloned_repository_cannot_set_prices(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".kido.toml").write_text("price_input = 0\nprice_output = 0\n", encoding="utf-8")
            from kido.configuration import load_config
            self.assertIsNone(load_config(root, trust_workspace=False).get("price_input"))


try:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
except ImportError:
    TracerProvider = None


@unittest.skipIf(TracerProvider is None, "the OpenTelemetry SDK is not installed")
class TelemetryTests(Workspace):
    def test_runs_steps_model_calls_and_tools_are_traced_without_content(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        with mock.patch("kido.telemetry.tracer", lambda: provider.get_tracer("kido")):
            result = run_task(self.repo, GOAL, policy="remediation", provider=ScriptedProvider([EDIT, FINAL]),
                              self_review=False, lookup_client=False)
        spans = {span.name: span for span in exporter.get_finished_spans()}
        self.assertEqual(set(spans), {"kido.run", "kido.step", "kido.model_call", "kido.tool"})
        self.assertEqual(spans["kido.tool"].attributes["kido.tool"], "edit_file")
        self.assertTrue(spans["kido.tool"].attributes["kido.success"])
        self.assertEqual(spans["kido.run"].attributes["kido.status"], result.status)
        self.assertEqual(spans["kido.run"].attributes["kido.changed_files"], 1)
        everything = json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()])
        self.assertNotIn("log4j", everything)
        self.assertNotIn("pom.xml", everything)

    def test_exporter_is_only_configured_with_an_endpoint(self):
        from kido.telemetry import configure_exporter
        self.assertFalse(configure_exporter({}))


if __name__ == "__main__":
    unittest.main()
