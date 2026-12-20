"""Long runs: the token cap counts cache reads at their weight, exploration ends in a first fix, and notes are
saved before compaction removes what was read."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.engine import CACHE_READ_WEIGHT, EXPLORE_NOTE, EXPLORE_STEPS, NOTES_NOTE, KidoAgent
from kido.agent.context import ELIDED_PREFIX
from kido.api import run_task


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class CachedProvider:
    """Scripted replies, each reported as 20,000 prompt tokens of which 18,000 were cache reads."""

    def __init__(self, responses, prompt=20000, cached=18000):
        self.responses = iter(responses)
        self.requests = []
        self.usage = {"prompt_tokens": prompt, "completion_tokens": 500, "cache_read_tokens": cached, "cost": 0.0005}
        self.last_usage = None

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        self.last_usage = dict(self.usage)
        return next(self.responses)


def reads(count):
    return [tool("read_file", path="app.py", start=1, end=n) for n in range(1, count + 1)]


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text("\n".join(f"line_{n} = {n}" for n in range(1, 60)) + "\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def notes_sent(self, provider, note):
        return [i for i, request in enumerate(provider.requests) if any(m.get("content") == note for m in request)]


class TokenCapTests(RepoCase):
    def test_cache_reads_count_at_their_weight(self):
        # 26 calls of 20,500 tokens is 533k in full: the old cap stopped here. Weighted, 26 calls count 3,800
        # each (2,000 fresh + 1,800 cached + 500 out), about 99k, well under the cap.
        provider = CachedProvider(reads(26) + [final("Nothing to change"), final("Nothing to change")])
        result = run_task(self.root, "Explain app.py", provider=provider, lookup_client=False, self_review=False,
                          budget={"max_total_tokens": 500000, "max_steps": 40})
        self.assertNotEqual(result.status, "budget_exhausted")
        self.assertGreater(result.usage["total_tokens"], 500000)
        self.assertEqual(result.usage["budget_tokens"],
                         int(result.usage["total_tokens"] - result.usage["cache_read_tokens"] * (1 - CACHE_READ_WEIGHT)))

    def test_uncached_tokens_still_count_in_full(self):
        provider = CachedProvider(reads(30), cached=0)
        result = run_task(self.root, "Explain app.py", provider=provider, lookup_client=False, self_review=False,
                          budget={"max_total_tokens": 100000, "max_steps": 40})
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(len(provider.requests), 5)  # 5 x 20,500 passes 100k


class ExploreTests(RepoCase):
    def test_long_exploration_is_asked_for_a_first_fix_once(self):
        provider = CachedProvider(reads(EXPLORE_STEPS + 3) + [final("NO_CHANGE: none"), final("NO_CHANGE: none")])
        run_task(self.root, "Fix the bug", provider=provider, lookup_client=False, self_review=False,
                 budget={"max_steps": 40})
        self.assertEqual(self.notes_sent(provider, EXPLORE_NOTE)[0], EXPLORE_STEPS)  # the request for step 16
        self.assertEqual(sum(1 for m in provider.requests[-1] if m.get("content") == EXPLORE_NOTE), 1)

    def test_no_nudge_once_something_was_edited(self):
        edit = tool("edit_file", path="app.py", old_text="line_1 = 1", new_text="line_1 = 0")
        provider = CachedProvider([edit] + reads(EXPLORE_STEPS + 2) + [final("Done"), final("Done")])
        run_task(self.root, "Fix the bug", provider=provider, lookup_client=False, self_review=False,
                 budget={"max_steps": 40})
        self.assertEqual(self.notes_sent(provider, EXPLORE_NOTE), [])

    def test_interactive_runs_are_not_nudged(self):
        provider = CachedProvider(reads(EXPLORE_STEPS + 2) + [final("It sets numbered names.")])
        agent = KidoAgent(root=self.root, provider=provider, budget={"max_steps": 40})
        try:
            agent.run("What does app.py do?")
        finally:
            agent.close()
        self.assertEqual(self.notes_sent(provider, EXPLORE_NOTE), [])


class NotesBeforeCompactionTests(RepoCase):
    def test_asked_for_notes_before_old_output_is_removed(self):
        provider = CachedProvider(reads(12) + [final("Nothing to change"), final("Nothing to change")])
        result = run_task(self.root, "Explain app.py", provider=provider, lookup_client=False, self_review=False,
                          budget={"max_steps": 40, "history_char_budget": 6000})
        asked = self.notes_sent(provider, NOTES_NOTE)
        compactions = result.usage.get("compactions", 0)
        self.assertTrue(asked)
        self.assertGreaterEqual(compactions, 1)
        # Asked once per round of compaction, not on every step.
        times = sum(1 for m in provider.requests[-1] if m.get("content") == NOTES_NOTE)
        self.assertTrue(1 <= times <= compactions + 1, (times, compactions))
        # The first request comes before anything was removed, so the notes can still use it.
        first = provider.requests[asked[0]]
        self.assertFalse(any(str(m.get("content", "")).startswith(ELIDED_PREFIX) for m in first))


if __name__ == "__main__":
    unittest.main()
