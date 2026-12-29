"""revert_changes: abandon a fix that did not work and start the next hypothesis from clean files.

Stacking edits on a wrong fix tends to end in a half-working change. This tool puts Kido's changed files
back to the bytes they had before the run (created files are removed), through the same permission check
as any edit, and remembers why each approach was abandoned so later steps do not try it again.
"""

from kido.tools.base import BaseTool

MAX_REASON_CHARS = 400

GUIDANCE = """When a fix fails: if the reproduction or tests still fail after a fix and a correction or two, the
hypothesis is probably wrong. Do not keep stacking edits on it. Record under Tried what it showed, call
revert_changes with that reason, and work from a different explanation of the problem."""


class RevertChangesTool(BaseTool):
    name = "revert_changes"
    description = ("Undo your changes so you can try a different approach: restores the listed files (default: "
                   "every file you changed) to their original content. reason: the hypothesis that failed and "
                   "what showed it, kept so you do not try it again")
    parameters = {"type": "object", "properties": {"reason": {"type": "string"},
                                                   "paths": {"type": "array", "items": {"type": "string"}}},
                  "required": ["reason"]}

    def __init__(self, changes, workspace):
        self.changes, self.workspace = changes, workspace
        self.abandoned = []  # reasons, in order

    def execute(self, reason=None, paths=None):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must say which hypothesis failed and what showed it")
        first = {}
        for entry in self.changes.journal:
            first.setdefault(entry["path"], entry)
        changed = {}
        for path, entry in first.items():
            target = self.workspace.root / path
            now = target.read_bytes() if target.is_file() else None
            before = entry["before_bytes"] if entry["existed"] else None
            if now != before:
                changed[path] = (entry, before, now)
        if paths:
            wanted = [self.workspace.relative(self.workspace.resolve(p)) for p in paths]
            unknown = [p for p in wanted if p not in changed]
            if unknown:
                raise ValueError(f"Not changed in this run: {', '.join(unknown)}. Changed: {', '.join(changed) or 'none'}")
        else:
            wanted = list(changed)
        if not wanted:
            return {"status": "failed", "error": "There are no changes to revert"}
        reverted = []
        for path in wanted:
            entry, before, now = changed[path]
            diff = self.changes.unified_diff(path, _text(now), _text(before))
            if self.changes.permissions.approve("revert", path, diff) != "approved":
                continue
            target = self.workspace.resolve(path)
            if before is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(before)
            # Same first entry semantics as a checkpoint restore: the net change for this path is now nothing.
            self.changes.journal.append({"path": path, "operation": "revert", "existed": entry["existed"],
                                         "before_bytes": entry["before_bytes"], "diff": diff})
            reverted.append(path)
        if not reverted:
            return {"status": "rejected", "error": "The revert was not approved"}
        self.abandoned.append(reason.strip()[:MAX_REASON_CHARS])
        return {"status": "applied", "reverted": reverted, "abandoned_approaches": list(self.abandoned),
                "next": "Record this under Tried in update_notes, then pick a different explanation of the problem "
                        "and confirm it (read the code, reproduce) before editing again."}


def _text(data):
    return data.decode("utf-8", "replace") if data is not None else ""
