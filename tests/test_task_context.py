"""Task-type prompts, history sized from the model's window, recalling elided output, and ranked suspects."""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.context import (ELIDED_PREFIX, HISTORY_MAX_CHARS, build_repo_brief, compact_history, file_outline,
                                history_budget, rank_locations)
from kido.agent.engine import NO_COMMANDS_LINE, KidoAgent
from kido.agent.playbooks import sinks
from kido.api import model_context_tokens, run_task
from kido.bench.security import patcheval, swe
from kido.config import AUTONOMOUS_SYSTEM_PROMPT, TASK_TYPES, task_system_prompt
from kido.providers.openai_compatible import openrouter_context
from kido.tools.recall import PAGE_CHARS, RecallObservationTool


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses, context=None):
        self.responses = iter(responses)
        self.requests = []
        self.temperature = 0.1
        self.context = context

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        response = next(self.responses)
        return response(messages) if callable(response) else response

    def context_tokens(self):
        return self.context


class TaskTypeTests(unittest.TestCase):
    def test_each_type_has_its_own_job_and_keeps_the_shared_rules(self):
        self.assertIs(task_system_prompt(None), AUTONOMOUS_SYSTEM_PROMPT)
        self.assertIs(task_system_prompt("remediation"), AUTONOMOUS_SYSTEM_PROMPT)
        bug = task_system_prompt("bug_fix")
        self.assertIn("resolving an issue", bug)
        self.assertNotIn("security finding", bug)
        self.assertNotIn("lookup_vulnerability", bug)
        self.assertIn("sink", task_system_prompt("security_fix"))
        self.assertIn("requested behaviour", task_system_prompt("feature"))
        for task_type in TASK_TYPES:
            prompt = task_system_prompt(task_type)
            self.assertIn(NO_COMMANDS_LINE, prompt)  # replaced when run_command exists
            self.assertIn('"action": "final"', prompt)
        with self.assertRaises(ValueError):
            task_system_prompt("refactor")

    def test_run_task_uses_the_type_and_benchmarks_name_theirs(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "app.py").write_text("def parse(v):\n    return v.strip()\n")
            provider = ScriptedProvider([final("NO_CHANGE: nothing to do")])
            run_task(temp, "Fix parse", evidence="parse crashes on None", provider=provider, lookup_client=False,
                     self_review=False, task_type="bug_fix", narrow=False)
            system, user = provider.requests[0][0]["content"], provider.requests[0][-1]["content"]
        self.assertIn("resolving an issue", system)
        self.assertIn("Suspect locations", user)
        self.assertIn("app.py:1 parse", user)
        self.assertEqual(patcheval.task({"cve_id": "CVE-1", "programming_language": "Go", "image_url": "i"})["task_type"],
                         "security_fix")
        self.assertEqual(swe.task({"instance_id": "a__b-1", "problem_statement": "x"})["task_type"], "bug_fix")


class HistoryBudgetTests(unittest.TestCase):
    def test_sized_from_the_window_within_bounds(self):
        self.assertEqual(history_budget(None, 60000), 60000)
        self.assertEqual(history_budget(8192, 60000), 16384)
        self.assertEqual(history_budget(1000, 60000), 8000)
        self.assertEqual(history_budget(1_000_000, 60000), HISTORY_MAX_CHARS)
        self.assertIsNone(model_context_tokens(object()))
        self.assertEqual(model_context_tokens(ScriptedProvider([], context=32000)), 32000)

    def test_openrouter_endpoint_list(self):
        body = {"data": {"context_length": 163840, "endpoints": [
            {"provider_name": "DeepInfra", "tag": "deepinfra/fp8", "context_length": 131072},
            {"provider_name": "Other", "tag": "other", "context_length": 65536}]}}
        self.assertEqual(openrouter_context(body, ["deepinfra"]), 131072)
        self.assertEqual(openrouter_context(body), 65536)
        self.assertEqual(openrouter_context({"data": {"context_length": 8000}}), 8000)
        self.assertIsNone(openrouter_context({}))


class RecallTests(unittest.TestCase):
    def test_compaction_keeps_what_it_elides_and_recall_pages_through_it(self):
        messages = [{"role": "system", "content": "s"}]
        index = {}
        for i in range(6):
            index[len(messages)] = ("read_file", f"sig{i}", f"read_file(f{i}.py) ok")
            messages.append({"role": "user", "content": f"body {i} " + "x" * 3000})
        store = {}
        compact_history(messages, index, budget=8000, store=store)
        self.assertIn(1, store)
        self.assertIn("recall_observation(id=1)", messages[1]["content"])
        self.assertTrue(messages[1]["content"].startswith(ELIDED_PREFIX))
        recall = RecallObservationTool()
        recall.keep(store)
        self.assertEqual(recall.execute(id=1)["observation"], "body 0 " + "x" * 3000)
        recall.keep({9: "y" * (PAGE_CHARS + 5)})
        first = recall.execute(id=9)
        self.assertEqual(first["next_offset"], PAGE_CHARS)
        self.assertEqual(recall.execute(id=9, offset=PAGE_CHARS)["observation"], "yyyyy")
        with self.assertRaises(ValueError):
            recall.execute(id=1)

    def test_a_small_window_compacts_sooner_and_the_model_can_recall(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "big.py").write_text("".join(f"value_{i} = '{'v' * 40}'\n" for i in range(400)))
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)

            def recall(messages):
                ids = [int(m) for message in messages for m in re.findall(r"recall_observation\(id=(\d+)\)",
                                                                         str(message.get("content") or ""))]
                return tool("recall_observation", id=ids[0]) if ids else final("NO_CHANGE: nothing elided")

            reads = [tool("read_file", path="big.py", start=start, end=start + 60) for start in range(1, 360, 60)]
            provider = ScriptedProvider(reads + [recall, final("NO_CHANGE: read it")], context=4000)
            result = run_task(temp, "Read big.py", provider=provider, lookup_client=False, self_review=False)
            self.assertGreater(result.usage.get("compactions", 0), 0)
            recalled = next(m["content"] for m in reversed(provider.requests[-1]) if "recall" in m["content"])
            self.assertIn('"status":"recalled"', recalled)
            self.assertIn("value_0 =", recalled)

            plain = ScriptedProvider(list(reads) + [final("NO_CHANGE: read it")])
            (root / "big.py").write_text((root / "big.py").read_text())
            result = run_task(temp, "Read big.py", provider=plain, lookup_client=False, self_review=False)
            self.assertEqual(result.usage.get("compactions", 0), 0)  # 60k characters by default


class LocalizationTests(unittest.TestCase):
    FILES = {
        "server/download.go": ("package server\n\nfunc Download(base string, name string) ([]byte, error) {\n"
                               "\tpath := filepath.Join(base, name)\n\treturn os.ReadFile(path)\n}\n"),
        "server/health.go": "package server\n\nfunc Health() string {\n\treturn \"ok\"\n}\n",
        "app/parse.py": "class Parser:\n    def parse_header(self, value):\n        return value.split(';')\n",
    }

    def index(self, temp):
        root = Path(temp)
        for path, text in self.FILES.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8")
        agent = KidoAgent(root=root, provider=ScriptedProvider([]))
        agent.registry.index.index()
        return agent

    def test_sinks_of_the_named_class_rank_inside_their_function(self):
        evidence = "Path traversal (CWE-22) in the download handler lets a name escape the base directory"
        with tempfile.TemporaryDirectory() as temp:
            agent = self.index(temp)
            try:
                ranked = rank_locations(agent.registry.index, evidence, sinks("Fix it", evidence), limit=8)
                brief = build_repo_brief(agent.registry.workspace, agent.registry.index, "Fix it", evidence,
                                         budget=7000, task_type="security_fix")
            finally:
                agent.close()
        lines = [f"{path}:{line} {detail}" for path, line, detail in ranked]
        sink = next(line for line in lines if line.startswith("server/download.go:4"))
        self.assertIn("Path traversal sink", sink)
        self.assertIn("in Download L3", sink)
        self.assertFalse(any(line.startswith("server/health.go") for line in lines))
        self.assertIn("code typical of path traversal", brief)
        self.assertIn("1. server/download.go", brief)
        self.assertIn("record in update_notes which one", brief)

    def test_bug_reports_get_suspects_and_an_outline_without_sinks(self):
        with tempfile.TemporaryDirectory() as temp:
            agent = self.index(temp)
            try:
                brief = build_repo_brief(agent.registry.workspace, agent.registry.index, "Resolve the issue",
                                         "Parser.parse_header drops quoted values", budget=7000, task_type="bug_fix")
                outline = file_outline(agent.registry.index, ["app/parse.py"])
                plain = build_repo_brief(agent.registry.workspace, agent.registry.index, "Resolve the issue",
                                         "Parser.parse_header drops quoted values")
            finally:
                agent.close()
        self.assertIn("Suspect locations", brief)
        self.assertIn("app/parse.py:2 parse_header", brief)
        self.assertNotIn("sink", brief)
        self.assertIn("Outline of those files", brief)
        self.assertTrue(outline[0].startswith("app/parse.py: class Parser L1"), outline)
        self.assertNotIn("Suspect locations", plain)  # remediation keeps its brief

    def test_one_call_narrows_the_suspects_into_checked_leads(self):
        from kido.agent.narrow import narrow, parse_locations

        reply = json.dumps({"locations": [
            {"path": "server/download.go", "symbol": "Download", "lines": "3-6", "why": "joins an unchecked name"},
            {"path": "server/missing.go", "lines": "1", "why": "not a file"},
            {"path": "server/health.go", "lines": "999", "why": "past the end"}]})
        with tempfile.TemporaryDirectory() as temp:
            agent = self.index(temp)
            agent.provider = ScriptedProvider([reply])
            agent.task_type, agent.narrow_suspects = "security_fix", True
            evidence = "Path traversal (CWE-22) in the download handler lets a name escape the base directory"
            try:
                brief = build_repo_brief(agent.registry.workspace, agent.registry.index, "Fix it", evidence,
                                         budget=7000, task_type="security_fix", narrow=agent._narrow("Fix it", evidence))
                self.assertEqual(parse_locations("no json", agent.registry.index), [])
                self.assertEqual(narrow(agent, "Fix it", evidence, [], []), [])  # nothing to narrow: no call
            finally:
                agent.close()
        self.assertIn("A first reading of the suspects", brief)
        self.assertIn("1. server/download.go:3-6 Download (joins an unchecked name)", brief)
        self.assertNotIn("missing.go", brief)
        self.assertNotIn("health.go:999", brief)
        self.assertLess(brief.index("A first reading"), brief.index("Outline of those files"))
        request = agent.provider.requests[0]
        self.assertIn("filepath.Join(base, name)", request[1]["content"])
        self.assertEqual(agent.usage["narrowing_calls"], 1)
        self.assertEqual(len(agent.provider.requests), 1)


if __name__ == "__main__":
    unittest.main()
