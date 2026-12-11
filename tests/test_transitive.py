import json
import tempfile
import unittest
from pathlib import Path

from kido.tools.lookups import OfflineLookupClient
from kido.tools.transitive import (ExplainDependencyTool, explain_maven_poms, explain_maven_tree, explain_npm_lock,
                                   explain_poetry_lock, explain_yarn_lock)
from kido.tools.workspace import Workspace

LOCK = {"lockfileVersion": 3, "packages": {
    "": {"name": "app", "dependencies": {"report-kit": "^2.3.0"}},
    "node_modules/report-kit": {"version": "2.3.0", "dependencies": {"chart-helpers": "^1.1.0"}},
    "node_modules/chart-helpers": {"version": "1.1.4", "dependencies": {"lodash": "4.17.15"}},
    "node_modules/chart-helpers/node_modules/lodash": {"version": "4.17.15"},
    "node_modules/lodash": {"version": "4.17.21", "dev": True}}}

YARN = '''# yarn lockfile v1

"report-kit@^2.3.0":
  version "2.3.0"
  dependencies:
    lodash "^4.17.15"

lodash@^4.17.15:
  version "4.17.15"
'''

POETRY = '''[[package]]
name = "requests"
version = "2.19.1"

[package.dependencies]
urllib3 = ">=1.21.1,<1.24"

[[package]]
name = "urllib3"
version = "1.23"
'''

TREE = """[INFO] com.bankai:orders:jar:1.0.0
[INFO] +- org.springframework.boot:spring-boot-starter-web:jar:2.5.0:compile
[INFO] |  +- org.springframework.boot:spring-boot-starter-json:jar:2.5.0:compile
[INFO] |  |  \\- com.fasterxml.jackson.core:jackson-databind:jar:2.12.3:compile
[INFO] |  \\- org.yaml:snakeyaml:jar:1.28:compile
[INFO] \\- junit:junit:jar:4.13.2:test
"""

ROOT_POM = """<project><dependencies>
  <dependency><groupId>com.acme</groupId><artifactId>web</artifactId><version>1.0</version></dependency>
</dependencies></project>"""

WEB_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><version>1.0</version>
  <properties><yaml.version>1.28</yaml.version></properties>
  <dependencies>
    <dependency><groupId>org.yaml</groupId><artifactId>snakeyaml</artifactId><version>${yaml.version}</version></dependency>
    <dependency><groupId>com.acme</groupId><artifactId>optional</artifactId><version>1</version><optional>true</optional></dependency>
  </dependencies></project>"""


class TransitiveTests(unittest.TestCase):
    def test_npm_lock_uses_nested_resolution(self):
        result = explain_npm_lock(json.dumps(LOCK), "lodash")
        self.assertEqual(result["paths"][0], ["report-kit@2.3.0", "chart-helpers@1.1.4", "lodash@4.17.15"])
        self.assertEqual(result["resolved_versions"], ["4.17.15", "4.17.21"])
        self.assertFalse(result["declared_directly"])

    def test_yarn_lock(self):
        result = explain_yarn_lock(YARN, "lodash", {"report-kit": "^2.3.0"})
        self.assertEqual(result["paths"][0], ["report-kit@2.3.0", "lodash@4.17.15"])

    def test_poetry_lock(self):
        result = explain_poetry_lock(POETRY, "urllib3", {"requests": "^2.19"})
        self.assertEqual(result["paths"][0], ["requests@2.19.1", "urllib3@1.23"])

    def test_maven_dependency_tree(self):
        result = explain_maven_tree(TREE, "com.fasterxml.jackson.core:jackson-databind")
        self.assertEqual(result["paths"][0][-1], "com.fasterxml.jackson.core:jackson-databind@2.12.3")
        self.assertEqual(result["paths"][0][0], "org.springframework.boot:spring-boot-starter-web@2.5.0")
        self.assertEqual(explain_maven_tree(TREE, "snakeyaml")["resolved_versions"], ["1.28"])

    def test_maven_pom_walk(self):
        client = OfflineLookupClient({"pom:com.acme:web:1.0": WEB_POM})
        result = explain_maven_poms(ROOT_POM, "org.yaml:snakeyaml", client)
        self.assertTrue(result["approximate"])
        self.assertEqual(result["paths"], [["com.acme:web@1.0", "org.yaml:snakeyaml@1.28"]])

    def test_tool_finds_lockfile(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "package.json").write_text(json.dumps({"dependencies": {"report-kit": "^2.3.0"}}), encoding="utf-8")
            (root / "package-lock.json").write_text(json.dumps(LOCK), encoding="utf-8")
            result = ExplainDependencyTool(Workspace(root)).execute(name="lodash")
            entry = result["results"][0]
            self.assertEqual(entry["manifest"], "package-lock.json")
            self.assertIn("overrides", entry["advice"])
            missing = ExplainDependencyTool(Workspace(root)).execute(name="left-pad")
            self.assertIn("not found", missing["note"])


if __name__ == "__main__":
    unittest.main()
