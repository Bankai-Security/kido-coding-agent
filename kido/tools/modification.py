import difflib
import os
import tempfile
from pathlib import Path

from rich.text import Text
from rich.syntax import Syntax
from rich.console import Console

from kido.tools.base import BaseTool


class ChangeManager:
    def __init__(self, workspace, permissions):
        self.workspace = workspace
        self.permissions = permissions
        self.pending = {}
        self.history = []
        # Every applied change, in order, with the on-disk bytes it replaced.
        # Headless callers use it to report a net change set.
        self.journal = []
        self.console = Console()

    def unified_diff(self, path, old, new):
        return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), fromfile=path, tofile=path))

    def propose(self, operation, path, new, expected):
        target = self.workspace.check_modifiable(path)
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        if expected is not None and old != expected:
            raise RuntimeError("File changed since the proposal was prepared")
        diff = self.unified_diff(path, old, new)
        key = f"{len(self.pending) + 1}:{path}"
        self.pending[key] = (operation, path, target, old, new, diff)
        return {"status": "proposed", "change_id": key, "path": path, "diff": diff,
                "added": sum(x.startswith("+") and not x.startswith("+++") for x in diff.splitlines()),
                "removed": sum(x.startswith("-") and not x.startswith("---") for x in diff.splitlines())}

    def apply(self, key):
        if key not in self.pending:
            raise ValueError("Unknown change id")
        operation, path, target, old, new, diff = self.pending.pop(key)
        decision = self.permissions.approve(operation, path, diff)
        if decision != "approved":
            return {"status": "rejected", "path": path}
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        if current != old:
            return {"status": "failed", "path": path, "error": "File changed since preview"}
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.exists()
        before_bytes = target.read_bytes() if existed else None
        if operation == "delete_file":
            target.unlink()
            self.history.append((path, target, old, None))
            self.journal.append({"path": self.workspace.relative(target), "operation": operation, "existed": existed, "before_bytes": before_bytes, "diff": diff})
            return {"status": "applied", "path": path, "diff": diff}
        if before_bytes is not None and b"\r\n" in before_bytes:
            # read_text() normalised CRLF to LF; write the file back in its own style.
            new = new.replace("\r\n", "\n").replace("\n", "\r\n")
        fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".kido-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(new)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
        except Exception:
            try: os.unlink(temp_name)
            except OSError: pass
            raise
        self.history.append((path, target, old, new))
        self.journal.append({"path": self.workspace.relative(target), "operation": operation, "existed": existed, "before_bytes": before_bytes, "diff": diff})
        return {"status": "applied", "path": path, "diff": diff}

    def undo(self):
        if not self.history:
            return {"status": "failed", "error": "No applied change to undo"}
        path, target, old, applied = self.history[-1]
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != applied:
            return {"status": "failed", "path": path, "error": "File changed since Kido applied it"}
        if applied is None or old:
            fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".kido-")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(old); stream.flush(); os.fsync(stream.fileno())
            os.replace(temp_name, target)
        elif not old:
            target.unlink()
        self.history.pop()
        return {"status": "applied", "path": path, "operation": "undo"}


class ModificationTool(BaseTool):
    def __init__(self, changes, name, description, properties, operation):
        self.changes, self.name, self.description = changes, name, description
        self.parameters = {"type": "object", "properties": properties, "required": ["path"]}
        self.operation = operation

    def execute(self, path, content=None, old_text=None, new_text=None, patch=None, edits=None):
        target = self.changes.workspace.check_modifiable(path)
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        if self.operation == "create_file":
            if target.exists(): raise FileExistsError(path)
            new = content or ""
        elif self.operation == "edit_file":
            replacements = edits if edits else [{"old_text": old_text, "new_text": new_text}]
            if not isinstance(replacements, list):
                raise ValueError("edits must be a list of {old_text, new_text}")
            new = old
            for number, item in enumerate(replacements, 1):
                if not isinstance(item, dict):
                    raise ValueError(f"Edit {number} must be an object")
                find, replace = item.get("old_text"), item.get("new_text") or ""
                if not find or find not in new: raise ValueError(f"Edit {number}: existing text not found")
                if new.count(find) != 1: raise ValueError(f"Edit {number}: existing text must match exactly once")
                new = new.replace(find, replace, 1)
        elif self.operation == "delete_file":
            if not target.is_file(): raise FileNotFoundError(path)
            new = ""
        else:
            if not target.exists(): raise FileNotFoundError(path)
            patched = list(difflib.restore(patch.splitlines(True), 2)) if False else None
            # Require a single-file unified patch and apply its hunks strictly.
            lines = old.splitlines(True)
            patch_lines = patch.splitlines(True)
            if len(patch_lines) < 3 or not patch_lines[2].startswith("@@"):
                raise ValueError("Invalid unified diff")
            out, i, j = [], 0, 2
            while j < len(patch_lines):
                hunk = patch_lines[j]
                if not hunk.startswith("@@"):
                    raise ValueError("Invalid patch hunk")
                import re
                m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", hunk)
                if not m: raise ValueError("Invalid hunk header")
                start = int(m.group(1)) - 1
                out.extend(lines[i:start]); i = start; j += 1
                while j < len(patch_lines) and not patch_lines[j].startswith("@@"):
                    row = patch_lines[j]; j += 1
                    if row.startswith(" "):
                        expected = row[1:]
                        if i >= len(lines) or lines[i] != expected: raise ValueError("Patch context mismatch")
                        out.append(lines[i]); i += 1
                    elif row.startswith("-"):
                        expected = row[1:]
                        if i >= len(lines) or lines[i] != expected: raise ValueError("Patch deletion mismatch")
                        i += 1
                    elif row.startswith("+"):
                        out.append(row[1:])
                    elif row.startswith("\\"):
                        continue
                    else: raise ValueError("Invalid patch line")
            out.extend(lines[i:]); new = "".join(out)
        warnings = []
        if self.operation != "delete_file":
            from kido.tools.syntax import check_syntax, format_errors
            relative = self.changes.workspace.relative(target)
            after = check_syntax(relative, new)
            if not after["ok"]:
                before_ok = not target.exists() or check_syntax(relative, old)["ok"]
                if after["hard"] and before_ok:
                    raise ValueError(f"Edit refused: it would make {relative} invalid {after['kind']} ({format_errors(after)}). Nothing was written.")
                if before_ok:
                    warnings = after["errors"]
        proposal = self.changes.propose(self.operation, path, new, old if target.exists() else "")
        result = self.changes.apply(proposal["change_id"])
        if warnings and result.get("status") == "applied":
            result["syntax_warnings"] = warnings
            result["note"] = "The file now looks syntactically unbalanced; fix it before finishing."
        return result
