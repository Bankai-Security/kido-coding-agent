import tempfile
import unittest
from pathlib import Path

from kido.tools.workspace import Workspace
from kido.tools.permissions import PermissionManager
from kido.tools.modification import ChangeManager, ModificationTool


class ModificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = Workspace(self.root)
        self.manager = ChangeManager(self.workspace, PermissionManager(lambda *args: "approve"))

    def tearDown(self):
        self.manager.index.close() if hasattr(self.manager, "index") else None
        self.temp.cleanup()

    def tool(self, name, op):
        return ModificationTool(self.manager, name, name, {"path": {"type": "string"}}, op)

    def test_create_edit_and_undo(self):
        created = self.tool("create_file", "create_file").execute(path="new.py", content="one\n")
        self.assertEqual(created["status"], "applied")
        edited = self.tool("edit_file", "edit_file").execute(path="new.py", old_text="one", new_text="two")
        self.assertEqual(edited["status"], "applied")
        self.assertEqual((self.root / "new.py").read_text(), "two\n")
        self.assertEqual(self.manager.undo()["status"], "applied")
        self.assertEqual((self.root / "new.py").read_text(), "one\n")

    def test_create_refuses_overwrite_and_applies_patch(self):
        file = self.root / "x.py"
        file.write_text("before\n")
        with self.assertRaises(FileExistsError):
            self.tool("create_file", "create_file").execute(path="x.py", content="replacement")
        patch = "--- x.py\n+++ x.py\n@@ -1 +1 @@\n-before\n+after\n"
        result = self.tool("apply_patch", "apply_patch").execute(path="x.py", patch=patch)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(file.read_text(), "after\n")

    def test_rejection_and_stale_detection(self):
        mgr = ChangeManager(self.workspace, PermissionManager(lambda *args: "reject"))
        proposal = mgr.propose("create_file", "x.py", "x", "")
        self.assertEqual(mgr.apply(proposal["change_id"])["status"], "rejected")
        file = self.root / "x.py"
        file.write_text("external")
        proposal = self.manager.propose("edit_file", "x.py", "model", "external")
        file.write_text("changed")
        self.assertEqual(self.manager.apply(proposal["change_id"])["status"], "failed")

    def test_escape_and_protected_path(self):
        with self.assertRaises(PermissionError):
            self.workspace.check_modifiable("../outside.py")
        with self.assertRaises(PermissionError):
            self.workspace.check_modifiable(".env")

    def test_undo_preserves_external_edit(self):
        self.tool("create_file", "create_file").execute(path="x.py", content="kido")
        (self.root / "x.py").write_text("user edit")
        self.assertEqual(self.manager.undo()["status"], "failed")
        self.assertEqual((self.root / "x.py").read_text(), "user edit")


if __name__ == "__main__":
    unittest.main()
