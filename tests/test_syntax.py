import tempfile
import unittest
from pathlib import Path

from kido.tools.policy import EditPolicy
from kido.tools.registry import ToolRegistry
from kido.tools.syntax import check_jenkinsfile, check_syntax

POM = """<project>
  <dependencies>
    <dependency><artifactId>log4j-core</artifactId><version>2.14.1</version></dependency>
  </dependencies>
</project>
"""


class CheckSyntaxTests(unittest.TestCase):
    def test_hard_formats(self):
        self.assertTrue(check_syntax("pom.xml", POM)["ok"])
        broken = check_syntax("pom.xml", POM.replace("</version>", "</versoin>"))
        self.assertFalse(broken["ok"])
        self.assertTrue(broken["hard"])
        self.assertEqual(broken["errors"][0]["line"], 3)
        self.assertFalse(check_syntax("package.json", '{"a": 1,}')["ok"])
        self.assertFalse(check_syntax("pyproject.toml", "[project\nname='x'")["ok"])
        self.assertFalse(check_syntax("app.py", "def f(:\n  pass\n")["ok"])

    def test_soft_formats_are_warnings(self):
        result = check_syntax("A.java", "class A {\n  void f() { System.out.println(\"}\"); \n}\n")
        self.assertFalse(result["ok"])
        self.assertFalse(result["hard"])
        # Brackets inside strings and comments do not count.
        self.assertTrue(check_syntax("A.java", 'class A { String s = "{"; // }\n}\n')["ok"])
        self.assertTrue(check_syntax("b.js", "const t = `${a}`; /* ( */\n")["ok"])

    def test_unknown_files_pass(self):
        self.assertTrue(check_syntax("README.md", "# (unbalanced")["ok"])

    def test_jenkinsfile_structure(self):
        self.assertTrue(check_jenkinsfile("pipeline { agent any\n stages { stage('A') { steps { echo 'x' } } } }\n")["ok"])
        self.assertFalse(check_jenkinsfile("pipeline { agent any }\n")["ok"])
        self.assertFalse(check_jenkinsfile("echo 'no pipeline'\n")["ok"])
        self.assertFalse(check_jenkinsfile("pipeline { stages { stage('A') { steps { echo 'x' } }\n")["ok"])


class EditHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "pom.xml").write_text(POM, encoding="utf-8")
        (self.root / "A.java").write_text("class A {\n}\n", encoding="utf-8")
        policy = EditPolicy.for_mode("remediation")
        self.registry = ToolRegistry(self.root, permission_prompt=policy.approver(), policy=policy)

    def tearDown(self):
        self.registry.close(purge=True)
        self.temp.cleanup()

    def test_breaking_a_hard_format_is_refused(self):
        result = self.registry.execute("edit_file", {"path": "pom.xml", "old_text": "</version>", "new_text": "</ver>"})
        self.assertFalse(result["success"])
        self.assertIn("Nothing was written", result["error"])
        self.assertEqual((self.root / "pom.xml").read_text(encoding="utf-8"), POM)

    def test_valid_edit_applies(self):
        result = self.registry.execute("edit_file", {"path": "pom.xml", "old_text": "2.14.1", "new_text": "2.17.1"})
        self.assertTrue(result["success"])
        self.assertIn("2.17.1", (self.root / "pom.xml").read_text(encoding="utf-8"))

    def test_soft_problem_is_written_with_warning(self):
        result = self.registry.execute("edit_file", {"path": "A.java", "old_text": "}", "new_text": "  void f() {\n}"})
        self.assertTrue(result["success"])
        self.assertTrue(result["result"]["syntax_warnings"])

    def test_invalid_pipeline_proposal_is_refused(self):
        result = self.registry.execute("propose_pipeline_change",
                                       {"path": "Jenkinsfile", "content": "pipeline { agent any }\n",
                                        "reason": "fix"})
        self.assertFalse(result["success"])


if __name__ == "__main__":
    unittest.main()
