"""Symbols, references and syntax checks from tree-sitter grammars (the optional `treesitter` extra)."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kido.tools import treesitter
from kido.tools.repository import RepoTool, RepositoryIndex
from kido.tools.syntax import check_syntax
from kido.tools.workspace import Workspace

HAS_GRAMMARS = all(treesitter.available(path) for path in ("a.java", "a.go", "a.ts", "a.cpp"))

LOOKUP = """package com.bankai.users;

public class UserLookup {
    private final UserRepository repository;

    public User find(String id) {
        User user = repository.load(id);
        return user;
    }
}
"""
REPOSITORY = """package com.bankai.users;

public class UserRepository {
    public User load(String id) {
        return new User(id);
    }
}
"""


def symbols(path, text):
    return [(name, kind, start, end, parent) for name, kind, start, end, _, parent in treesitter.analyze(path, text)["symbols"]]


@unittest.skipUnless(HAS_GRAMMARS, "the treesitter extra is not installed")
class AnalyzeTests(unittest.TestCase):
    def test_java_symbols_have_spans_and_parents(self):
        self.assertEqual(symbols("UserLookup.java", LOOKUP), [
            ("UserLookup", "class", 3, 10, None), ("find", "function", 6, 9, "UserLookup")])

    def test_other_languages(self):
        self.assertIn(("Handle", "function", 3, 3, "Server"),
                      symbols("a.go", "package main\ntype Server struct{}\nfunc (s *Server) Handle(w W) { helper(w) }\n"))
        self.assertIn(("handler", "function", 1, 1, None), symbols("a.ts", "export const handler = (req) => req;\n"))
        self.assertIn(("get", "function", 1, 1, "Api"), symbols("a.ts", "class Api { get(id: string) { return id; } }\n"))
        self.assertIn(("f", "function", 2, 2, None), symbols("a.cpp", "namespace n { class A { void f(); }; }\nvoid n::A::f() {}\n"))

    def test_references_exclude_declarations(self):
        found = treesitter.analyze("UserLookup.java", LOOKUP)["references"]
        self.assertIn(("load", 7), found)
        self.assertIn(("repository", 7), found)
        self.assertNotIn(("find", 6), found)
        self.assertNotIn(("UserLookup", 3), found)

    def test_syntax_errors_are_precise_and_soft(self):
        broken = check_syntax("A.java", "class A { void f() { int x = ; } }\n")
        self.assertFalse(broken["ok"])
        self.assertFalse(broken["hard"])
        self.assertEqual(broken["errors"][0]["line"], 1)
        self.assertTrue(check_syntax("A.java", LOOKUP)["ok"])
        # A language without a grammar keeps the bracket check.
        self.assertIn("never closed", check_syntax("a.kt", "fun f() {\n")["errors"][0]["message"])


@unittest.skipUnless(HAS_GRAMMARS, "the treesitter extra is not installed")
class ThreadTests(unittest.TestCase):
    @unittest.skipUnless(HAS_GRAMMARS, "tree-sitter grammars not installed")
    def test_each_thread_parses_with_its_own_parser(self):
        # A tree-sitter Parser raises "the parser is already in use" when two threads parse with it at once,
        # as parallel attempts do. Each thread needs its own.
        import threading

        mine = treesitter.parser_for("a.java")
        self.assertIs(treesitter.parser_for("b.java"), mine)
        theirs = {}
        thread = threading.Thread(target=lambda: theirs.setdefault("parser", treesitter.parser_for("a.java")))
        thread.start()
        thread.join(10)
        self.assertIsNotNone(theirs["parser"])
        self.assertIsNot(theirs["parser"], mine)

    @unittest.skipUnless(HAS_GRAMMARS, "tree-sitter grammars not installed")
    def test_parsing_at_once_from_many_threads(self):
        from concurrent.futures import ThreadPoolExecutor

        source = LOOKUP * 400
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: treesitter.analyze("UserLookup.java", source), range(32)))
        self.assertTrue(all(results))


class IndexToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        source = self.root / "src"
        source.mkdir()
        (source / "UserLookup.java").write_text(LOOKUP, encoding="utf-8")
        (source / "UserRepository.java").write_text(REPOSITORY, encoding="utf-8")
        (source / "Cache.kt").write_text("class Cache {\n  fun load(key: String) = key\n}\n", encoding="utf-8")
        self.index = RepositoryIndex(Workspace(self.root))
        self.index.index()

    def tearDown(self):
        self.index.close()
        self.temp.cleanup()

    def tool(self, tool, **arguments):
        return RepoTool(self.index, tool).execute(**arguments)

    def test_find_references_lists_real_uses(self):
        result = self.tool("find_references", name="load")
        self.assertEqual(result["uses"], 1)
        self.assertEqual(result["files"], {"src/UserLookup.java": ["7: User user = repository.load(id);"]})
        self.assertIn("src/UserRepository.java:4", result["defined_at"])
        # A name only a file without a grammar mentions falls back to text search.
        self.assertTrue(any(hit["path"] == "src/Cache.kt" for hit in self.tool("find_references", name="Cache")))

    def test_definitions_are_full_bodies(self):
        result = self.tool("get_symbol_definition", name="UserRepository.load")
        self.assertEqual((result["path"], result["start"], result["end"], result["parent"]),
                         ("src/UserRepository.java", 4, 6, "UserRepository"))
        self.assertIn("return new User(id);", result["source"])
        both = self.tool("get_symbol_definition", name="load")
        self.assertEqual(len(both["also_defined"]), 1)
        self.assertEqual([item["name"] for item in self.tool("find_symbol", name="User")], ["UserLookup", "UserRepository"])
        exact = self.tool("find_symbol", name="load")
        self.assertEqual({(item["path"], item.get("parent")) for item in exact},
                         {("src/UserRepository.java", "UserRepository"), ("src/Cache.kt", None)})

    def test_a_newly_installed_grammar_reanalyzes_unchanged_files(self):
        with mock.patch.object(treesitter, "parser_for", return_value=None):
            index = RepositoryIndex(Workspace(self.root))
            index.index(force=True)
            self.assertEqual(index.db.execute("SELECT count(*) FROM refs").fetchone()[0], 0)
        self.assertEqual(index.index()["indexed"], 2)  # the two Java files, now with a parser
        self.assertGreater(index.db.execute("SELECT count(*) FROM refs").fetchone()[0], 0)
        index.close()


class SchemaTests(unittest.TestCase):
    def test_an_older_index_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "app.py").write_text("class App:\n    def run(self):\n        return helper()\n", encoding="utf-8")
            index = RepositoryIndex(Workspace(root))
            path = index.db_path
            index.close()
            old = sqlite3.connect(path)
            old.execute("DROP TABLE symbols")
            old.execute("CREATE TABLE symbols(path TEXT, name TEXT, kind TEXT, start INTEGER, end INTEGER, source TEXT)")
            old.execute("PRAGMA user_version = 1")
            old.commit()
            old.close()
            index = RepositoryIndex(Workspace(root))
            index.index()
            rows = index.db.execute("SELECT name, parent FROM symbols ORDER BY start").fetchall()
            self.assertEqual(rows, [("App", None), ("run", "App")])
            self.assertIn(("helper",), index.db.execute("SELECT name FROM refs").fetchall())
            index.close()


if __name__ == "__main__":
    unittest.main()
