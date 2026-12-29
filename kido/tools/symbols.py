"""replace_symbol: rewrite a whole function, method or class by name.

edit_file needs old_text copied exactly from the file, a common way for weaker models to fail. Here the model
names the symbol and gives its new code; the span comes from the repository index (tree-sitter or the
language's own analyzer). The edit then goes through edit_file, so the edit policy, approvals, syntax checks
and the change journal apply exactly as for any other edit.

Registered for typed tasks only (security_fix, bug_fix, feature), so the default remediation tool set is
unchanged.
"""

import re

from kido.tools.base import BaseTool

DECORATOR = re.compile(r"\s*@")


def _indent(line):
    return line[:len(line) - len(line.lstrip())]


def symbol_spans(index, path, name):
    """``[(label, start, end)]`` for symbols in ``path`` called ``name`` (or ``Parent.name``), from the index."""
    parent, _, short = name.rpartition(".")
    rows = index.db.execute("SELECT name,kind,start,end,parent FROM symbols WHERE path=? AND name=? ORDER BY start",
                            (path, short)).fetchall()
    spans = []
    for symbol, kind, start, end, owner in rows:
        if parent and (owner or "") != parent:
            continue
        label = f"{owner}.{symbol}" if owner and owner != symbol else symbol
        if (label, start) not in {(s[0], s[1]) for s in spans}:
            spans.append((label, int(start), int(end or start)))
    return spans


def reindent(code, indent):
    """Shift ``code`` so its first non-empty line starts at ``indent``, when it starts further left."""
    lines = code.split("\n")
    first = next((line for line in lines if line.strip()), "")
    current = _indent(first)
    if len(current) >= len(indent) or not indent.startswith(current):
        return code
    extra = indent[len(current):]
    return "\n".join(extra + line if line.strip() else line for line in lines)


class ReplaceSymbolTool(BaseTool):
    name = "replace_symbol"
    description = ("Replace a whole function, method or class by name, without copying its old text. name: as the "
                   "outline or find_symbol shows it, e.g. parse_header or Parser.parse_header. new_code: the "
                   "complete new definition, signature included (and its decorators, which are replaced too). "
                   "Indentation is matched to the original. For a change of a few lines inside a long function, "
                   "edit_file is smaller")
    parameters = {"type": "object", "properties": {"path": {"type": "string"}, "name": {"type": "string"},
                                                   "new_code": {"type": "string"}},
                  "required": ["path", "name", "new_code"]}

    def __init__(self, editor, index):
        self.editor, self.index = editor, index  # editor: the edit_file ModificationTool

    def execute(self, path=None, name=None, new_code=None):
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path is required")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name is required: the function, method or class to replace")
        if not isinstance(new_code, str) or not new_code.strip():
            raise ValueError("new_code must be the complete new definition (to delete code, use edit_file)")
        workspace = self.editor.changes.workspace
        target = workspace.check_modifiable(path)
        relative = workspace.relative(target)
        self.index.index()  # spans must match the file as it is now, after earlier edits
        spans = symbol_spans(self.index, relative, name.strip())
        if not spans:
            known = [row[0] for row in self.index.db.execute(
                "SELECT DISTINCT CASE WHEN parent IS NOT NULL AND parent != '' AND parent != name "
                "THEN parent || '.' || name ELSE name END FROM symbols WHERE path=? ORDER BY start", (relative,))]
            raise ValueError(f"No symbol named {name} in {relative}." + (
                f" Symbols there: {', '.join(known[:40])}" if known else " The index has no symbols for this file: "
                                                                        "use edit_file"))
        if len(spans) > 1:
            raise ValueError(f"{name} matches {len(spans)} symbols in {relative}: "
                             + ", ".join(f"{label} L{start}-{end}" for label, start, end in spans)
                             + ". Use Parent.name, or edit_file")
        label, start, end = spans[0]
        text = target.read_text(encoding="utf-8")
        lines = text.split("\n")
        if end < start or end > len(lines):
            raise ValueError(f"The index span L{start}-{end} of {label} does not fit {relative}: use edit_file")
        while start > 1 and DECORATOR.match(lines[start - 2]):
            start -= 1  # decorators belong to the definition
        old_text = "\n".join(lines[start - 1:end])
        new_text = reindent(new_code.rstrip("\n"), _indent(lines[start - 1]))
        if old_text == new_text:
            return {"status": "unchanged", "symbol": label, "lines": f"{start}-{end}",
                    "note": "new_code is the same as the current definition"}
        result = self.editor.execute(path, old_text=old_text, new_text=new_text)
        if isinstance(result, dict):
            result = {**result, "symbol": label, "replaced_lines": f"{start}-{end}"}
        return result
