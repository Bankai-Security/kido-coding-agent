import tempfile
import unittest
from pathlib import Path

from kido.tools.registry import ToolRegistry


class TestTools(unittest.TestCase):

    def setUp(self):

        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

        (self.root / "main.py").write_text(
            "def main():\n    print('Hello')",
            encoding="utf-8"
        )

        self.registry = ToolRegistry(self.root)

    def tearDown(self):
        self.registry.close()
        self.temp.cleanup()

    def test_list_directory(self):

        result = self.registry.execute(
            "list_directory",
            {"path": "."}
        )

        self.assertTrue(result["success"])

        self.assertIn(
            {"name": "main.py", "type": "file"},
            result["result"]
        )

    def test_read_file(self):

        result = self.registry.execute(
            "read_file",
            {"path": "main.py"}
        )

        self.assertTrue(result["success"])

        self.assertIn(
            "def main()",
            result["result"]["content"]
        )

    def test_search_files(self):

        result = self.registry.execute(
            "search_files",
            {"pattern": "*.py"}
        )

        self.assertEqual(
            result["result"],
            ["main.py"]
        )

    def test_search_code(self):

        result = self.registry.execute(
            "search_code",
            {"query": "def main"}
        )

        self.assertTrue(result["success"])
        self.assertEqual(
            result["result"][0]["line"], 1
        )

    def test_workspace_boundary(self):

        result = self.registry.execute(
            "read_file",
            {"path": "../../secret.txt"}
        )

        self.assertFalse(result["success"])

    def test_unknown_tool(self):

        result = self.registry.execute(
            "unknown_tool"
        )

        self.assertFalse(result["success"])


if __name__ == "__main__":
    unittest.main()
