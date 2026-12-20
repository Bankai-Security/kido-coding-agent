import json
import tempfile
import unittest
from pathlib import Path

from kido.agent.context import (ELIDED_PREFIX, build_repo_brief, compact_history, format_observation,
                                render_tool_catalog)
from kido.agent.engine import KidoAgent
from kido.agent.protocol import AgentProtocol, ProtocolError
from kido.providers.openai_compatible import normalize_endpoint
from kido.tools.project import build_configuration, directory_tree, project_dependencies
from kido.tools.registry import ToolRegistry
from kido.tools.repository import RepositoryIndex
from kido.tools.workspace import Workspace

POM = """<?xml version="1.0"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent>
  <properties>
    <maven.compiler.release>17</maven.compiler.release>
    <log4j.version>2.14.1</log4j.version>
  </properties>
  <dependencies>
    <dependency>
      <groupId>org.apache.logging.log4j</groupId>
      <artifactId>log4j-core</artifactId>
      <version>${log4j.version}</version>
    </dependency>
    <dependency>
      <groupId>junit</groupId>
      <artifactId>junit</artifactId>
      <version>4.13.2</version>
      <scope>test</scope>
    </dependency>
  </dependencies>
</project>
"""

JENKINSFILE = """pipeline {
  agent { label 'pr-container' }
  parameters {
    string(name: 'BANKAI_RUN_ID', defaultValue: '')
  }
  stages {
    stage('Checkout') {
      steps { checkout scm }
    }
    stage('Test') {
      steps {
        sh './mvnw -B -ntp test'
      }
    }
    stage('Publish verification artifact') {
      when { expression { params.BANKAI_RUN_ID } }
      steps { sh 'python3 /opt/bankai/build-oci.py' }
    }
  }
  post { always { junit 'target/surefire-reports/*.xml' } }
}
"""

DOCKERFILE = """FROM maven:3.9.9-eclipse-temurin-17 AS build
COPY . .
RUN ./mvnw -B package
FROM eclipse-temurin:17-jre
USER app
EXPOSE 8080
CMD ["java", "-cp", "app.jar", "com.bankai.HealthApplication"]
"""

WORKFLOW = """name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
"""


def tool(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final(answer="Done"):
    return json.dumps({"action": "final", "answer": answer})


class ScriptedProvider:
    def __init__(self, responses, usage=None):
        self.responses = iter(responses)
        self.requests = []
        self.usage = usage
        self.last_usage = None

    def chat(self, messages, structured=False):
        self.requests.append([dict(m) for m in messages])
        self.last_usage = self.usage
        return next(self.responses)


class RepoFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        java = self.root / "src" / "main" / "java" / "com" / "bankai"
        java.mkdir(parents=True)
        (java / "UserLookup.java").write_text(
            "package com.bankai;\nimport java.sql.Connection;\n\npublic class UserLookup {\n"
            "    public String find(Connection c, String id) throws Exception {\n        return id;\n    }\n}\n",
            encoding="utf-8")
        for i in range(40):
            (java / f"Generated{i}.java").write_text(f"class Generated{i} {{}}\n", encoding="utf-8")
        (self.root / "pom.xml").write_text(POM, encoding="utf-8")
        (self.root / "Jenkinsfile").write_text(JENKINSFILE, encoding="utf-8")
        (self.root / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
        (self.root / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
        workflows = self.root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text(WORKFLOW, encoding="utf-8")
        (self.root / "web").mkdir()
        (self.root / "web" / "package.json").write_text(json.dumps(
            {"scripts": {"test": "jest"}, "dependencies": {"lodash": "4.17.20"}, "devDependencies": {"jest": "^29"}},
            indent=2), encoding="utf-8")
        (self.root / "requirements.txt").write_text("requests==2.25.0  # pinned\nflask>=2.0\n-e .\n", encoding="utf-8")
        (self.root / "build.gradle").write_text("dependencies {\n  implementation 'com.google.guava:guava:30.0-jre'\n}\n",
                                                encoding="utf-8")
        self.workspace = Workspace(self.root)

    def tearDown(self):
        self.temp.cleanup()


class ProjectToolTests(RepoFixture):
    def test_directory_tree_collapses_large_directories(self):
        tree = directory_tree(self.workspace, ".", depth=6)
        self.assertIn("src/", tree)
        self.assertIn("more files", tree)
        self.assertNotIn(".git/", tree)
        shallow = directory_tree(self.workspace, ".", depth=1)
        self.assertRegex(shallow, r"src/ \(\d+ files\)")

    def test_maven_dependencies_resolve_properties(self):
        result = project_dependencies(self.workspace, name="log4j")
        manifest = result["manifests"][0]
        self.assertEqual(manifest["manifest"], "pom.xml")
        self.assertEqual(manifest["java"], "17")
        self.assertIn("spring-boot-starter-parent", manifest["parent"])
        dep = manifest["dependencies"][0]
        self.assertEqual(dep["name"], "org.apache.logging.log4j:log4j-core")
        self.assertEqual(dep["version"], "2.14.1")
        self.assertEqual(dep["version_property"], "log4j.version")
        self.assertEqual(dep["property_line"], 6)
        self.assertEqual(POM.splitlines()[dep["line"] - 1].strip(), "<artifactId>log4j-core</artifactId>")

    def test_other_ecosystems(self):
        manifests = {m["manifest"]: m for m in project_dependencies(self.workspace)["manifests"]}
        self.assertEqual({d["name"] for d in manifests["web/package.json"]["dependencies"]}, {"lodash", "jest"})
        self.assertEqual(manifests["web/package.json"]["scripts"], {"test": "jest"})
        requirements = manifests["requirements.txt"]["dependencies"]
        self.assertEqual([(d["name"], d["version"]) for d in requirements], [("requests", "==2.25.0"), ("flask", ">=2.0")])
        self.assertEqual(manifests["build.gradle"]["dependencies"][0]["name"], "com.google.guava:guava")
        self.assertIn("No matching", project_dependencies(self.workspace, name="nonexistent")["note"])

    def test_build_configuration(self):
        config = build_configuration(self.workspace)
        files = {f["path"]: f for f in config["files"]}
        jenkins = files["Jenkinsfile"]
        self.assertEqual((jenkins["style"], jenkins["agent"]), ("declarative", "pr-container"))
        self.assertEqual(jenkins["parameters"], ["BANKAI_RUN_ID"])
        self.assertEqual([s["name"] for s in jenkins["stages"]], ["Checkout", "Test", "Publish verification artifact"])
        self.assertIn("./mvnw -B -ntp test", jenkins["stages"][1]["steps"][0])
        self.assertTrue(jenkins["stages"][2]["conditional"])
        docker = files["Dockerfile"]
        self.assertEqual([s["image"] for s in docker["stages"]], ["maven:3.9.9-eclipse-temurin-17", "eclipse-temurin:17-jre"])
        self.assertEqual(files[".github/workflows/ci.yml"]["jobs"][0]["runs_on"], "ubuntu-latest")
        self.assertIn("Maven wrapper (./mvnw)", config["build_tooling"])

    def test_repo_brief_is_bounded_and_task_aware(self):
        index = RepositoryIndex(self.workspace)
        try:
            index.index()
            brief = build_repo_brief(self.workspace, index, "Fix CVE-2021-44228 in log4j-core", budget=4000)
        finally:
            index.close()
        self.assertLessEqual(len(brief), 4200)
        self.assertIn("log4j-core 2.14.1", brief)
        self.assertIn("via ${log4j.version} L6", brief)
        self.assertIn("agent pr-container", brief)
        self.assertIn("Test L", brief)
        self.assertIn("FROM maven:3.9.9-eclipse-temurin-17", brief)
        self.assertIn("Java", brief)

    def test_advisory_localization_and_compacted_search_findings(self):
        from kido.agent.context import summarize_call
        (self.workspace.root / "parser.py").write_text("def parse_header(value):\n    return value\n")
        index = RepositoryIndex(self.workspace)
        try:
            index.index()
            brief = build_repo_brief(self.workspace, index, "Fix the vulnerability",
                                     "Malformed input in parse_header")
        finally:
            index.close()
        self.assertIn("parser.py:1 parse_header (matches parse_header)", brief)
        summary = summarize_call("search_code", {"query": "header"}, {"success": True, "result": [
            {"file": "parser.py", "line": 1, "content": "def parse_header(value):"}]})
        self.assertIn("parser.py:1 def parse_header", summary)

    def test_source_lines_and_usages_compete_with_many_declarations(self):
        from kido.agent.context import source_locations
        root = self.workspace.root
        (root / "helpers.py").write_text("".join(f"def header_{i}(): pass\n" for i in range(9)))
        (root / "reader.py").write_text("def read():\n    return decode('header charset strict')\n")
        index = RepositoryIndex(self.workspace)
        try:
            index.index()
            index.db.execute("INSERT INTO refs(path,name,line) VALUES(?,?,?)", ("reader.py", "decode", 2))
            result = source_locations(index, "decode header charset strict")
        finally:
            index.close()
        self.assertTrue(any("reader.py:2" in row and "uses decode" in row for row in result), result)
        self.assertTrue(any("helpers.py:" in row for row in result), result)
        self.assertEqual(sum("reader.py:2" in row for row in result), 1)

    def test_index_covers_jvm_and_build_files(self):
        index = RepositoryIndex(self.workspace)
        try:
            index.index()
            languages = dict(index.db.execute("SELECT path, language FROM files"))
            symbols = {r[0] for r in index.db.execute("SELECT name FROM symbols")}
            overview = index.map()
        finally:
            index.close()
        self.assertEqual(languages["Jenkinsfile"], "Jenkinsfile")
        self.assertEqual(languages["Dockerfile"], "Dockerfile")
        self.assertEqual(languages["pom.xml"], "XML")
        self.assertIn("UserLookup", symbols)
        self.assertIn("find", symbols)
        self.assertNotIn("return", symbols)
        self.assertIn("pom.xml", overview["configuration"])
        self.assertLessEqual(len(json.dumps(overview)), 8000)


class ToolBehaviourTests(RepoFixture):
    def setUp(self):
        super().setUp()
        self.registry = ToolRegistry(self.root, lambda *a: "approve")

    def tearDown(self):
        self.registry.close()
        super().tearDown()

    def test_read_file_ranges(self):
        result = self.registry.execute("read_file", {"path": "pom.xml", "start": 6, "end": 6})["result"]
        self.assertEqual(result["content"], "6:     <log4j.version>2.14.1</log4j.version>")
        whole = self.registry.execute("read_file", {"path": "pom.xml"})["result"]
        self.assertFalse(whole["truncated"])
        self.assertNotIn("1: ", whole["content"])

    def test_search_code_finds_xml_and_jenkinsfile(self):
        hits = self.registry.execute("search_code", {"query": "log4j.version"})["result"]
        self.assertTrue(any(h["file"] == "pom.xml" for h in hits))
        jenkins = self.registry.execute("search_code", {"query": "mvnw", "glob": "Jenkinsfile"})["result"]
        self.assertEqual({h["file"] for h in jenkins}, {"Jenkinsfile"})

    def test_multi_edit_is_atomic(self):
        ok = self.registry.execute("edit_file", {"path": "pom.xml", "edits": [
            {"old_text": "<log4j.version>2.14.1", "new_text": "<log4j.version>2.17.1"},
            {"old_text": "<version>4.13.2</version>", "new_text": "<version>4.13.3</version>"}]})
        self.assertTrue(ok["success"], ok)
        text = (self.root / "pom.xml").read_text(encoding="utf-8")
        self.assertIn("2.17.1", text)
        self.assertIn("4.13.3", text)
        bad = self.registry.execute("edit_file", {"path": "pom.xml", "edits": [
            {"old_text": "2.17.1", "new_text": "2.18.0"}, {"old_text": "not there", "new_text": "x"}]})
        self.assertFalse(bad["success"])
        self.assertIn("2.17.1", (self.root / "pom.xml").read_text(encoding="utf-8"))

    def test_repo_tools_have_distinct_descriptions(self):
        descriptions = [s["function"]["description"] for s in self.registry.get_schemas()]
        self.assertEqual(len(descriptions), len(set(descriptions)))


class ContextTests(unittest.TestCase):
    def test_tool_catalog_is_compact(self):
        with tempfile.TemporaryDirectory() as temp:
            registry = ToolRegistry(temp)
            try:
                schemas = registry.get_schemas()
                catalog = render_tool_catalog(schemas)
            finally:
                registry.close()
        self.assertIn("- read_file(path: string, start?: integer, end?: integer):", catalog)
        self.assertLess(len(catalog), len(json.dumps(schemas, indent=2)) / 2)

    def test_observation_keeps_text_raw(self):
        text = format_observation({"success": True, "result": {"path": "a.py", "content": 'print("hi")\n' * 30}}, 10000)
        self.assertIn('print("hi")\nprint("hi")', text)
        self.assertNotIn('\\"', text)
        cut = format_observation({"success": True, "result": {"content": "x" * 5000}}, 1000)
        self.assertIn("[truncated", cut)
        self.assertLess(len(cut), 1200)

    def test_compaction_elides_old_observations(self):
        messages = [{"role": "system", "content": "s"}] + [{"role": "user", "content": "x" * 1000} for _ in range(6)]
        index = {i: ("read_file", f"sig{i}", f"read_file(f{i}) ok") for i in range(1, 7)}
        dropped = compact_history(messages, index, budget=3000, keep_recent=2)
        self.assertEqual(dropped, ["sig1", "sig2", "sig3", "sig4"])
        self.assertTrue(messages[1]["content"].startswith(ELIDED_PREFIX))
        self.assertEqual(messages[6]["content"], "x" * 1000)
        self.assertEqual(compact_history(messages, index, budget=3000, keep_recent=2), [])


class EngineEfficiencyTests(RepoFixture):
    def test_reread_allowed_after_write_and_usage_counted(self):
        provider = ScriptedProvider([
            tool("read_file", path="pom.xml", start=6, end=6),
            tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1"),
            tool("read_file", path="pom.xml", start=6, end=6),
            final(),
        ], usage={"prompt_tokens": 100, "completion_tokens": 10})
        agent = KidoAgent(root=self.root, provider=provider, permission_prompt=lambda *a: "approve")
        try:
            agent.run("bump log4j")
        finally:
            agent.close()
        self.assertIn("2.17.1", provider.requests[3][-1]["content"])
        self.assertEqual(agent.usage_report()["total_tokens"], 440)
        self.assertFalse(agent.usage_report()["estimated"])

    def test_token_budget_stops_run(self):
        provider = ScriptedProvider([tool("list_directory", path=".")] * 5 + [final()],
                                    usage={"prompt_tokens": 600, "completion_tokens": 0})
        agent = KidoAgent(root=self.root, provider=provider, budget={"max_total_tokens": 1000})
        try:
            outcome = agent.run_structured("explore")
        finally:
            agent.close()
        self.assertEqual(outcome["status"], "budget_exhausted")
        self.assertEqual(len(provider.requests), 2)

    def test_history_compaction_during_run(self):
        reads = [tool("read_file", path="Jenkinsfile", start=i, end=i + 20) for i in range(1, 7)]
        provider = ScriptedProvider(reads + [final()])
        events = []
        agent = KidoAgent(root=self.root, provider=provider, budget={"history_char_budget": 2500})
        try:
            agent.run("read", callback=lambda e, d: events.append(e))
        finally:
            agent.close()
        self.assertIn("context_compacted", events)
        self.assertTrue(any(m["content"].startswith(ELIDED_PREFIX) for m in provider.requests[-1]))


class ProtocolAndProviderTests(unittest.TestCase):
    def test_lenient_parsing(self):
        fenced = 'Sure:\n```json\n{"action": "tool", "tool": "read_file", "arguments": {"path": "a"}}\n```'
        self.assertEqual(AgentProtocol.parse(fenced)["tool"], "read_file")
        prose = 'I will read it. {"action":"final","answer":"done {ok}"} thanks'
        self.assertEqual(AgentProtocol.parse(prose)["answer"], "done {ok}")
        thinking = '<think>{"action":"final","answer":"wrong"}</think>{"action":"final","answer":"right"}'
        self.assertEqual(AgentProtocol.parse(thinking)["answer"], "right")
        stringly = '{"action":"tool","tool":"read_file","arguments":"{\\"path\\": \\"a\\"}"}'
        self.assertEqual(AgentProtocol.parse(stringly)["arguments"], {"path": "a"})
        with self.assertRaises(ProtocolError):
            AgentProtocol.parse("no json here")

    def test_endpoint_normalization(self):
        self.assertEqual(normalize_endpoint("https://openrouter.ai/api/v1"), "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(normalize_endpoint("https://openrouter.ai/api"), "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(normalize_endpoint("http://localhost:1234/"), "http://localhost:1234/v1/chat/completions")
        self.assertEqual(normalize_endpoint("https://x/v1/chat/completions"), "https://x/v1/chat/completions")


if __name__ == "__main__":
    unittest.main()
