"""navigate: precise definition, references and types from each language's own analyzer."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kido.tools.navigation import (GoBackend, NavigateTool, PythonBackend, TypeScriptBackend, _column,
                                   _identifier_at, available_backends)
from kido.tools.workspace import Workspace


class FakeBackend:
    extensions = {".py"}

    def __init__(self, root):
        self.root = root
        self.calls = []

    def run(self, action, file, line, column):
        self.calls.append((action, line, column))
        return [(str(Path(self.root) / "util.py"), 1, ""), ("/usr/lib/python3/os.py", 10, "os.path")], ""


class Repo(unittest.TestCase):
    files = {}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        for name, text in self.files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def tool(self, backends):
        return NavigateTool(Workspace(self.root), backends)


class ToolTests(Repo):
    files = {"util.py": "def clean(value):\n    return value\n", "app.py": "import util\n\n\nx = util.clean(1)\n",
             "notes.txt": "clean\n"}

    def test_finds_the_column_and_names_locations_inside_and_outside_the_repository(self):
        tool = self.tool([FakeBackend])
        result = tool.execute("definition", "app.py", 4, "clean")
        self.assertEqual(tool.loaded[FakeBackend].calls, [("definition", 4, 9)])
        self.assertEqual(result["locations"], ["util.py:1: def clean(value):", "(outside the repository) os.path"])

    def test_a_nearby_line_is_accepted(self):
        tool = self.tool([FakeBackend])
        tool.execute("references", "app.py", 2, "clean")
        self.assertEqual(tool.loaded[FakeBackend].calls[0][1], 4)

    def test_failures_say_what_to_use_instead(self):
        tool = self.tool([FakeBackend])
        self.assertIn("find_symbol", tool.execute("definition", "notes.txt", 1, "clean")["error"])
        self.assertIn("not on line 1", tool.execute("definition", "util.py", 1, "missing")["error"])
        with self.assertRaises(ValueError):
            tool.execute("rename", "app.py", 4, "clean")

    def test_whole_identifiers_only(self):
        self.assertEqual(_column("x = cleaned + clean(1)", "clean"), 14)
        self.assertIsNone(_column("cleaner()", "clean"))
        self.assertEqual(_column("const $el = el", "el"), 12)

    def test_go_qualified_names(self):
        self.assertEqual(_identifier_at("", 1, "func (r *codec.Reader) Next() int\nNext reads."), "Reader.Next")
        self.assertEqual(_identifier_at("", 1, "func (s Set[T]) Add(v T)"), "Set.Add")
        self.assertEqual(_identifier_at("", 1, "func codec.Decode(s string) (int, error)"), "Decode")
        self.assertEqual(_identifier_at("", 1, "type Reader struct{}"), "Reader")


@unittest.skipUnless(PythonBackend.available(), "needs pip install jedi")
class PythonTests(Repo):
    files = {"pkg/__init__.py": "", "pkg/util.py": "def clean(value):\n    '''Strip a value.'''\n    return value\n\n\n"
             "class Box:\n    def clean(self):\n        return 1\n",
             "app.py": "from pkg.util import clean, Box\n\nprint(clean(' x '))\nBox().clean()\n"}

    def test_definition_references_and_type_tell_same_named_methods_apart(self):
        tool = self.tool([PythonBackend])
        self.assertEqual(tool.execute("definition", "app.py", 3, "clean")["locations"], ["pkg/util.py:1: def clean(value):"])
        self.assertEqual(tool.execute("definition", "app.py", 4, "clean")["locations"], ["pkg/util.py:7: def clean(self):"])
        references = tool.execute("references", "pkg/util.py", 1, "clean")["locations"]
        self.assertIn("app.py:3: print(clean(' x '))", references)
        self.assertNotIn("app.py:4: Box().clean()", references)
        self.assertIn("Strip a value.", tool.execute("type", "app.py", 3, "clean")["type"])


@unittest.skipUnless(GoBackend.available(), "needs gopls")
class GoTests(Repo):
    files = {"go.mod": "module example.com/nav\n\ngo 1.22\n",
             "codec/decode.go": "package codec\n\n// Decode turns text into a value.\nfunc Decode(s string) (int, error) {\n"
                                "\treturn len(s), nil\n}\n\ntype Reader struct{}\n\nfunc (r *Reader) Next() int { return 1 }\n",
             "main.go": 'package main\n\nimport "example.com/nav/codec"\n\nfunc main() {\n\tn, _ := codec.Decode("x")\n'
                        "\t_ = n\n\t_ = (&codec.Reader{}).Next()\n}\n"}

    def test_definition_references_and_type(self):
        tool = self.tool([GoBackend])
        self.assertEqual(tool.execute("definition", "main.go", 8, "Next")["locations"],
                         ["codec/decode.go:10: func (r *Reader) Next() int { return 1 }"])
        self.assertEqual(tool.execute("references", "main.go", 6, "Decode")["locations"],
                         ["codec/decode.go:4: func Decode(s string) (int, error) {", 'main.go:6: n, _ := codec.Decode("x")'])
        self.assertIn("Decode turns text into a value.", tool.execute("type", "main.go", 6, "Decode")["type"])


def typescript_works():
    if not TypeScriptBackend.available():
        return False
    with tempfile.TemporaryDirectory() as temp:
        (Path(temp) / "a.ts").write_text("const a = 1;\n")
        try:
            TypeScriptBackend(temp).run("type", Path(temp) / "a.ts", 1, 6)
            return True
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return False


@unittest.skipUnless(typescript_works(), "needs node and the typescript package (5 or 6)")
class TypeScriptTests(Repo):
    files = {"lib/a.ts": "export function clean(v: string): string {\n  return v.trim();\n}\n",
             "lib/b.ts": "import { clean } from './a';\nconst out = clean(' x ');\n"
                         "export class Other { clean() { return out; } }\n"}

    def test_definition_references_and_type(self):
        tool = self.tool([TypeScriptBackend])
        self.assertEqual(tool.execute("definition", "lib/b.ts", 2, "clean")["locations"],
                         ["lib/a.ts:1: export function clean(v: string): string {"])
        references = tool.execute("references", "lib/a.ts", 1, "clean")["locations"]
        self.assertIn("lib/b.ts:2: const out = clean(' x ');", references)
        self.assertNotIn("lib/b.ts:3: export class Other { clean() { return out; } }", references)
        self.assertIn("clean(v: string): string", tool.execute("type", "lib/b.ts", 2, "clean")["type"])


class RegistryTests(unittest.TestCase):
    def test_registered_only_when_an_analyzer_is_installed(self):
        from kido.tools.registry import ToolRegistry
        with tempfile.TemporaryDirectory() as temp:
            registry = ToolRegistry(temp)
            self.assertEqual("navigate" in registry.tools, bool(available_backends()))
            self.assertIn("definition", json.dumps(registry.tools["navigate"].parameters)
                          if "navigate" in registry.tools else "definition")


if __name__ == "__main__":
    unittest.main()
