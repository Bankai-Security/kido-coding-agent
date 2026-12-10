import tempfile
import unittest
from pathlib import Path

from kido.tools.workspace import Workspace
from kido.tools.repository import RepositoryIndex, ContextManager


class RepositoryIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "app.py").write_text("import os\n\nclass App:\n    def run(self):\n        return 1\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        (self.root / "ignored.py").write_text("secret_symbol = 1", encoding="utf-8")
        self.index = RepositoryIndex(Workspace(self.root))

    def tearDown(self):
        self.index.close()
        self.temp.cleanup()

    def test_incremental_symbols_search_and_context(self):
        self.assertEqual(self.index.index()["indexed"], 1)
        self.assertEqual(self.index.index()["indexed"], 0)
        self.assertEqual(self.index.db.execute("SELECT name FROM symbols").fetchone()[0], "App")
        self.assertTrue(self.index.search("run"))
        self.assertIn("app.py", ContextManager(self.index, budget=2000).retrieve("App run"))
        self.assertIsNone(self.index.db.execute("SELECT path FROM files WHERE path='ignored.py'").fetchone())

    def test_changed_and_deleted_files(self):
        self.index.index()
        (self.root / "app.py").write_text("def changed():\n    pass\n", encoding="utf-8")
        self.assertEqual(self.index.index()["indexed"], 1)
        (self.root / "app.py").unlink()
        self.assertEqual(self.index.index()["deleted"], 1)


if __name__ == "__main__":
    unittest.main()
