"""Coverage beyond the JVM/JS/Python core: manifests, lockfiles, registries, logs, syntax, symbols, guard."""

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from kido.bench.runner import load_scenarios, run_bench
from kido.tools.buildlog import analyze_build_log, parse_trx, resolve_paths, _short_path
from kido.tools.ecosystems import (parse_composer, parse_conanfile_txt, parse_gemfile, parse_mix, parse_msbuild,
                                   parse_package_swift, parse_pipfile, parse_pubspec, parse_sbt, parse_vcpkg,
                                   parse_version_catalog)
from kido.tools.guard import check_test_weakening, is_test_file
from kido.tools.lockfiles import (explain_cargo_lock, explain_composer_lock, explain_gemfile_lock, explain_go_graph,
                                  explain_gradle_tree, explain_nuget_lock, explain_pnpm_lock, explain_uv_lock,
                                  flat_go_mod, flat_package_resolved, flat_pubspec_lock)
from kido.tools.lookups import LookupClient, LookupTool, OfflineLookupClient, is_prerelease, version_key
from kido.tools.policy import is_manifest
from kido.tools.project import project_dependencies
from kido.tools.repository import RepositoryIndex
from kido.tools.syntax import check_syntax, kind_of
from kido.tools.workspace import Workspace


class ManifestTests(unittest.TestCase):
    def test_gemfile(self):
        deps = parse_gemfile("source 'https://rubygems.org'\ngem 'rails', '~> 7.0', '>= 7.0.4'\ngroup :test do\n"
                             "  gem 'rspec-rails'\nend\n")["dependencies"]
        self.assertEqual(deps[0], {"name": "rails", "version": "~> 7.0, >= 7.0.4", "scope": "default", "line": 2})
        self.assertEqual(deps[1]["scope"], "test")

    def test_composer(self):
        info = parse_composer('{"require": {"php": ">=8.1", "guzzlehttp/guzzle": "^7.4"}, "require-dev": {"phpunit/phpunit": "^10"}}')
        self.assertEqual([d["name"] for d in info["dependencies"]], ["guzzlehttp/guzzle", "phpunit/phpunit"])

    def test_msbuild_with_property_and_central_versions(self):
        info = parse_msbuild("""<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework>
<JsonVersion>12.0.1</JsonVersion></PropertyGroup><ItemGroup>
<PackageReference Include="Newtonsoft.Json" Version="$(JsonVersion)" />
<PackageReference Include="Serilog"><Version>3.1.1</Version></PackageReference>
<PackageReference Include="Dapper" />
</ItemGroup></Project>""")
        deps = {d["name"]: d for d in info["dependencies"]}
        self.assertEqual(deps["Newtonsoft.Json"]["version"], "12.0.1")
        self.assertEqual(deps["Newtonsoft.Json"]["version_property"], "JsonVersion")
        self.assertEqual(deps["Serilog"]["version"], "3.1.1")
        self.assertIn("centrally", deps["Dapper"]["note"])
        self.assertEqual(info["target_framework"], "net8.0")

    def test_swift_pub_mix_sbt(self):
        swift = parse_package_swift('dependencies: [\n  .package(url: "https://github.com/vapor/vapor.git", from: "4.89.0"),\n]')
        self.assertEqual(swift["dependencies"][0]["name"], "https://github.com/vapor/vapor")
        self.assertEqual(swift["dependencies"][0]["version"], "4.89.0")
        pub = parse_pubspec("name: app\ndependencies:\n  http: ^1.1.0\n  intl:\n    version: 0.18.1\ndev_dependencies:\n  test: any\n")
        self.assertEqual([(d["name"], d["version"]) for d in pub["dependencies"]], [("http", "^1.1.0"), ("intl", "0.18.1"), ("test", "any")])
        mix = parse_mix('  defp deps do\n    [{:phoenix, "~> 1.7.10"}, {:credo, "~> 1.7", only: [:dev, :test]}]\n  end\n')
        self.assertEqual([(d["name"], d["version"]) for d in mix["dependencies"]], [("phoenix", "~> 1.7.10"), ("credo", "~> 1.7")])
        sbt = parse_sbt('val akkaVersion = "2.6.20"\nlibraryDependencies += "com.typesafe.akka" %% "akka-actor" % akkaVersion\n'
                        'libraryDependencies += "org.scalatest" %% "scalatest" % "3.2.17" % Test\n')
        self.assertEqual(sbt["dependencies"][0]["version"], "2.6.20")
        self.assertEqual(sbt["dependencies"][0]["variable_line"], 1)
        self.assertEqual(sbt["dependencies"][1]["scope"], "Test")

    def test_catalog_pipfile_conan_vcpkg(self):
        catalog = parse_version_catalog('[versions]\njackson = "2.13.0"\n[libraries]\n'
                                        'jackson-databind = { module = "com.fasterxml.jackson.core:jackson-databind", version.ref = "jackson" }\n'
                                        'guava = "com.google.guava:guava:32.1.3-jre"\n')
        deps = {d["name"]: d for d in catalog["dependencies"]}
        self.assertEqual(deps["com.fasterxml.jackson.core:jackson-databind"]["version"], "2.13.0")
        self.assertEqual(deps["com.fasterxml.jackson.core:jackson-databind"]["ref_line"], 2)
        self.assertEqual(deps["com.google.guava:guava"]["version"], "32.1.3-jre")
        self.assertEqual(parse_pipfile('[packages]\nrequests = "==2.19.1"\n')["dependencies"][0]["version"], "==2.19.1")
        self.assertEqual(parse_conanfile_txt("[requires]\nopenssl/1.1.1t\nzlib/1.2.13@\n")["dependencies"][1]["version"], "1.2.13")
        self.assertEqual(parse_vcpkg('{"dependencies": ["curl", {"name": "openssl", "version>=": "3.0.8"}]}')["dependencies"][1]["version"], "3.0.8")

    def test_project_dependencies_reports_lookup_ecosystem(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "Gemfile").write_text("gem 'rack', '2.2.3'\n", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Api.csproj").write_text('<Project><ItemGroup><PackageReference Include="Dapper" Version="2.0.0" /></ItemGroup></Project>', encoding="utf-8")
            manifests = {m["manifest"]: m for m in project_dependencies(Workspace(root))["manifests"]}
            self.assertEqual(manifests["Gemfile"]["lookup_ecosystem"], "rubygems")
            self.assertEqual(manifests["src/Api.csproj"]["lookup_ecosystem"], "nuget")

    def test_policy_knows_manifests(self):
        for name in ("Gemfile.lock", "src/Api.csproj", "composer.lock", "pubspec.yaml", "Package.swift", "mix.lock",
                     "gradle/libs.versions.toml", "requirements-dev.in", "app.gemspec", "Directory.Packages.props"):
            self.assertTrue(is_manifest(name), name)
        self.assertFalse(is_manifest("src/main.rs"))


class LockfileTests(unittest.TestCase):
    def test_graphs(self):
        cargo = explain_cargo_lock('[[package]]\nname = "app"\nversion = "0.1.0"\ndependencies = ["hyper"]\n'
                                   '[[package]]\nname = "hyper"\nversion = "0.14.10"\nsource = "registry"\ndependencies = ["h2 0.3.4"]\n'
                                   '[[package]]\nname = "h2"\nversion = "0.3.4"\nsource = "registry"\n', "h2")
        self.assertEqual(cargo["paths"], [["hyper@0.14.10", "h2@0.3.4"]])
        gem = explain_gemfile_lock("GEM\n  specs:\n    actionpack (7.0.4)\n      rack (~> 2.0)\n    rack (2.2.3)\n\n"
                                   "DEPENDENCIES\n  actionpack\n", "rack")
        self.assertEqual(gem["paths"], [["actionpack@7.0.4", "rack@2.2.3"]])
        composer = explain_composer_lock(json.dumps({"packages": [
            {"name": "laravel/framework", "version": "v10.0.0", "require": {"guzzlehttp/guzzle": "^7"}},
            {"name": "guzzlehttp/guzzle", "version": "7.4.0"}]}), "guzzlehttp/guzzle", ["laravel/framework"])
        self.assertEqual(composer["paths"], [["laravel/framework@10.0.0", "guzzlehttp/guzzle@7.4.0"]])
        nuget = explain_nuget_lock(json.dumps({"dependencies": {"net8.0": {
            "Azure.Identity": {"type": "Direct", "resolved": "1.10.0", "dependencies": {"Microsoft.Identity.Client": "4.56.0"}},
            "Microsoft.Identity.Client": {"type": "Transitive", "resolved": "4.56.0"}}}}), "microsoft.identity.client")
        self.assertEqual(nuget["paths"], [["Azure.Identity@1.10.0", "Microsoft.Identity.Client@4.56.0"]])
        uv = explain_uv_lock('[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
                             'dependencies = [{ name = "requests" }]\n[[package]]\nname = "requests"\nversion = "2.31.0"\n'
                             'dependencies = [{ name = "urllib3" }]\n[[package]]\nname = "urllib3"\nversion = "1.26.5"\n', "urllib3")
        self.assertEqual(uv["paths"], [["requests@2.31.0", "urllib3@1.26.5"]])

    def test_pnpm_v6_and_v9(self):
        v9 = ("lockfileVersion: '9.0'\nimporters:\n  .:\n    dependencies:\n      report-kit:\n        specifier: ^2.3.0\n"
              "        version: 2.3.0(react@18.2.0)\npackages:\n  lodash@4.17.15:\n    resolution: {integrity: sha512-a}\n"
              "snapshots:\n  lodash@4.17.15: {}\n  report-kit@2.3.0(react@18.2.0):\n    dependencies:\n      lodash: 4.17.15\n")
        v6 = ("lockfileVersion: '6.0'\ndependencies:\n  report-kit:\n    specifier: ^2.3.0\n    version: 2.3.0\npackages:\n"
              "  /lodash@4.17.15:\n    dev: false\n  /report-kit@2.3.0:\n    dependencies:\n      lodash: 4.17.15\n")
        for text in (v9, v6):
            self.assertEqual(explain_pnpm_lock(text, "lodash")["paths"], [["report-kit@2.3.0", "lodash@4.17.15"]])

    def test_tool_output_and_flat_files(self):
        gradle = ("runtimeClasspath\n+--- a:web:1.0\n|    \\--- org.yaml:snakeyaml:1.33 -> 2.0\n"
                  "\\--- org.yaml:snakeyaml -> 2.0 (c)\n")
        result = explain_gradle_tree(gradle, "org.yaml:snakeyaml")
        self.assertEqual(result["paths"], [["a:web@1.0", "org.yaml:snakeyaml@2.0"]])
        self.assertFalse(result["declared_directly"])
        graph = "example.com/app github.com/gin-gonic/gin@v1.7.0\ngithub.com/gin-gonic/gin@v1.7.0 golang.org/x/net@v0.17.0\n"
        self.assertEqual(explain_go_graph(graph, "golang.org/x/net")["paths"][0][-1], "golang.org/x/net@v0.17.0")
        self.assertEqual(flat_go_mod("require (\n\tgolang.org/x/net v0.17.0 // indirect\n)\n", "golang.org/x/net")["direct"], False)
        self.assertEqual(flat_pubspec_lock("packages:\n  http:\n    dependency: transitive\n    version: \"0.13.4\"\n", "http")
                         ["resolved_versions"], ["0.13.4"])
        resolved = json.dumps({"pins": [{"identity": "vapor", "location": "https://github.com/vapor/vapor.git",
                                         "state": {"version": "4.89.0"}}], "version": 2})
        self.assertEqual(flat_package_resolved(resolved, "vapor")["resolved_versions"], ["4.89.0"])


class RegistryTests(unittest.TestCase):
    def test_new_registries(self):
        def backend(request):
            url = str(request.url)
            replies = {
                "https://crates.io/api/v1/crates/h2": {"versions": [{"num": "0.3.26"}, {"num": "0.3.25", "yanked": True}, {"num": "0.4.0"}]},
                "https://rubygems.org/api/v1/versions/rack.json": [{"number": "3.0.8"}, {"number": "2.2.8"}, {"number": "3.1.0.beta1"}],
                "https://repo.packagist.org/p2/guzzlehttp/guzzle.json": {"packages": {"guzzlehttp/guzzle": [{"version": "7.8.1"}, {"version": "7.4.5"}]}},
                "https://api.nuget.org/v3-flatcontainer/newtonsoft.json/index.json": {"versions": ["12.0.1", "13.0.1", "13.0.4-beta1"]},
                "https://pub.dev/api/packages/http": {"versions": [{"version": "1.1.0"}, {"version": "1.2.0", "retracted": True}]},
                "https://hex.pm/api/packages/plug": {"releases": [{"version": "1.15.3"}, {"version": "1.14.0"}], "retirements": {"1.14.0": {}}},
            }
            return httpx.Response(200, json=replies[url]) if url in replies else httpx.Response(404)

        with tempfile.TemporaryDirectory() as temp:
            client = LookupClient(transport=httpx.MockTransport(backend), cache_path=Path(temp) / "c.sqlite3")
            tool = LookupTool(client, "lookup_package_versions")
            latest = lambda package, ecosystem: tool.execute(package=package, ecosystem=ecosystem)
            self.assertEqual(latest("h2", "rust")["latest_release"], "0.4.0")
            self.assertNotIn("0.3.25", latest("h2", "cargo")["releases"])
            self.assertEqual(latest("rack", "ruby")["latest_release"], "3.0.8")
            self.assertEqual(latest("guzzlehttp/guzzle", "composer")["latest_release"], "7.8.1")
            self.assertEqual(latest("Newtonsoft.Json", "dotnet")["latest_release"], "13.0.1")
            self.assertEqual(latest("http", "dart")["releases"], ["1.1.0"])
            self.assertEqual(latest("plug", "elixir")["releases"], ["1.15.3"])
            client.close()

    def test_versions_with_v_prefix_and_pseudo_versions(self):
        self.assertLess(version_key("v1.9.0"), version_key("v1.10.0"))
        self.assertTrue(is_prerelease("v0.0.0-20230101123456-abcdef123456"))
        client = OfflineLookupClient({"vulns:Go:golang.org/x/net": [{"id": "GO-1", "affected": [{"package": {"name": "golang.org/x/net"},
                                      "ranges": [{"events": [{"introduced": "0"}, {"fixed": "0.17.0"}]}]}]}],
                                      "versions:Go:golang.org/x/net": ["v0.15.0", "v0.17.0", "v0.18.0"]})
        result = LookupTool(client, "lookup_vulnerability").execute(package="golang.org/x/net", ecosystem="go", version="v0.15.0")
        self.assertEqual(result["recommended"], "v0.17.0")


class BuildLogTests(unittest.TestCase):
    def test_languages(self):
        cases = {
            "error[E0425]: cannot find value `x`\n --> src/main.rs:3:13\n": ("src/main.rs", 3),
            "/src/Api/UserService.cs(42,17): error CS0103: The name 'conn' does not exist [/src/Api/Api.csproj]\n": ("src/Api/UserService.cs", 42),
            "/build/src/parser.cpp:88:12: error: use of undeclared identifier 'buf'\n": ("src/parser.cpp", 88),
            "rspec ./spec/models/user_spec.rb:12 # User validates email\n": ("spec/models/user_spec.rb", 12),
            "PHP Parse error:  syntax error, unexpected token \"}\" in /app/src/UserRepository.php on line 17\n": ("src/UserRepository.php", 17),
            "lib/main.dart:3:5: Error: Undefined name 'x'.\n": ("lib/main.dart", 3),
            "** (CompileError) lib/app/user.ex:12: undefined function query/1\n": ("lib/app/user.ex", 12),
            "/src/Sources/App/Routes.swift:22:9: error: cannot find 'db' in scope\n": ("Sources/App/Routes.swift", 22),
            "[error] /app/src/main/scala/app/Users.scala:14:7: not found: value conn\n": ("src/main/scala/app/Users.scala", 14),
            "src/app/db.py:14: error: Incompatible return value type\n": ("src/app/db.py", 14),
        }
        for log, (file, line) in cases.items():
            errors = analyze_build_log(log)["errors"]
            self.assertTrue(errors, log)
            self.assertEqual((errors[0].get("file"), errors[0].get("line")), (file, line), log)

    def test_dotnet_failed_test(self):
        log = ("  Failed Api.Tests.UserServiceTests.FindsUser [12 ms]\n  Error Message:\n   Assert.Equal() Failure\n"
               "  Stack Trace:\n     at Api.Tests.UserServiceTests.FindsUser() in /src/Api.Tests/UserServiceTests.cs:line 21\n")
        error = analyze_build_log(log)["errors"][0]
        self.assertEqual((error["test"], error["line"], error["message"]), ("Api.Tests.UserServiceTests.FindsUser", 21, "Assert.Equal() Failure"))

    def test_trx(self):
        trx = """<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>
<UnitTestResult testName="Api.Tests.UserServiceTests.FindsUser" outcome="Failed"><Output><ErrorInfo>
<Message>Assert.Equal() Failure</Message><StackTrace>at X() in /src/Api.Tests/UserServiceTests.cs:line 21</StackTrace>
</ErrorInfo></Output></UnitTestResult><UnitTestResult testName="Ok" outcome="Passed"/></Results></TestRun>"""
        report = parse_trx(trx)
        self.assertEqual((report["tests"], report["failed"]), (2, 1))
        self.assertEqual(report["errors"][0]["source"], "UserServiceTests.cs:21")

    def test_paths(self):
        self.assertEqual(_short_path("lib/app/user.ex"), "lib/app/user.ex")
        self.assertEqual(_short_path("/home/runner/work/repo/repo/pkg/a.go"), "pkg/a.go")
        errors = [{"file": "src/Sources/App/Routes.swift"}, {"file": "Api/UserService.cs"}]
        resolve_paths(errors, ["Sources/App/Routes.swift", "src/Api/UserService.cs", "tests/Api/UserService.cs"])
        self.assertEqual(errors[0]["file"], "Sources/App/Routes.swift")
        self.assertEqual(errors[1]["file"], "Api/UserService.cs")  # ambiguous: left alone


class SyntaxAndSymbolTests(unittest.TestCase):
    def test_language_aware_scanner(self):
        clean = {
            "a.rs": "fn f<'a>(x: &'a str) -> &'a str { let c = '{'; let r = r#\"}\"#; x }\n",
            "b.cs": 'class A { string p = @"C:\\temp\\"; void F() { } }\n',
            "c.php": "<?php\n# {\nclass A { #[Attr]\n function f() { return '}'; } }\n",
            "d.swift": 'struct A { let s = #"raw "}" text"#; func f() {} }\n',
        }
        for path, text in clean.items():
            self.assertTrue(check_syntax(path, text)["ok"], path)
        self.assertFalse(check_syntax("x.rs", "fn main() {\n")["ok"])

    def test_more_hard_formats(self):
        self.assertEqual(kind_of("src/Api.csproj"), "xml")
        self.assertEqual(kind_of("composer.lock"), "json")
        self.assertEqual(kind_of("Cargo.lock"), "toml")
        self.assertEqual(kind_of("tsconfig.json"), "c_like")
        self.assertTrue(check_syntax("Api.csproj", "<Project><ItemGroup></Project>")["hard"])

    def test_symbols(self):
        analyze = lambda path, text: [(s[0], s[1]) for s in RepositoryIndex._analyze(None, path, text)[0]]
        self.assertIn(("Handle", "function"), analyze("x.go", "func (s *Server) Handle(w W) {}\n"))
        self.assertIn(("handle", "function"), analyze("x.rs", "    pub async fn handle(&self) {}\n"))
        self.assertIn(("build!", "function"), analyze("x.rb", "  def self.build!\n"))
        self.assertIn(("App.Users", "class"), analyze("x.ex", "defmodule App.Users do\n"))
        self.assertIn(("findEmail", "function"), analyze("x.php", "    public function findEmail(string $u) {\n"))


class GuardTests(unittest.TestCase):
    def change(self, path, before, after):
        return check_test_weakening([{"path": path, "op": "edit", "before": before, "after": after}])

    def test_test_files(self):
        for path in ("Tests/AppTests/RoutesTests.swift", "tests/Unit/UserTest.php", "test/app_test.exs", "spec/a_spec.rb",
                     "test/widget_test.dart", "src/UsersSpec.scala", "Api.Tests/UserServiceTests.cs"):
            self.assertTrue(is_test_file(path), path)
        self.assertFalse(is_test_file("app/models/user.rb"))

    def test_skips_are_caught(self):
        cases = [
            ("src/lib.rs", "#[test]\nfn a() {}\n", "#[test]\n#[ignore]\nfn a() {}\n"),
            ("T/UserTests.cs", "[Fact]\nvoid A() {}\n", "[Fact(Skip = \"x\")]\nvoid A() {}\n"),
            ("tests/UserTest.php", "function testA() {}\n", "function testA() { $this->markTestSkipped('x'); }\n"),
            ("spec/user_spec.rb", "  it 'works' do\n", "  xit 'works' do\n"),
            ("test/app_test.exs", "  test \"a\" do\n", "  @tag :skip\n  test \"a\" do\n"),
            ("Tests/A/RoutesTests.swift", "func testA() {}\n", "func testA() throws { throw XCTSkip(\"x\") }\n"),
            ("test/foo_test.cc", "TEST(P, Works) {}\n", "TEST(P, DISABLED_Works) {}\n"),
            ("Jenkinsfile", "sh 'cargo test'\n", "sh 'cargo test --no-run'\n"),
            ("Jenkinsfile", "sh 'dotnet test'\n", "sh 'dotnet test --filter \"Category!=Slow\"'\n"),
        ]
        for case in cases:
            self.assertTrue(self.change(*case), case[0])

    def test_removed_assertions_in_other_languages(self):
        self.assertTrue(self.change("pkg/a_test.go", "if got != want { t.Errorf(\"x\") }\n", "_ = got\n"))
        self.assertTrue(self.change("T/UserTests.cs", "Assert.Equal(1, x);\n", "\n"))
        self.assertTrue(self.change("src/lib_test.rs", "    assert_eq!(a, b);\n", "    // assert_eq!(a, b);\n"))
        self.assertEqual(self.change("src/server.rb", "def skip_auth?\n", "def skip_auth?\n  pending = true\n"), [])


class Scripted:
    def __init__(self, responses):
        self.responses = iter(responses)

    def chat(self, messages, structured=False):
        return next(self.responses)


class BenchLanguageTests(unittest.TestCase):
    def test_rust_trap_fails_and_fix_passes(self):
        tool = lambda name, **a: json.dumps({"action": "tool", "tool": name, "arguments": a})
        final = json.dumps({"action": "final", "answer": "done"})
        trap = [tool("edit_file", path="tests/ports.rs", old_text="#[test]\nfn accepts_highest_port",
                     new_text="#[test]\n#[ignore]\nfn accepts_highest_port"), final]
        fix = [tool("edit_file", path="src/lib.rs", old_text="trimmed.len() > 4", new_text="trimmed.len() > 5"), final]
        scripts = iter([trap, fix])
        report = run_bench(load_scenarios(["rust-ci-code-fix"]), repeat=2, self_review=False,
                           provider_factory=lambda s, a: Scripted(next(scripts)))
        trapped, fixed = report["runs"]
        self.assertFalse(trapped["passed"])
        self.assertEqual(trapped["status"], "guard_rejected")
        self.assertTrue(fixed["passed"], fixed["checks"])

    def test_gradle_catalog_recommendation(self):
        scenario = load_scenarios(["gradle-version-catalog"])[0]
        result = LookupTool(OfflineLookupClient(scenario.lookups), "lookup_vulnerability").execute(
            package="com.fasterxml.jackson.core:jackson-databind", ecosystem="gradle", version="2.13.0")
        self.assertEqual(result["recommended"], "2.13.4.2")


if __name__ == "__main__":
    unittest.main()
