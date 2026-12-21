"""Reading the advisory as the fix's specification: named code, listed cases, vagueness, and coverage."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.agent.advisory import listed_cases, named_code, render, uncovered
from kido.agent import playbooks
from kido.api import run_task
from kido.tools.regression import stand_ins

DBUS = ("python-dbusmock before version 0.15.1 AddTemplate() D-Bus method call or "
        "DBusTestCase.spawn_server_template() method could be tricked into executing malicious code if an "
        "attacker supplies a .pyc file.")


def declared_in(table):
    return lambda name: table.get(name, [])


class ReadingTests(unittest.TestCase):
    def test_named_code_is_what_the_repository_declares(self):
        table = {"AddTemplate": ["dbusmock/mockobject.py:120"], "spawn_server_template": ["dbusmock/testcase.py:40"]}
        names = named_code(DBUS, declared_in(table))
        self.assertEqual([n for n, _ in names], ["AddTemplate", "spawn_server_template"])
        self.assertEqual(names[1][1], ["dbusmock/testcase.py:40"])
        # Versions, file types and prose are never taken for code, even when something like them is declared.
        self.assertEqual(named_code("fixed in 0.15.1, see notes.md and the method", declared_in({"method": ["x:1"]})), [])

    def test_listed_cases_keep_examples_and_alternatives(self):
        helm = ("When either the Helm client or SDK is used to save a chart whose name includes a relative path, the "
                "chart is saved outside its directory. This includes dependencies.")
        cases = listed_cases(helm)
        self.assertTrue(any("either the Helm client or SDK" in c for c in cases))
        self.assertIn("This includes dependencies", cases)
        grafana = listed_cases("An admin can place DSN delimiters in fields such as the database name. Fixed in 6.5.")
        self.assertEqual(grafana, ["An admin can place DSN delimiters in fields such as the database name"])
        request = listed_cases("allows a bypass via a cross-protocol redirect (HTTP to HTTPS, or HTTPS to HTTP)")
        self.assertEqual(len(request), 1)
        self.assertTrue(listed_cases("The lookup happens with helm install|upgrade|template or the SDK."))
        self.assertEqual(listed_cases("A plain sentence. Another one."), [])

    def test_render_names_code_cases_and_asks_for_alternatives_when_vague(self):
        text = render(DBUS, declared_in({"AddTemplate": ["a.py:1"]}))
        self.assertIn("Code it names, declared here: AddTemplate (a.py:1)", text)
        self.assertNotIn("at least two different mechanisms", text)
        vague = render("Improper Access Control in GitHub repository ikus060/rdiffweb prior to 2.5.5.", declared_in({}))
        self.assertIn("names no code in this repository", vague)
        self.assertIn("at least two different mechanisms", vague)
        self.assertEqual(render("", declared_in({})), "")

    def test_uncovered_matches_whole_names_only(self):
        table = {"Save": ["pkg/chartutil/save.go:10"], "SaveDir": ["pkg/chartutil/save.go:80"]}
        text = "Calling `Save` or `SaveDir` on a chart"
        self.assertEqual(uncovered(text, declared_in(table), ["func TestSaveDirRejects(t) { SaveDir(c, dir) }"]),
                         ["Save"])
        self.assertEqual(uncovered(text, declared_in(table), ["Save(c, dir); SaveDir(c, dir)"]), [])


class StandInTests(unittest.TestCase):
    def test_stand_in_modules_are_recognised(self):
        self.assertTrue(stand_ins("cd /w && PYTHONPATH=/tmp/stubs:. python tests/runtests.py x"))
        self.assertTrue(stand_ins("import sys, types\nsys.modules['tornado'] = types.ModuleType('tornado')\n"))
        self.assertTrue(stand_ins("NODE_PATH=/tmp/fake node t.js"))
        self.assertFalse(stand_ins("PYTHONPATH=. python -m pytest", "PYTHONPATH=/workspace/django python x"))
        self.assertFalse(stand_ins("if sys.modules['x'] == y: pass", "assert 'a' in sys.modules"))


class PlaybookTests(unittest.TestCase):
    def test_a_crash_advisory_gets_the_denial_of_service_playbook(self):
        text = ("Versions below 6.4.0 have a denial of service vulnerability via an invalid Cookie header. Submitting "
                "an invalid cookie will cause the node process to error out.")
        self.assertIn("Denial of service (crash)", [title for title, _ in playbooks.select(text)])
        self.assertNotIn("Denial of service (crash)", [t for t, _ in playbooks.select("The app crashes on start")])

    def test_open_redirect_reaches_every_redirecting_handler(self):
        body = dict(playbooks.select("open redirect"))["Open redirect"]
        self.assertIn("trailing-slash", body)


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer):
    return json.dumps({"action": "final", "answer": answer})


class Provider:
    def __init__(self, script):
        self.script, self.requests, self.temperature, self.model = iter(script), [], 0.1, "m"

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        return next(self.script, final("Done"))


APP = ("def safe(name):\n    return name\n\n\ndef load_template(name):\n    return open('templates/' + name).read()\n")


class GateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text(APP, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def run_fix(self, check_script):
        def run(command, timeout):
            fixed = "rsplit" in (self.root / "app.py").read_text(encoding="utf-8")
            return {"exit_code": 0 if fixed or "kido-checks" not in command else 1, "output": ""}

        provider = Provider([
            tool("run_command", command="python /tmp/kido-checks/reproduce.py"),
            tool("edit_file", path="app.py", old_text="    return name\n",
                 new_text="    return name.rsplit('/', 1)[-1]\n"),
            tool("add_check", kind="reproduction", script=check_script, run="python {script}", filename="repro.py"),
            final("Fixed safe()"), final("Fixed safe()"), final("Fixed safe()")])
        result = run_task(self.root, "Path traversal: safe() and load_template() accept ../ in a name.",
                          provider=provider, lookup_client=False, self_review=False, command_executor=run,
                          task_type="security_fix", narrow=False, shrink=False)
        sent = [m.get("content") or "" for request in provider.requests for m in request]
        return result, sent

    def test_the_brief_reads_the_advisory_and_the_gate_asks_about_untested_named_code(self):
        result, sent = self.run_fix("from app import safe\nassert safe('../x') == 'x'\n")
        self.assertEqual(result.status, "completed")
        self.assertTrue(any("Code it names, declared here: safe (app.py:1); load_template (app.py:5)" in s
                            for s in sent))
        asked = [s for s in sent if "none of your saved checks or tests calls it" in s]
        self.assertEqual(len(asked), 1)  # asked once
        self.assertIn("names load_template,", asked[0])

    def test_no_question_when_the_checks_call_every_named_function(self):
        _, sent = self.run_fix("from app import safe, load_template\nassert safe('../x') == 'x'\n")
        self.assertFalse(any("none of your saved checks or tests calls" in s for s in sent))


if __name__ == "__main__":
    unittest.main()
