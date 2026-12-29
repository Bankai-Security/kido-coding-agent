"""find_variants: other places with the code a fix just changed.

A fix often repairs one instance of a problem and misses its siblings: the same unsafe call in another
handler, or a copy of the vulnerable function in another module. This tool reads what the fix replaced
(the removed lines of each changed non-test file) and finds, elsewhere in the repository:
- copies: the same non-trivial line, ignoring whitespace,
- the same calls: calls the fix removed or changed, that are still made somewhere else.
Lines the fix already touched are left out, and so are test files. Calls made everywhere (more than
``MAX_CALL_SITES`` places) are skipped as too generic to point at a variant.
"""

import difflib
import re

from kido.tools.base import BaseTool
from kido.tools.guard import is_test_file

MAX_RESULTS = 12
MAX_CALL_SITES = 25
MIN_COPY_CHARS = 24
CALL = re.compile(r"([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(")
# Language keywords and plumbing that say nothing about a problem. Sinks such as open, join, format, exec or
# Sprintf stay: the call-site cap drops them where they are used everywhere.
GENERIC = set("""if for while switch catch return function def class new print println printf len str int float
bool list dict set tuple range isinstance super append extend push pop keys values items then require import assert
expect equal toBe log warn info debug make cap panic recover Println Printf Errorf New toString equals hashCode
length size isEmpty sort reverse sum min max abs round any all next iter""".split())


def _calls(line):
    names = set()
    for match in CALL.finditer(line):
        last = match.group(1).rsplit(".", 1)[-1]
        if len(last) >= 3 and last not in GENERIC:
            names.add(last)
    return names


def _normal(line):
    return re.sub(r"\s+", " ", line).strip()


class FindVariantsTool(BaseTool):
    name = "find_variants"
    description = ("After a fix: list other places in the repository with the same code the fix changed (copies of "
                   "the replaced lines, and other calls to what it removed or changed). Check each one for the same "
                   "problem. Optional pattern: a regular expression to search instead")
    parameters = {"type": "object", "properties": {"pattern": {"type": "string"}}}

    def __init__(self, changes, workspace, index):
        self.changes, self.workspace, self.index = changes, workspace, index

    def _changed(self):
        """``{path: (removed lines, current line numbers the fix added or changed)}`` for non-test files."""
        first = {}
        for entry in self.changes.journal:
            first.setdefault(entry["path"], entry)
        changed = {}
        for path, entry in first.items():
            if is_test_file(path):
                continue
            target = self.workspace.root / path
            before = (entry["before_bytes"] or b"").decode("utf-8", "replace") if entry["existed"] else ""
            after = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            if before == after:
                continue
            old, new = before.splitlines(), after.splitlines()
            removed, touched = [], set()
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
                if tag in {"replace", "delete"}:
                    removed += old[i1:i2]
                if tag != "equal":
                    touched.update(range(j1 + 1, max(j2, j1 + 1) + 2))
            changed[path] = (removed, touched)
        return changed

    def find(self, pattern=None):
        self.index.index()
        changed = self._changed()
        copies, calls = {}, {}
        for removed, _ in changed.values():
            for line in removed:
                normal = _normal(line)
                if len(normal) >= MIN_COPY_CHARS and not normal.startswith(("#", "//", "*", "/*", "import ", "from ")):
                    copies.setdefault(normal, line.strip())
                for name in _calls(line):
                    calls.setdefault(name, re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*\("))
        search = None
        if pattern:
            try:
                search = re.compile(pattern)
            except re.error as error:
                raise ValueError(f"pattern is not a valid regular expression: {error}") from None
        if not (copies or calls or search):
            return []
        found, call_sites = [], {name: [] for name in calls}
        for path, content in self.index.db.execute("SELECT path, content FROM files ORDER BY path"):
            if is_test_file(path) or not content:
                continue
            touched = changed.get(path, ((), set()))[1]
            for number, line in enumerate(content.splitlines(), 1):
                if number in touched:
                    continue
                if search is not None:
                    if search.search(line):
                        found.append({"path": path, "line": number, "code": line.strip()[:160], "why": "matches pattern"})
                    continue
                if _normal(line) in copies:
                    found.append({"path": path, "line": number, "code": line.strip()[:160],
                                  "why": "same code as a line the fix replaced"})
                    continue
                for name, regex in calls.items():
                    if regex.search(line):
                        call_sites[name].append({"path": path, "line": number, "code": line.strip()[:160],
                                                 "why": f"also calls {name}, which the fix changed"})
                        break
        # Rare calls first: a call made in two other places is a far stronger lead than one made in twenty.
        for name in sorted(call_sites, key=lambda n: (len(call_sites[n]), n)):
            if 0 < len(call_sites[name]) <= MAX_CALL_SITES:
                found.extend(call_sites[name])
        seen, unique = set(), []
        for item in found:
            if (item["path"], item["line"]) not in seen:
                seen.add((item["path"], item["line"]))
                unique.append(item)
        return unique[:MAX_RESULTS * 4 if search is not None else MAX_RESULTS]

    def execute(self, pattern=None):
        variants = self.find(pattern)
        if not variants and not pattern and not self._changed():
            return {"status": "failed", "error": "No non-test file is changed yet; make the fix first, or pass pattern"}
        return {"status": "ok", "variants": [f"{v['path']}:{v['line']} {v['code']} ({v['why']})" for v in variants],
                "note": "Treat each as a lead, not a finding: fix the ones with the same problem, and be ready to "
                        "say why the others are safe." if variants else "No other instances found."}
