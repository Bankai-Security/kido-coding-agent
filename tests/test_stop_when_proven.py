"""stop_when_proven: no second attempt once the first is fully proven by its own checks."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kido import api
from kido.api import RunResult, proven
from kido.bench.security.__main__ import build_parser, parallel, settings_from

CHANGE = [{"path": "app.py"}]


def result(**overrides):
    base = dict(status="completed", summary="Fixed", changed_files=CHANGE,
                regression_test={"verified": True},
                reproduction_checks=[{"kind": "reproduction"}, {"kind": "bypass"}],
                build_check={"status": "ok"}, test_comparison={"status": "no_new_failures"},
                review={"verdict": "approve"})
    base.update(overrides)
    return _with(RunResult(status=base.pop("status"), summary=base.pop("summary"),
                           changed_files=base.pop("changed_files")), base)


def _with(run, fields):
    for key, value in fields.items():
        setattr(run, key, value)
    return run


class ProvenTests(unittest.TestCase):
    def test_proof_needs_every_check(self):
        self.assertTrue(proven(result(), "security_fix"))
        self.assertTrue(proven(result(reproduction_checks=[{"kind": "reproduction"}]), "bug_fix"))
        for broken in (dict(status="budget_exhausted"), dict(changed_files=[]), dict(regression_test={"verified": False}),
                       dict(reproduction_checks=[{"kind": "reproduction"}]), dict(build_check={"status": "broken"}),
                       dict(test_comparison={"status": "new_failures"})):
            self.assertFalse(proven(result(**broken), "security_fix"), broken)


class SequenceTests(unittest.TestCase):
    def run_attempts(self, first, stop):
        made = []

        def attempt(workspace, number, goal, *args, **kwargs):
            made.append(number)
            run = first if number == 1 else result()
            return run, [], api._attempt_summary(number, run)

        with tempfile.TemporaryDirectory() as root, mock.patch.object(api, "_attempt_run", attempt):
            api._attempts_in_sequence(2, Path(root), [mock.Mock(temperature=0.1)], lambda c, t: {}, None, None, None,
                                      self_review=True, validate_given=None, goal="Fix it",
                                      stop_when_proven=stop, task_type="security_fix")
        return made

    def test_a_proven_first_attempt_ends_the_run_only_when_asked(self):
        self.assertEqual(self.run_attempts(result(), stop=True), [1])
        self.assertEqual(self.run_attempts(result(), stop=False), [1, 2])  # the default cross-checks it
        self.assertEqual(self.run_attempts(result(reproduction_checks=[{"kind": "reproduction"}]), stop=True), [1, 2])

    def test_the_setting_turns_parallel_attempts_off(self):
        with mock.patch.object(api, "_run_attempts", return_value=RunResult(status="completed", summary="")) as run:
            api.run_task(".", "Fix it", provider=mock.Mock(), attempts=2, parallel_attempts=True,
                         stop_when_proven=True, self_review=False)
        self.assertFalse(run.call_args.kwargs["parallel"])
        self.assertTrue(run.call_args.kwargs["stop_when_proven"])


class CliTests(unittest.TestCase):
    def test_flag_is_off_by_default_and_runs_attempts_in_turn(self):
        args = build_parser().parse_args(["patcheval", "--dataset", "d.json", "--out", "o"])
        self.assertFalse(settings_from(args)["stop_when_proven"])
        args = build_parser().parse_args(["patcheval", "--dataset", "d.json", "--out", "o", "--stop-when-proven"])
        settings = settings_from(args)
        self.assertTrue(settings["stop_when_proven"])
        self.assertFalse(settings["parallel_attempts"])
        self.assertFalse(parallel(args))


if __name__ == "__main__":
    unittest.main()
