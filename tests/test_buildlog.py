import unittest

from kido.tools.buildlog import analyze_build_log, digest_evidence, looks_like_build_log, parse_junit_xml

MAVEN = """[INFO] Scanning for projects...
[INFO] --- maven-compiler-plugin:3.11.0:compile (default-compile) @ app ---
[ERROR] COMPILATION ERROR :
[ERROR] /var/jenkins/workspace/PR-12/src/main/java/com/bankai/UserLookup.java:[23,15] cannot find symbol
  symbol:   class PreparedStatment
[ERROR]   UserLookupTest.findsUser:42 expected:<alice> but was:<null>
[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.2.2:test (default-test) on project app: There are test failures.
[INFO] BUILD FAILURE
"""

GRADLE = """> Task :compileJava FAILED
e: /home/ci/app/src/main/kotlin/App.kt: (12, 5): Unresolved reference: foo
FAILURE: Build failed with an exception.
"""

PYTEST = """============================= test session starts ==============================
collected 3 items

tests/test_app.py ..F
FAILED tests/test_app.py::test_status - AssertionError: assert 500 == 200
=========================== 1 failed, 2 passed in 0.12s ===========================
"""

NPM = """> tsc -p .
src/index.ts(4,7): error TS2322: Type 'string' is not assignable to type 'number'.
npm ERR! code ELIFECYCLE
"""

JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.bankai.UserLookupTest" tests="2" failures="1" errors="0">
  <testcase classname="com.bankai.UserLookupTest" name="findsUser" time="0.01">
    <failure message="expected:&lt;alice&gt; but was:&lt;null&gt;">org.opentest4j.AssertionFailedError
	at com.bankai.UserLookupTest.findsUser(UserLookupTest.java:42)</failure>
  </testcase>
  <testcase classname="com.bankai.UserLookupTest" name="other" time="0.01"/>
</testsuite>
"""


class BuildLogTests(unittest.TestCase):
    def test_maven(self):
        report = analyze_build_log(MAVEN)
        self.assertEqual(report["tool"], "maven")
        compile_error = next(e for e in report["errors"] if e["kind"] == "compile")
        self.assertEqual(compile_error["file"], "src/main/java/com/bankai/UserLookup.java")
        self.assertEqual(compile_error["line"], 23)
        self.assertIn("PreparedStatment", compile_error["message"])
        test = next(e for e in report["errors"] if e.get("test") == "UserLookupTest.findsUser")
        self.assertEqual(test["line"], 42)

    def test_gradle_kotlin(self):
        report = analyze_build_log(GRADLE)
        self.assertTrue(any(e.get("line") == 12 and "foo" in e["message"] for e in report["errors"]))

    def test_pytest(self):
        report = analyze_build_log(PYTEST)
        self.assertEqual(report["tool"], "pytest")
        self.assertTrue(any(e.get("file") == "tests/test_app.py" and e.get("test") == "test_status"
                            for e in report["errors"]))

    def test_tsc(self):
        report = analyze_build_log(NPM)
        error = next(e for e in report["errors"] if e.get("file") == "src/index.ts")
        self.assertEqual(error["line"], 4)

    def test_junit_xml(self):
        report = parse_junit_xml(JUNIT, "TEST-x.xml")
        self.assertEqual((report["tests"], report["failed"]), (2, 1))
        errors = report["errors"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["test"], "com.bankai.UserLookupTest.findsUser")
        self.assertIn("alice", errors[0]["message"])

    def test_digest_is_bounded_and_keeps_errors(self):
        log = MAVEN + "[INFO] filler line\n" * 5000
        self.assertTrue(looks_like_build_log(log))
        digest = digest_evidence(log)
        self.assertLess(len(digest), 9000)
        self.assertIn("UserLookup.java", digest)
        self.assertIn("Last lines of the log", digest)

    def test_short_or_plain_evidence_passes_through(self):
        self.assertEqual(digest_evidence("CVE-2021-44228 in log4j-core 2.14.1"), "CVE-2021-44228 in log4j-core 2.14.1")
        self.assertLessEqual(len(digest_evidence("word " * 10000)), 12100)


if __name__ == "__main__":
    unittest.main()
