"""Offline validation planning and baseline/candidate orchestration."""
import io
import tarfile
import unittest
from pathlib import PurePosixPath as Path
from unittest.mock import Mock

from kido.bench.security.modal_backend import ModalBackend
from kido.bench.security.project_checks import Project, changed_paths


def archive(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            raw = content.encode()
            entry.size = len(raw)
            tar.addfile(entry, io.BytesIO(raw))
    return data.getvalue()


def patch(name):
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-old\n+new\n"


class ProjectCheckTests(unittest.TestCase):
    def test_maven_reactor_and_inherited_version(self):
        project = Project(archive({
            "pom.xml": "<project><properties><target>17</target><maven.compiler.release>${target}"
                       "</maven.compiler.release></properties><modules><module>core</module></modules></project>",
            "mvnw": "", "core/pom.xml": "<project/>"}))
        paths = changed_paths(patch("core/src/My File.java"))
        self.assertEqual(paths, [Path("core/src/My File.java")])
        check, = project.java(paths)
        self.assertEqual((check.root, check.image), (".", "maven:3.9-eclipse-temurin-17"))
        self.assertIn("sh ./mvnw -pl core -am", check.command)

    def test_gradle_wrapper_and_module(self):
        project = Project(archive({"service/settings.gradle.kts": 'include(":lib")',
                                   "service/lib/build.gradle.kts": "languageVersion.set(JavaLanguageVersion.of(21))",
                                   "service/gradlew": ""}))
        check, = project.java([Path("service/lib/src/A.java")])
        self.assertEqual((check.root, check.image), ("service", "gradle:8-jdk21"))
        self.assertIn("sh ./gradlew --no-daemon :lib:classes", check.command)

    def test_java_tests_follow_edited_class_and_direct_caller(self):
        source = {
            "src/main/java/model/Parser.java": "package model; class Parser {}",
            "src/main/java/api/Endpoint.java": "package api;\nimport model.Parser;\nclass Endpoint { Parser field; }",
            "src/test/java/model/ParserTest.java": "package model; class ParserTest {}",
            "src/test/java/api/EndpointTest.java": "package api; class EndpointTest {}",
            "src/test/java/model/HiddenTest.java": "package model; class HiddenTest { Parser field; }",
            "src/test/java/other/ParserTest.java": "package other; class ParserTest {}",
        }
        for build, expected in [("pom.xml", "-Dtest=model.ParserTest,api.EndpointTest"),
                                ("build.gradle", "--tests model.ParserTest --tests api.EndpointTest")]:
            with self.subTest(build=build):
                project = Project(archive({**source, build: "<project/>" if build == "pom.xml" else ""}))
                compile_check, tests = project.java([Path("src/main/java/model/Parser.java")],
                                                    ["model.HiddenTest#case1"])
                self.assertFalse(compile_check.java_tests)
                self.assertEqual(tests.java_tests, ("model.ParserTest", "api.EndpointTest"))
                self.assertIn(expected, tests.command)

    def test_java_checks_gate_candidate_test_feedback_on_both_compiles(self):
        backend = object.__new__(ModalBackend)
        source = archive({"pom.xml": "<project/>", "src/main/java/A.java": "class A {}",
                          "src/test/java/ATest.java": "class ATest {}"})
        candidate = patch("src/main/java/A.java")
        validate = backend._validator({"benchmark": "vul4j"}, source, [])
        def check(source, patch, plan, costs):
            failed = bool(patch and plan.java_tests)
            return {"status": "failed" if failed else "passed", "check": plan.label}
        backend._project_check = Mock(side_effect=check)
        self.assertEqual(validate(candidate)["status"], "failed")
        self.assertEqual([(call.args[1], call.args[2].java_tests) for call in backend._project_check.call_args_list],
                         [(None, ()), (candidate, ()), (None, ("ATest",)), (candidate, ("ATest",))])

    def test_java_fallback_uses_ordinary_tests_from_the_changed_module(self):
        project = Project(archive({"core/pom.xml": "<project/>", "util/pom.xml": "<project/>",
                                   "core/src/main/java/A.java": "class A {}",
                                   "core/src/test/java/SmokeTest.java": "class SmokeTest {}",
                                   "core/src/test/java/ExcludedTest.java": "class ExcludedTest {}",
                                   "util/src/test/java/UtilTest.java": "class UtilTest {}"}))
        _, tests = project.java([Path("core/src/main/java/A.java")], ["ExcludedTest#case"])
        self.assertEqual(tests.java_tests, ("SmokeTest",))

    def test_java_success_requires_fresh_non_skipped_junit_results(self):
        project = Project(archive({"pom.xml": "<project/>", "src/main/java/A.java": "class A {}",
                                   "src/test/java/ATest.java": "class ATest {}"}))
        _, plan = project.java([Path("src/main/java/A.java")])
        backend = Mock()
        for report, expected in [("", "unavailable"),
                                 ('<testsuite name="ATest" tests="1" skipped="1">', "unavailable"),
                                 ('<testsuite name="ATest" tests="2" skipped="1">', "passed")]:
            backend._run = Mock(side_effect=[(0, "", ""), (0, "", ""), (0, report, "")])
            backend._outbound_domains.return_value = {}
            result = ModalBackend._project_check(backend, b"fixture", None, plan, [])
            self.assertEqual(result["status"], expected)
            self.assertIn("-delete", backend._run.call_args_list[0].args[1])

    def test_each_language_selects_an_existing_focused_check(self):
        project = Project(archive({"go.mod": "module foo\ngo 1.21", "lib/a_test.go": "",
                                   "setup.py": "", "tests/test_parser.py": "",
                                   "web/package.json": '{"devDependencies":{"jest":"29"}}',
                                   "web/__tests__/parse.js": ""}))
        for language, path, command in [
                ("Go", "lib/a.go", "go test -count=1 ./lib"),
                ("Python", "src/parser.py", "python -m pytest -q -x ./tests/test_parser.py"),
                ("JavaScript", "web/src/parse.js", "./node_modules/.bin/jest --runInBand --runTestsByPath ./__tests__/parse.js")]:
            with self.subTest(language=language):
                check, = project.focused([Path(path)], language)
                self.assertEqual(check.command, command)
        # A Go package without tests still gets compiled; a file outside any module gets nothing.
        check, = project.focused([Path("other/a.go")], "Go")
        self.assertEqual((check.command, check.label), ("go build -o /dev/null ./other", "Go build ./other"))
        self.assertEqual(check.image, "golang:1.21")
        self.assertFalse(Project(archive({"x/a.go": ""})).focused([Path("x/a.go")], "Go"))

    def test_python_import_runtime_and_lock(self):
        project = Project(archive({"src/app/codec.py": "", "tests/test_lifecycle.py": "from app import codec",
                                   "tests/test_unrelated.py": "from other import codec",
                                   ".python-version": "3.10.16", "uv.lock": "",
                                   "pyproject.toml": '[project]\nrequires-python = ">=3.10,<3.11"'}))
        check, = project.focused([Path("src/app/codec.py")], "Python")
        self.assertEqual(check.image, "python:3.10.16")
        self.assertIn("./tests/test_lifecycle.py", check.command)
        self.assertNotIn("unrelated", check.command)
        self.assertIn("uv sync --frozen", check.setup)

    def test_project_fallbacks_without_a_matching_test_file(self):
        project = Project(archive({"go.mod": "module example\ngo 1.21", "pkg/math/math_test.go": "",
                                   "tests/test_lifecycle.py": "", "package.json": '{"scripts":{"test":"node --test"}}'}))
        for language, path, command in [
                ("Go", "cmd/main.go", "go test -count=1 ./cmd ./pkg/..."),
                ("Python", "src/calculate.py", "python -m pytest -q -x"),
                ("JavaScript", "src/calculate.js", "npm test")]:
            plan, = project.focused([Path(path)], language)
            self.assertEqual(plan.command, command)

    def test_js_import_engine_and_workspace_manager(self):
        project = Project(archive({"pnpm-lock.yaml": "", "package.json": '{"packageManager":"pnpm@9.1.0",'
                                   '"engines":{"node":">=18 <20"},"devDependencies":{"vitest":"1"}}',
                                   "lib/package.json": "{}", "lib/src/codec.ts": "",
                                   "lib/tests/lifecycle.spec.ts": "import {read} from '../src/codec.js'"}))
        check, = project.focused([Path("lib/src/codec.ts")], "TypeScript")
        self.assertTrue(check.image.startswith("node:18."))
        self.assertIn("corepack pnpm exec vitest run ./tests/lifecycle.spec.ts", check.command)
        self.assertIn("cd ..", check.setup)
        self.assertIn("pnpm install --frozen-lockfile", check.setup)

    def test_failed_baseline_never_spends_a_correction(self):
        backend = object.__new__(ModalBackend)
        backend._project_check = Mock(return_value={"status": "failed", "diagnostics": "old failure"})
        source = archive({"pom.xml": "<project/>"})
        validate = backend._validator({"benchmark": "vul4j"}, source, [])
        for _ in range(2):
            result = validate(patch("src/A.java"))
            self.assertEqual((result["status"], result["phase"]), ("unavailable", "baseline"))
        backend._project_check.assert_called_once()
        self.assertIsNone(backend._project_check.call_args.args[1])

    def test_patcheval_reuses_clean_archive_and_green_baseline(self):
        backend = object.__new__(ModalBackend)
        source = archive({"go.mod": "go 1.21", "lib/foo_test.go": ""})
        backend.execute = Mock(return_value={"stdout": source, "seconds": 1, "code": 0})
        backend._project_check = Mock(side_effect=[{"status": "passed", "check": "baseline"},
                                                  {"status": "failed", "diagnostics": "foo_test.go:19"},
                                                  {"status": "passed", "check": "Go tests ./lib"}])
        task = {"benchmark": "patcheval", "image": "fixture", "language": "Go", "workdir": "/workspace/project"}
        validate = backend._validator(task, b"agent-export", [])
        candidate = patch("lib/foo.go")
        self.assertEqual(validate(candidate)["diagnostics"], "foo_test.go:19")
        self.assertEqual(validate(candidate)["status"], "passed")
        backend.execute.assert_called_once()
        self.assertEqual([c.args[:2] for c in backend._project_check.call_args_list],
                         [(source, None), (source, candidate), (source, candidate)])
