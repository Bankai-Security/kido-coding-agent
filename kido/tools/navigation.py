"""navigate: precise go-to-definition, references and type information from the language's own tooling.

The index-based tools (find_symbol, find_references) match names, so in a large repository a common method
name points at dozens of unrelated places. This tool asks the language's analyzer instead:
- Python: jedi (``pip install jedi``), in this process,
- Go: gopls (``go install golang.org/x/tools/gopls@latest``), with the module proxy off,
- JavaScript and TypeScript: the TypeScript language service, through Node and the ``typescript`` package
  (from the project's node_modules or the global one).
Each backend is used only when its tooling is installed. The analyzers read the workspace; third-party
packages resolve only if they are installed where the analyzer runs. Locations outside the workspace are
named, never read out.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from kido.tools.base import BaseTool

ACTIONS = ("definition", "references", "type")
MAX_LOCATIONS = 30
TIMEOUT = 60
PY = {".py", ".pyi"}
GO = {".go"}
TS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"}
SCRIPT = Path(__file__).with_name("navigate_ts.js")


def _column(text, symbol):
    """0-based column of ``symbol`` as a whole identifier in ``text``, or None."""
    match = re.search(r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])", text)
    return match.start() if match else None


class PythonBackend:
    extensions = PY

    @staticmethod
    def available():
        try:
            import jedi  # noqa: F401
            return True
        except ImportError:
            return False

    def __init__(self, root):
        import jedi
        self.jedi = jedi
        self.project = jedi.Project(str(root))
        self.environment = jedi.InterpreterEnvironment()  # no subprocesses

    def run(self, action, file, line, column):
        # jedi runs in this process and has no time limit of its own: give up after TIMEOUT seconds.
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as Timeout
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            return pool.submit(self._run, action, file, line, column).result(timeout=TIMEOUT)
        except Timeout:
            raise RuntimeError(f"jedi took over {TIMEOUT} seconds; use find_references") from None
        finally:
            pool.shutdown(wait=False)

    def _run(self, action, file, line, column):
        script = self.jedi.Script(path=str(file), project=self.project, environment=self.environment)
        if action == "definition":
            names = script.goto(line, column, follow_imports=True, follow_builtin_imports=False)
            return [(n.module_path, n.line, n.full_name) for n in names], ""
        if action == "references":
            names = script.get_references(line, column, scope="project")
            return [(n.module_path, n.line, n.full_name) for n in names], ""
        inferred = script.infer(line, column)
        parts = []
        for name in inferred[:3]:
            described = f"{name.type} {name.full_name or name.name}"
            docstring = (name.docstring(raw=True) or "").strip().splitlines()
            parts.append(described + (": " + docstring[0] if docstring else ""))
            if name.type == "function":
                parts += [s.to_string() for s in name.get_signatures()][:1]
        return [], "\n".join(dict.fromkeys(parts))


class GoBackend:
    extensions = GO

    @staticmethod
    def executable():
        found = shutil.which("gopls")
        if found:
            return found
        go = shutil.which("go")
        if go:
            try:
                gopath = subprocess.run([go, "env", "GOPATH"], capture_output=True, text=True, timeout=20).stdout
            except (OSError, subprocess.SubprocessError):
                return None
            for name in ("gopls", "gopls.exe"):
                candidate = Path(gopath.strip()) / "bin" / name
                if candidate.is_file():
                    return str(candidate)
        return None

    @classmethod
    def available(cls):
        return cls.executable() is not None

    def __init__(self, root):
        self.root, self.gopls = Path(root), self.executable()
        # No module downloads: an offline lookup fails fast instead of hanging on the network.
        self.env = {**os.environ, "GOPROXY": "off", "GOFLAGS": "-mod=mod", "GOTOOLCHAIN": "local"}

    def _gopls(self, *args):
        done = subprocess.run([self.gopls, *args], cwd=self.root, capture_output=True, text=True, timeout=TIMEOUT,
                              env=self.env)
        if done.returncode != 0:
            raise RuntimeError((done.stderr or done.stdout).strip()[:500] or "gopls failed")
        return done.stdout

    def _definition(self, file, line, column):
        # gopls columns are 1-based; Kido's are 0-based.
        data = json.loads(self._gopls("definition", "-json", f"{file}:{line}:{column + 1}"))
        span = data["span"]
        return _from_uri(span["uri"]), span["start"]["line"], data.get("description", "")

    def run(self, action, file, line, column):
        target, target_line, description = self._definition(file, line, column)
        if action == "definition":
            return [(target, target_line, description.splitlines()[0] if description else "")], ""
        if action == "type":
            return [], description
        # References take a qualified name: the defining package's import path, then Type.Method or Name.
        name = _identifier_at(target, target_line, description)
        go = shutil.which("go")
        if not go:
            raise RuntimeError("references need the go command; use find_references")
        package = subprocess.run([go, "list", "-e", "-f", "{{.ImportPath}}", "."], cwd=Path(target).parent,
                                 capture_output=True, text=True, timeout=TIMEOUT, env=self.env).stdout.strip()
        if not name or not package:
            raise RuntimeError("references work for package-level Go names only; use find_references")
        found = []
        for row in self._gopls("references", "-d", f"{package}.{name}").splitlines():
            match = re.match(r"(.+?):(\d+):\d+", row.strip())
            if match:
                found.append((match.group(1), int(match.group(2)), ""))
        return found, ""


def _from_uri(uri):
    from urllib.parse import unquote, urlparse
    path = unquote(urlparse(uri).path)
    return path[1:] if re.match(r"^/[A-Za-z]:/", path) else path


def _identifier_at(path, line, description):
    """``Name`` or ``Type.Method`` for a Go declaration, from gopls's description."""
    first = description.splitlines()[0] if description else ""
    method = re.match(r"func \(\w*\s*\*?(?:\w+\.)?(\w+)(?:\[[^\]]*\])?\) (\w+)", first)
    if method:
        return f"{method.group(1)}.{method.group(2)}"
    named = re.match(r"(?:func|type|var|const) (?:\w+\.)?(\w+)", first)
    return named.group(1) if named else None


class TypeScriptBackend:
    extensions = TS

    @staticmethod
    def global_modules():
        npm = shutil.which("npm")
        if not npm:
            return []
        try:
            return [subprocess.run([npm, "root", "-g"], capture_output=True, text=True, timeout=20).stdout.strip()]
        except (OSError, subprocess.SubprocessError):
            return []

    @staticmethod
    def available():
        return shutil.which("node") is not None and SCRIPT.is_file()

    def __init__(self, root):
        self.root = Path(root)
        self.search = [p for p in self.global_modules() if p]

    def run(self, action, file, line, column):
        request = {"root": str(self.root), "file": str(file), "line": line, "column": column, "action": action,
                   "search": self.search}
        done = subprocess.run([shutil.which("node"), str(SCRIPT), json.dumps(request)], capture_output=True,
                              text=True, timeout=TIMEOUT)
        try:
            data = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError((done.stderr or "the TypeScript helper failed").strip()[:500]) from None
        if data.get("error"):
            raise RuntimeError(data["error"])
        return [(item["file"], item["line"], "") for item in data.get("locations", [])], data.get("text", "")


BACKENDS = (PythonBackend, GoBackend, TypeScriptBackend)


class NavigateTool(BaseTool):
    name = "navigate"
    description = ("Precise code navigation from the language's own analyzer (Python, Go, JavaScript/TypeScript): "
                   "action definition (where symbol is defined), references (every real use of it, not just the "
                   "same name), or type (its type, signature and docs). path and line locate a use of symbol")
    parameters = {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)}, "path": {"type": "string"},
        "line": {"type": "integer"}, "symbol": {"type": "string"}},
        "required": ["action", "path", "line", "symbol"]}

    def __init__(self, workspace, backends):
        self.workspace = workspace
        self.backends = {extension: backend for backend in backends for extension in backend.extensions}
        self.loaded = {}

    def _backend(self, suffix):
        kind = self.backends.get(suffix)
        if kind is None:
            return None
        if kind not in self.loaded:
            self.loaded[kind] = kind(self.workspace.root)
        return self.loaded[kind]

    def _describe(self, path, line, detail):
        target = Path(path).resolve() if path else None
        relative = None
        if target is not None:
            root, full = os.path.normcase(str(self.workspace.root)), os.path.normcase(str(target))
            if full.startswith(root.rstrip("\\/") + os.sep):
                relative = Path(str(target)[len(str(self.workspace.root).rstrip("\\/")) + 1:]).as_posix()
        if relative is None or not (self.workspace.root / relative).is_file():
            return f"(outside the repository) {detail or target}"
        lines = (self.workspace.root / relative).read_text(encoding="utf-8", errors="replace").splitlines()
        code = lines[line - 1].strip()[:140] if 0 < (line or 0) <= len(lines) else ""
        return f"{relative}:{line}: {code}"

    def execute(self, action=None, path=None, line=None, symbol=None):
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be the identifier to look up, as it appears on that line")
        target = self.workspace.resolve(path)
        backend = self._backend(target.suffix.lower())
        if backend is None:
            return {"status": "failed", "error": f"No precise navigation for {target.suffix or 'these'} files here; "
                                                 "use find_symbol or find_references"}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        try:
            line = int(line)
        except (TypeError, ValueError):
            raise ValueError("line must be a line number") from None
        column = _column(lines[line - 1], symbol.strip()) if 0 < line <= len(lines) else None
        if column is None:
            nearby = [n for n in range(max(1, line - 3), min(len(lines), line + 3) + 1)
                      if _column(lines[n - 1], symbol.strip()) is not None]
            if not nearby:
                return {"status": "failed", "error": f"{symbol!r} is not on line {line} of {path}"}
            line = nearby[0]
            column = _column(lines[line - 1], symbol.strip())
        try:
            locations, text = backend.run(action, target, line, column)
        except Exception as error:
            return {"status": "failed", "error": f"{type(error).__name__}: {error}"[:600]}
        described = list(dict.fromkeys(self._describe(p, n, d) for p, n, d in locations))
        result = {"status": "ok", "action": action, "symbol": symbol}
        if described:
            result["locations"] = described[:MAX_LOCATIONS]
            if len(described) > MAX_LOCATIONS:
                result["more"] = len(described) - MAX_LOCATIONS
        if text:
            result["type"] = text[:2000]
        if not described and not text:
            result["note"] = "The analyzer found nothing here (dynamic code, or a dependency that is not installed)."
        return result


_AVAILABLE = None


def available_backends():
    """The backends whose tooling is installed; checked once per process."""
    global _AVAILABLE
    if _AVAILABLE is None:
        _AVAILABLE = [backend for backend in BACKENDS if backend.available()]
    return _AVAILABLE
