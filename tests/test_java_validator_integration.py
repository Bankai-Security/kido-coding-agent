"""Run the validator's actual shell scripts on a trusted offline Maven fixture."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.bench.security.modal_backend import ModalBackend
from tests.test_project_checks import archive


class JavaValidatorIntegration(unittest.TestCase):
    def test_compile_and_ordinary_tests_on_baseline_and_candidate(self):
        bash = os.environ.get("KIDO_TEST_BASH") or shutil.which("bash")
        maven = os.environ.get("KIDO_TEST_MAVEN")
        if not bash or not maven:
            self.skipTest("set KIDO_TEST_MAVEN to run with Bash and cached Maven dependencies")

        class Backend(ModalBackend):
            def __init__(self):
                pass

            def image(self, tag):
                return tag

            def _outbound_domains(self, domains):
                return {}

            def _sandbox(self, *args, **kwargs):
                class Sandbox(tempfile.TemporaryDirectory):
                    terminate = tempfile.TemporaryDirectory.cleanup
                return Sandbox()

            def _write(self, sandbox, path, content):
                file = Path(sandbox.name) / Path(path).name
                file.write_bytes(content if isinstance(content, bytes) else content.encode())

            def _run(self, sandbox, script, timeout):
                # Only the transport and the container's /tmp are substituted.
                script = 'export FIXTURE="$(pwd)"\n' + script.replace("/tmp/", '"$FIXTURE"/')
                env = dict(os.environ, PATH=str(Path(maven).parent) + os.pathsep + os.environ["PATH"])
                done = subprocess.run([bash, "-c", script], cwd=sandbox.name, env=env,
                                      timeout=timeout, capture_output=True, text=True)
                return done.returncode, done.stdout, done.stderr

        pom = """<project><modelVersion>4.0.0</modelVersion><groupId>fixture</groupId>
          <artifactId>ordinary</artifactId><version>1</version><properties>
          <maven.compiler.release>17</maven.compiler.release></properties><dependencies>
          <dependency><groupId>junit</groupId><artifactId>junit</artifactId><version>4.13.2</version>
          <scope>test</scope></dependency></dependencies></project>"""
        path = "src/main/java/Adder.java"
        original = "class Adder { static int add(int a, int b) { return a+b; } }"
        source = archive({"pom.xml": pom, ".mvn/maven.config": "-o\n", path: original + "\n",
                          "src/test/java/AdderTest.java": "import org.junit.*; public class AdderTest {"
                          "@Test public void sum() { Assert.assertEquals(5, Adder.add(2,3)); } }"})
        validate = Backend()._validator({"benchmark": "vul4j"}, source, [])
        for expression, status, label in [("b+a", "passed", None), ("a-b", "failed", "Java tests AdderTest"),
                                          ("undefined", "failed", "Java compile")]:
            candidate = (f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{original}\n+"
                         + original.replace("a+b", expression) + "\n")
            result = validate(candidate)
            self.assertEqual(result["status"], status, result)
            if label:
                self.assertEqual(result["check"], label)
