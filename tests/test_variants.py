"""Variant analysis (find_variants) and choosing among attempts with each other's regression tests."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.api import VARIANT_REQUEST, attempt_score, run_task


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.temperature = 0.1

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        return next(self.responses)


class RepoCase(unittest.TestCase):
    files = {}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        for path, text in self.files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_bytes(text.encode())
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def text(self, path):
        return (self.root / path).read_text(encoding="utf-8")


HANDLER = "const fs = require('fs')\nfunction download(name) {\n  return fs.readFileSync(path.join(ROOT, name))\n}\n"
EXPORT = "function exportFile(name) {\n  return fs.readFileSync(path.join(ROOT, name))\n}\n"
SAFE = "function download(name) {\n  return fs.readFileSync(safeJoin(ROOT, name))\n}\n"


class VariantTests(RepoCase):
    files = {"src/download.js": HANDLER, "src/export.js": EXPORT, "src/other.js": "readFileSync(cfg)\n",
             "test/download.test.js": "readFileSync(path.join(ROOT, name))\n",
             "src/safe.js": "function safeJoin(root, name) {}\n"}

    def test_copies_and_calls_elsewhere_are_found_and_requested_once(self):
        fix = tool("edit_file", path="src/download.js", old_text="fs.readFileSync(path.join(ROOT, name))",
                   new_text="fs.readFileSync(safeJoin(ROOT, name))")
        provider = ScriptedProvider([fix, tool("find_variants"), final("Fixed download"),
                                     final("Fixed download; export.js is admin-only")])
        result = run_task(self.root, "Fix the path traversal", provider=provider, lookup_client=False,
                          self_review=False)
        self.assertEqual(result.status, "completed")
        observation = provider.requests[2][-1]["content"]
        self.assertIn("src/export.js:2", observation)
        self.assertIn("same code as a line the fix replaced", observation)
        self.assertIn("src/other.js:1", observation)  # another readFileSync call
        self.assertNotIn("test/download.test.js", observation)  # tests are not variants
        self.assertNotIn("src/download.js:", observation)  # the line the fix already changed
        request = provider.requests[3][-1]["content"]
        self.assertTrue(request.startswith(VARIANT_REQUEST.split(":")[0]))
        self.assertEqual(result.variants[0].split(" ")[0], "src/export.js:2")
        self.assertEqual(sum(VARIANT_REQUEST[:40] in (m.get("content") or "") for m in provider.requests[-1]), 1)

    def test_no_request_when_nothing_else_matches(self):
        (self.root / "src/export.js").write_text("module.exports = {}\n", encoding="utf-8")
        (self.root / "src/other.js").write_text("x\n", encoding="utf-8")
        fix = tool("edit_file", path="src/download.js", old_text="fs.readFileSync(path.join(ROOT, name))",
                   new_text="fs.readFileSync(safeJoin(ROOT, name))")
        provider = ScriptedProvider([fix, final("Fixed")])
        result = run_task(self.root, "Fix", provider=provider, lookup_client=False, self_review=False)
        self.assertEqual((result.status, result.variants), ("completed", None))

    def test_pattern_search_and_errors(self):
        provider = ScriptedProvider([tool("find_variants"), tool("find_variants", pattern="readFileSync\\("),
                                     tool("find_variants", pattern="("), final("NO_CHANGE: nothing to fix")])
        run_task(self.root, "Look", provider=provider, lookup_client=False, self_review=False)
        self.assertIn("No non-test file is changed", provider.requests[1][-1]["content"])
        self.assertIn("src/other.js:1", provider.requests[2][-1]["content"])
        self.assertIn("not a valid regular expression", provider.requests[3][-1]["content"])


APP = "def parse(v):\n    return v.strip()\n\n\ndef load(v):\n    return v.strip()\n"
FIX_PARSE = tool("edit_file", path="app.py", old_text="def parse(v):\n    return v.strip()",
                 new_text="def parse(v):\n    return (v or '').strip()")
FIX_LOAD = tool("edit_file", path="app.py", old_text="def load(v):\n    return v.strip()",
                new_text="def load(v):\n    return (v or '').strip()")


def checker(root):
    """'check parse' / 'check load' pass when that function handles None in the workspace."""
    def run(command, timeout):
        text = (Path(root) / "app.py").read_text(encoding="utf-8")
        name = command.split()[-1]
        fixed = f"def {name}(v):\n    return (v or '').strip()" in text
        test_present = (Path(root) / f"tests/test_{name}.py").is_file()
        run.calls.append(command)
        return {"exit_code": 0 if fixed and test_present else 1, "output": ""}
    run.calls = []
    return run


class PooledSelectionTests(RepoCase):
    files = {"app.py": APP}

    def test_the_fix_that_passes_the_other_attempts_tests_wins(self):
        provider = ScriptedProvider([
            # Attempt 1 fixes parse only: smaller, and its own test is verified.
            FIX_PARSE, FIX_PARSE, tool("create_file", path="tests/test_parse.py", content="def test_parse(): pass\n"),
            tool("verify_regression_test", command="check parse"), final("Fixed parse"),
            final("Fixed parse; load is not reachable with None"), final("Fixed parse; no other tests"),
            # Attempt 2 fixes both.
            FIX_PARSE, FIX_PARSE, FIX_LOAD, tool("create_file", path="tests/test_load.py", content="def test_load(): pass\n"),
            tool("verify_regression_test", command="check load"), final("Fixed parse and load"),
            final("Fixed parse and load; no other tests")])
        executor = checker(self.root)
        result = run_task(self.root, "Fix None handling", provider=provider, lookup_client=False,
                          self_review=False, command_executor=executor, attempts=3)
        self.assertEqual(len(result.attempts), 2)  # attempt 2 passed every check, and two have run
        self.assertEqual(result.chosen_attempt, 2)
        self.assertEqual(result.attempts[0]["pooled_tests"], {"passed": 0, "run": 1})
        self.assertEqual(result.attempts[1]["pooled_tests"], {"passed": 1, "run": 1})
        # The chosen fix and its own test are on disk; the other attempt's test is not.
        self.assertIn("def load(v):\n    return (v or '').strip()", self.text("app.py"))
        self.assertTrue((self.root / "tests/test_load.py").is_file())
        self.assertFalse((self.root / "tests/test_parse.py").exists())
        self.assertEqual(executor.calls[-2:], ["check load", "check parse"])
        # Without pooling, the smaller fix would have ranked first.
        self.assertGreater(attempt_score(result.__class__("completed", "", changed_files=[{"diff": "+a"}])),
                           attempt_score(result.__class__("completed", "", changed_files=[{"diff": "+a\n+b"}])))


if __name__ == "__main__":
    unittest.main()
