"""Static syntax checks for edited files. Nothing is executed.

Hard formats have a real parser and an edit that breaks them is refused.
Soft formats get a comment- and string-aware bracket balance check whose
findings are returned as warnings for the model to fix. Where a tree-sitter
grammar is installed (Java, C#, Go, Rust, JS/TS, C/C++, Ruby, PHP, Scala), its
parse errors replace the bracket check. They stay warnings: a grammar can lag
behind new language syntax, and a valid edit must not be refused for that.
"""

import ast
import json
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import xml.etree.ElementTree as ElementTree
from pathlib import PurePosixPath

C_LIKE = {".java", ".kt", ".kts", ".scala", ".sbt", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go",
          ".cs", ".groovy", ".gradle", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".m", ".mm", ".rs",
          ".swift", ".dart", ".php", ".zig", ".proto", ".sol", ".jsonc"}
XML_SUFFIXES = {".xml", ".pom", ".csproj", ".fsproj", ".vbproj", ".props", ".targets", ".nuspec", ".config", ".xaml",
                ".resx", ".xsd", ".xsl", ".xslt", ".wsdl", ".plist", ".storyboard", ".xib"}
NAMED_KINDS = {"pom.xml": "xml", "composer.lock": "json", "pipfile.lock": "json", "package.resolved": "json",
               "cargo.lock": "toml", "poetry.lock": "toml", "uv.lock": "toml", "pdm.lock": "toml", "pipfile": "toml"}
# JSON dialects that allow comments and trailing commas: only brackets are checked.
JSONC_NAMES = {"tsconfig.json", "jsconfig.json", "devcontainer.json", ".eslintrc.json", "launch.json", "settings.json",
               "tasks.json", "extensions.json", "deno.json", "deno.jsonc"}
PAIRS = {")": "(", "]": "[", "}": "{"}


def kind_of(path):
    pure = PurePosixPath(path)
    name, suffix = pure.name.lower(), pure.suffix.lower()
    if name in NAMED_KINDS:
        return NAMED_KINDS[name]
    if suffix in XML_SUFFIXES:
        # A binary plist is not XML text; check_syntax only sees text, so plist stays here.
        return "xml"
    if suffix == ".json" and (name in JSONC_NAMES or name.startswith("tsconfig.")):
        return "c_like"
    if suffix in {".json", ".ipynb", ".webmanifest"} or name.endswith(".code-workspace"):
        return "json" if not name.endswith(".code-workspace") else "c_like"
    if suffix == ".toml":
        return "toml"
    if suffix == ".py":
        return "python"
    if suffix in {".yml", ".yaml"}:
        return "yaml"
    if suffix in C_LIKE or name.startswith("jenkinsfile") or name.endswith(".jenkinsfile"):
        return "c_like"
    return None


def _xml(text):
    try:
        ElementTree.fromstring(text)
        return []
    except ElementTree.ParseError as error:
        line = getattr(error, "position", (None,))[0]
        return [{"line": line, "message": str(error).split(":")[0] if line else str(error)}]


def _json(text):
    try:
        json.loads(text)
        return []
    except ValueError as error:
        return [{"line": getattr(error, "lineno", None), "message": getattr(error, "msg", str(error))}]


def _toml(text):
    try:
        tomllib.loads(text)
        return []
    except tomllib.TOMLDecodeError as error:
        match = re.search(r"line (\d+)", str(error))
        return [{"line": int(match.group(1)) if match else None, "message": str(error)}]


def _python(text):
    try:
        ast.parse(text)
        return []
    except SyntaxError as error:
        return [{"line": error.lineno, "message": error.msg}]


def _yaml(text):
    errors = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("\t") or re.match(r"^ *\t", line):
            errors.append({"line": number, "message": "tab used for indentation"})
    return errors[:5]


def _balance(text, path):
    """Bracket balance ignoring strings, chars, template literals and comments."""
    stack, errors = [], []
    index, line, length = 0, 1, len(text)
    suffix = PurePosixPath(path).suffix.lower()
    rust, verbatim, hash_comments = suffix == ".rs", suffix in {".cs", ".cshtml", ".razor"}, suffix == ".php"
    raw_hash = suffix in {".rs", ".swift"}
    while index < length:
        char = text[index]
        nxt = text[index + 1] if index + 1 < length else ""
        if char == "\n":
            line += 1
        elif char == "/" and nxt == "/":
            end = text.find("\n", index)
            index = length if end == -1 else end
            continue
        elif char == "/" and nxt == "*":
            end = text.find("*/", index + 2)
            segment = text[index:length if end == -1 else end + 2]
            line += segment.count("\n")
            index = length if end == -1 else end + 2
            continue
        elif hash_comments and char == "#" and nxt != "[":
            end = text.find("\n", index)
            index = length if end == -1 else end
            continue
        elif raw_hash and (char == "#" or (rust and char == "r" and nxt in "#\"" and (index == 0 or not text[index - 1].isalnum()))) \
                and re.match(r'r?#*"', text[index:index + 12]):
            # Raw strings: Rust r"..", r#".."#, Swift #".."#. No escapes; closed by the quote plus the same hashes.
            opener = re.match(r'r?(#*)"', text[index:index + 12])
            closer = '"' + opener.group(1)
            end = text.find(closer, index + opener.end())
            segment = text[index:length if end == -1 else end + len(closer)]
            line += segment.count("\n")
            index = length if end == -1 else end + len(closer)
            continue
        elif rust and char == "'" and not re.match(r"'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|.)|[^\\'\n])'", text[index:index + 12]):
            index += 1  # a lifetime or loop label ('a, 'static), not a char literal
            continue
        elif verbatim and char == '"' and index > 0 and text[index - 1] == "@" or (verbatim and char == '"' and text[index - 2:index] in {"$@", "@$"}):
            # C# verbatim string: backslashes are literal and "" is an escaped quote.
            index += 1
            while index < length:
                if text[index] == '"':
                    if index + 1 < length and text[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    break
                if text[index] == "\n":
                    line += 1
                index += 1
            continue
        elif char in "\"'`":
            triple = text[index:index + 3] in {'"""', "'''"}
            quote = text[index:index + 3] if triple else char
            index += len(quote)
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text.startswith(quote, index):
                    index += len(quote)
                    break
                if text[index] == "\n":
                    line += 1
                    if len(quote) == 1 and quote != "`":
                        errors.append({"line": line - 1, "message": f"unterminated string literal ({quote})"})
                        index += 1
                        break
                index += 1
            continue
        elif char in "([{":
            stack.append((char, line))
        elif char in ")]}":
            if not stack:
                errors.append({"line": line, "message": f"unexpected '{char}'"})
            elif stack[-1][0] != PAIRS[char]:
                opener, opened = stack.pop()
                errors.append({"line": line, "message": f"'{char}' closes '{opener}' opened on line {opened}"})
            else:
                stack.pop()
        if len(errors) >= 5:
            break
        index += 1
    for opener, opened in stack[-3:]:
        errors.append({"line": opened, "message": f"'{opener}' opened here is never closed"})
    return errors[:5]


CHECKS = {"xml": (_xml, True), "json": (_json, True), "toml": (_toml, True), "python": (_python, True),
          "yaml": (_yaml, False), "c_like": (None, False)}


def check_syntax(path, text):
    kind = kind_of(path)
    if kind is None or text is None:
        return {"ok": True, "kind": kind, "errors": [], "hard": False}
    checker, hard = CHECKS[kind]
    if kind == "c_like":
        from kido.tools.treesitter import parse_errors
        errors = parse_errors(path, text)
        if errors is None:
            errors = _balance(text, path)
    else:
        errors = checker(text)
    return {"ok": not errors, "kind": kind, "errors": errors, "hard": hard}


def format_errors(result):
    return "; ".join(f"line {e['line']}: {e['message']}" if e.get("line") else e["message"] for e in result["errors"])


def check_jenkinsfile(text):
    """Balance plus the minimum structure of a declarative or scripted pipeline."""
    result = check_syntax("Jenkinsfile", text)
    if not re.search(r"^\s*(pipeline|node)\s*(\(|\{)", text, re.M):
        result["errors"].append({"line": None, "message": "no top-level pipeline { } or node { } block"})
    elif re.search(r"^\s*pipeline\s*\{", text, re.M) and not re.search(r"\bstages\s*\{", text):
        result["errors"].append({"line": None, "message": "declarative pipeline without a stages { } block"})
    result["ok"] = not result["errors"]
    return result
