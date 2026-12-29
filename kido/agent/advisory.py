"""Reading a security advisory (or any issue text) as the specification a fix must meet.

Most wrong security fixes are not careless edits: they are correct fixes for a narrower problem than the one the
advisory describes. The fix stops the reported call but not the other entry point the advisory names
(``AddTemplate()`` *or* ``spawn_server_template()``), covers the example but not the class it stands for ("fields
*such as* the database name"), or, when the advisory names no code at all, fixes the first plausible flaw found.
And because Kido writes its own checks from its own reading, they pass.

This module reads three things out of the text, with no model call:

- the code it names: calls, dotted names, backticked names and identifiers in code style, kept only where the
  repository declares them, so ordinary words are not mistaken for code;
- the cases it lists: examples and alternatives ("such as", "including", "this includes", "either ... or",
  "install|upgrade|template"), each one case of a wider class the fix must cover;
- whether it is vague: it names no code of the repository, so the location has to be argued for.

``render`` turns that into a brief section; ``uncovered`` lists the named code that no saved check or test calls,
which the finish gate asks about once.
"""

import re

MAX_NAMES = 8
MAX_CASES = 5
CASE_CHARS = 220

# Code-shaped words: a call (name(), a.b()), a dotted name, a backticked name, snake_case, or an inner capital
# (camelCase / CamelCase with at least two humps).
_CALL = re.compile(r"`?([A-Za-z_][\w.]*[A-Za-z_0-9])\(\)?`?")
_BACKTICK = re.compile(r"`([^`\s]{2,80})`")
_DOTTED = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\b")
_SNAKE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")
_HUMPS = re.compile(r"\b([a-z]+[A-Z]\w*|[A-Z][a-z0-9]+[A-Z]\w*)\b")
# A sentence runs to a full stop followed by a space (dots inside Chart.yaml, ~/.netrc or 6.4.0 do not end it).
_S = r"(?:[^.;\n]|\.(?=\S))*"
_CASE = re.compile(rf"{_S}\b(such as|for example|e\.g\.|including|includes?|either\b{_S}\bor|as well as)\b{_S}"
                   rf"|{_S}\b\w+(?:\|\w+)+\b{_S}|{_S}\([^()]*\bor\b[^()]*\){_S}", re.I)
_VERSION_RANGE = re.compile(r"\b(including|includes?)\s+(versions?\s+)?v?\d", re.I)
# Dotted words that are versions, domains or file names, not code.
_NOT_CODE = re.compile(r"^\d|\.(com|org|net|io|md|txt|json|ya?ml|html?|xml|py|js|ts|go|java|rb)$", re.I)


def _candidates(text):
    names = []
    for pattern in (_CALL, _BACKTICK, _DOTTED, _SNAKE, _HUMPS):
        for match in pattern.finditer(text):
            name = match.group(1).strip("`.()")
            if len(name) >= 3 and not _NOT_CODE.search(name):
                names.append(name)
    return list(dict.fromkeys(names))


def named_code(text, declared):
    """``[(name, [locations])]``: code the text names that the repository declares, in the text's order.

    ``declared(name)`` returns the places a name is declared (``["path:line", ...]``, empty when it is not).
    For a dotted name the last part is looked up too (``Repo.save`` → ``save``)."""
    found = []
    for name in _candidates(str(text or "")):
        for key in dict.fromkeys([name, name.rsplit(".", 1)[-1]]):
            try:
                where = declared(key) or []
            except Exception:
                where = []
            if where and key not in {k for k, _ in found}:
                found.append((key, list(where)[:3]))
                break
        if len(found) >= MAX_NAMES:
            break
    return found


def listed_cases(text):
    """Sentences of the text that list examples or alternatives, shortened, in order."""
    cases = []
    for match in _CASE.finditer(str(text or "")):
        sentence = " ".join(match.group(0).split()).rstrip(".")
        if _VERSION_RANGE.search(sentence):
            continue
        if len(sentence) > CASE_CHARS:
            sentence = sentence[:CASE_CHARS].rsplit(" ", 1)[0] + " …"
        if sentence and sentence not in cases:
            cases.append(sentence)
        if len(cases) >= MAX_CASES:
            break
    return cases


def render(text, declared):
    """The brief's reading of the advisory, or "" when there is no text."""
    text = str(text or "").strip()
    if not text:
        return ""
    names = named_code(text, declared)
    cases = listed_cases(text)
    lines = ["What the task text says the fix must cover (Kido's reading of it; confirm against the text):"]
    if names:
        lines.append("- Code it names, declared here: " + "; ".join(
            f"{name} ({', '.join(where)})" for name, where in names)
            + ". The fix must hold for an attack through each of them, and your checks should call them, not "
              "only a helper below them.")
    if cases:
        lines.append("- It lists examples or alternatives. Each is one case of a wider class: cover the class (every "
                     "field, entry point, direction or object of the same kind), not only the case written down:")
        lines += [f"  · \"{case}\"" for case in cases]
    if not names:
        lines.append("- It names no code in this repository, so the location is yours to establish. Before editing, "
                     "write in update_notes at least two different mechanisms in this code that fit its words (the "
                     "class of flaw, the feature it names, what the attacker controls and gains), what favours each, "
                     "and which you chose. Do not settle on the first flaw you find: it may be a neighbouring one.")
    return "\n".join(lines) if len(lines) > 1 else ""


def uncovered(text, declared, sources):
    """Names from ``named_code`` that no source (check scripts, test files) mentions as a whole word."""
    blob = "\n".join(str(s or "") for s in sources)
    return [name for name, _ in named_code(text, declared) if not re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", blob)]


def index_lookup(index):
    """``declared`` for ``named_code``, backed by the repository index's symbol table (non-test code only)."""
    from kido.tools.guard import is_test_file

    def declared(name):
        try:
            rows = index.db.execute("SELECT path, start FROM symbols WHERE name=? ORDER BY path LIMIT 12",
                                    (name,)).fetchall()
        except Exception:
            return []
        return [f"{path}:{start}" for path, start in rows if not is_test_file(path)]
    return declared
