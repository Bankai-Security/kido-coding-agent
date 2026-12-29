import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import time
import tempfile
from pathlib import Path

from kido.tools.base import BaseTool
from kido.tools.search import walk_files

LANGUAGES = {".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript", ".java": "Java", ".go": "Go", ".rs": "Rust", ".c": "C", ".h": "C", ".cpp": "C++", ".cs": "C#", ".rb": "Ruby", ".php": "PHP", ".html": "HTML", ".css": "CSS", ".md": "Markdown", ".json": "JSON", ".toml": "TOML", ".yaml": "YAML", ".yml": "YAML", ".kt": "Kotlin", ".kts": "Kotlin", ".scala": "Scala", ".xml": "XML", ".gradle": "Gradle", ".properties": "Properties", ".sh": "Shell", ".sql": "SQL", ".txt": "Text"}
LANGUAGES.update({
    ".mjs": "JavaScript", ".cjs": "JavaScript", ".mts": "TypeScript", ".cts": "TypeScript", ".vue": "Vue",
    ".svelte": "Svelte", ".cc": "C++", ".cxx": "C++", ".hpp": "C++", ".hh": "C++", ".hxx": "C++", ".m": "Objective-C",
    ".mm": "Objective-C", ".swift": "Swift", ".dart": "Dart", ".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang",
    ".hs": "Haskell", ".lua": "Lua", ".r": "R", ".jl": "Julia", ".fs": "F#", ".fsx": "F#", ".vb": "Visual Basic",
    ".clj": "Clojure", ".groovy": "Groovy", ".pl": "Perl", ".pm": "Perl", ".ps1": "PowerShell", ".bash": "Shell",
    ".zsh": "Shell", ".zig": "Zig", ".nim": "Nim", ".ml": "OCaml", ".sbt": "Scala", ".gemspec": "Ruby",
    ".rake": "Ruby", ".erb": "Ruby", ".cshtml": "C#", ".razor": "C#", ".tf": "Terraform", ".hcl": "HCL",
    ".proto": "Protobuf", ".sol": "Solidity", ".graphql": "GraphQL", ".csproj": "XML", ".fsproj": "XML",
    ".vbproj": "XML", ".props": "XML", ".targets": "XML", ".config": "XML", ".ini": "Text", ".cfg": "Text",
})
SPECIAL_FILES = {"jenkinsfile": "Jenkinsfile", "dockerfile": "Dockerfile", "makefile": "Makefile", "gemfile": "Ruby",
                 "rakefile": "Ruby", "podfile": "Ruby", "vagrantfile": "Ruby", "brewfile": "Ruby",
                 "cmakelists.txt": "CMake", "procfile": "Text", "pipfile": "TOML"}

# Declarations per language: (pattern, kind). The first group is the symbol name.
SYMBOL_PATTERNS = {
    (".go",): [(r"^func\s+(?:\([^)]*\)\s*)?(\w+)", "function"), (r"^type\s+(\w+)\s+(?:struct|interface)", "class")],
    (".rs",): [(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|const\s+|unsafe\s+)*fn\s+(\w+)", "function"),
               (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|union|mod)\s+(\w+)", "class"),
               (r"^\s*impl(?:<[^>]*>)?\s+(?:[\w:<>]+\s+for\s+)?(\w+)", "class")],
    (".rb", ".rake", ".gemspec"): [(r"^\s*def\s+(?:self\.)?(\w+[?!=]?)", "function"), (r"^\s*(?:class|module)\s+([\w:]+)", "class")],
    (".php",): [(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+&?(\w+)", "function"),
                (r"^\s*(?:(?:final|abstract|readonly)\s+)*(?:class|interface|trait|enum)\s+(\w+)", "class")],
    (".swift",): [(r"^\s*(?:@\w+\s+)*(?:(?:public|private|fileprivate|internal|open|static|final|override|mutating|class)\s+)*func\s+(\w+)", "function"),
                  (r"^\s*(?:(?:public|private|fileprivate|internal|open|final)\s+)*(?:class|struct|enum|protocol|actor|extension)\s+(\w+)", "class")],
    (".dart",): [(r"^\s*(?:abstract\s+|sealed\s+|base\s+|final\s+)*(?:class|mixin|enum|extension)\s+(\w+)", "class"),
                 (r"^\s*(?:static\s+)?(?:Future<[^>]*>|Stream<[^>]*>|[\w<>?,\[\] ]+)\s+(\w+)\s*\([^;]*\)\s*(?:async\s*)?[{=]", "function")],
    (".ex", ".exs"): [(r"^\s*defmodule\s+([\w.]+)", "class"), (r"^\s*defp?\s+(\w+[?!]?)", "function")],
    (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".m", ".mm"): [
        (r"^\s*(?:class|struct|enum|union|namespace)\s+(\w+)\s*[:{]?", "class"),
        (r"^(?!\s*(?:if|for|while|switch|return|else)\b)[\w:*&<>,\s]+?\b(\w+)\s*\([^;]*\)\s*(?:const\s*)?\{?\s*$", "function")],
    (".scala", ".sbt"): [(r"^\s*(?:(?:private|protected|final|sealed|abstract|implicit|case|override)\s+)*(?:class|object|trait|enum)\s+(\w+)", "class"),
                         (r"^\s*(?:(?:private|protected|final|override|implicit)\s+)*def\s+(\w+)", "function")],
}
SYMBOL_TABLE = {suffix: [(__import__("re").compile(p), k) for p, k in patterns]
                for suffixes, patterns in SYMBOL_PATTERNS.items() for suffix in suffixes}
IMPORT_PATTERN = r"\s*(?:import|from|use|using|require(?:_relative)?|alias|#include|include)\s+(?:static\s+)?[<\"'(]?([\w./:\\-]+)"


def language_of(file):
    name = file.name.lower()
    if name in SPECIAL_FILES or name.startswith(("jenkinsfile.", "dockerfile.")):
        return SPECIAL_FILES.get(name) or SPECIAL_FILES[name.split(".", 1)[0]]
    return LANGUAGES.get(file.suffix.lower())
def _analyze_python(text):
    """Symbols with their enclosing class, imports, and identifier uses, from Python's own parser."""
    symbols, imports, references = [], [], set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return symbols, imports, []
    lines = text.splitlines()
    stack = [(tree, None)]
    while stack:
        node, parent = stack.pop()
        child_parent = parent
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end = getattr(node, "end_lineno", node.lineno)
            is_class = isinstance(node, ast.ClassDef)
            symbols.append((node.name, "class" if is_class else "function", node.lineno, end,
                            "\n".join(lines[node.lineno - 1:end]), parent))
            if is_class:
                child_parent = node.name
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or "")
        elif isinstance(node, ast.Name) and len(node.id) > 1:
            references.add((node.id, node.lineno))
        elif isinstance(node, ast.Attribute) and len(node.attr) > 1:
            references.add((node.attr, getattr(node, "end_lineno", node.lineno)))
        stack.extend((child, child_parent) for child in reversed(list(ast.iter_child_nodes(node))))
    symbols.sort(key=lambda symbol: symbol[2])
    return symbols, imports, sorted(references, key=lambda item: (item[1], item[0]))


CODE_EXTENSIONS = {k for k, v in LANGUAGES.items() if v not in {"Markdown", "JSON", "TOML", "YAML", "HTML", "CSS", "XML", "Properties", "Text"}}


# Bumped when the tables change; an index from an older Kido is rebuilt (it is only a cache).
SCHEMA_VERSION = 2


def analyzer_of(path):
    """Which analyzer handles a file, so a newly installed grammar re-analyzes files that did not change."""
    from kido.tools import treesitter
    if path.endswith(".py"):
        return "ast"
    return "tree-sitter" if treesitter.available(path) else "lines"


class RepositoryIndex:
    def __init__(self, workspace):
        self.workspace = workspace
        from kido.paths import state_dir
        cache_root = state_dir("repository-index")
        cache_key = hashlib.sha256(str(workspace.root).encode()).hexdigest()
        self.db_path = cache_root / f"{cache_key}.sqlite3"
        self.db = sqlite3.connect(self.db_path)
        if self.db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            for table in ("files", "symbols", "imports", "refs", "fts"):
                self.db.execute(f"DROP TABLE IF EXISTS {table}")
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, language TEXT, size INTEGER, hash TEXT, mtime REAL, content TEXT, analyzer TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS symbols(path TEXT, name TEXT, kind TEXT, start INTEGER, end INTEGER, source TEXT, parent TEXT, PRIMARY KEY(path,name,kind,start))")
        self.db.execute("CREATE TABLE IF NOT EXISTS imports(path TEXT, dependency TEXT)")
        # Identifier uses (not declarations), from parsers that see them: find_references reads these.
        self.db.execute("CREATE TABLE IF NOT EXISTS refs(path TEXT, name TEXT, line INTEGER)")
        self.db.execute("CREATE INDEX IF NOT EXISTS refs_name ON refs(name)")
        self.db.execute("CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name)")
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path UNINDEXED, content)")
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False
        self.db.commit()

    def close(self):
        self.db.close()

    def index(self, force=False):
        start = time.perf_counter(); seen = set(); changed = 0
        for file in walk_files(self.workspace):
            rel = file.relative_to(self.workspace.root).as_posix(); seen.add(rel)
            language = language_of(file)
            if not language or file.stat().st_size > 1_000_000:
                continue
            stat = file.stat()
            try: content = file.read_text(encoding="utf-8")
            except (UnicodeError, OSError): continue
            digest = hashlib.sha256(content.encode()).hexdigest()
            analyzer = analyzer_of(rel)
            row = self.db.execute("SELECT size,mtime,hash,analyzer FROM files WHERE path=?", (rel,)).fetchone()
            if not force and row and row == (stat.st_size, stat.st_mtime, digest, analyzer):
                continue
            symbols, imports, references = self._analyze(rel, content)
            self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?)", (rel, language, stat.st_size, digest, stat.st_mtime, content, analyzer))
            for table in ("symbols", "imports", "refs"):
                self.db.execute(f"DELETE FROM {table} WHERE path=?", (rel,))
            self.db.executemany("INSERT OR IGNORE INTO symbols VALUES(?,?,?,?,?,?,?)", [(rel, *s) for s in symbols])
            self.db.executemany("INSERT INTO imports VALUES(?,?)", [(rel, x) for x in imports])
            self.db.executemany("INSERT INTO refs VALUES(?,?,?)", [(rel, name, line) for name, line in references])
            if self.fts:
                self.db.execute("DELETE FROM fts WHERE path=?", (rel,)); self.db.execute("INSERT INTO fts VALUES(?,?)", (rel, content))
            changed += 1
        existing = [r[0] for r in self.db.execute("SELECT path FROM files")]
        deleted = [p for p in existing if p not in seen]
        for p in deleted:
            for table in ("files", "symbols", "imports", "refs"):
                self.db.execute(f"DELETE FROM {table} WHERE path=?", (p,))
            if self.fts: self.db.execute("DELETE FROM fts WHERE path=?", (p,))
        self.db.commit()
        return {"indexed": changed, "deleted": len(deleted), "seconds": round(time.perf_counter()-start, 4), "files": self.db.execute("SELECT count(*) FROM files").fetchone()[0]}

    def _analyze(self, path, text):
        """(symbols, imports, references). Symbols are (name, kind, start, end, source, parent); references
        are (name, line) identifier uses, from Python's ast or tree-sitter only."""
        if path.endswith(".py"):
            return _analyze_python(text)
        from kido.tools import treesitter
        parsed = treesitter.analyze(path, text)
        symbols, imports = RepositoryIndex._analyze_lines(path, text)
        if parsed is None:
            return [(*symbol, None) for symbol in symbols], imports, []
        found = parsed["symbols"]
        if parsed["has_error"] or not found:
            # A file with parse errors (or a fragment, such as PHP without its opening tag) may hide
            # declarations from the parser: keep what the line-based recognizer sees that it did not.
            seen = {(name, start) for name, _, start, *_ in found}
            found = found + [(*symbol, None) for symbol in symbols if (symbol[0], symbol[2]) not in seen]
        return found, imports, parsed["references"]

    @staticmethod
    def _analyze_lines(path, text):
        symbols=[]; imports=[]
        if "." + path.rsplit(".", 1)[-1].lower() in SYMBOL_TABLE:
            import re
            patterns = SYMBOL_TABLE["." + path.rsplit(".", 1)[-1].lower()]
            for i, line in enumerate(text.splitlines(), 1):
                for pattern, kind in patterns:
                    m = pattern.match(line)
                    if m and m.group(1) not in {"if", "for", "while", "switch", "return", "main_"}:
                        symbols.append((m.group(1), kind, i, i, line.strip()[:200]))
                        break
                m = re.match(IMPORT_PATTERN, line)
                if m: imports.append(m.group(1))
        else:
            import re
            jvm=path.endswith((".java",".kt",".kts",".cs",".groovy"))
            for i,line in enumerate(text.splitlines(),1):
                m=re.match(r"\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|def|interface|enum|struct|trait|type)\s+(\w+)",line)
                if not m and jvm:
                    m=re.match(r"\s*(?:@\w+\s+)*(?:(?:public|private|protected|internal|static|final|abstract|sealed|open|data|override|suspend|synchronized)\s+)*(?:class|interface|enum|record|object)\s+(\w+)",line)
                if m: symbols.append((m.group(1),"class" if re.search(r"\b(class|interface|enum|record|struct|trait|object)\b",line) else "function",i,i,line.strip()[:200]))
                elif jvm:
                    m=re.match(r"\s*(?:@\w+\s+)*(?:(?:public|private|protected|static|final|abstract|synchronized|override|suspend)\s+)+(?:<[^>]+>\s*)?[\w<>\[\],.? ]+?\s+(\w+)\s*\([^;]*$",line) or re.match(r"\s*(?:override\s+)?fun\s+(?:<[^>]+>\s*)?(\w+)\s*\(",line)
                    if m and m.group(1) not in {"if","for","while","switch","catch","return","new"}: symbols.append((m.group(1),"function",i,i,line.strip()[:200]))
                m=re.match(r"\s*(?:import|from)\s+(?:static\s+)?([\w./-]+)",line)
                if m: imports.append(m.group(1))
        return symbols, imports

    def search(self, query, limit=8):
        terms=[t for t in query.split() if t]
        if not terms:return []
        rows=[]
        if self.fts:
            expression=" OR ".join('"'+t.replace('"','')+'"' for t in terms)
            try: rows=self.db.execute("SELECT path, snippet(fts,1,'[',']','…',12) FROM fts WHERE fts MATCH ? LIMIT ?",(expression,limit)).fetchall()
            except sqlite3.OperationalError: rows=[]
        if not rows:
            for path,content in self.db.execute("SELECT path,content FROM files"):
                score=sum(content.lower().count(t.lower()) for t in terms)
                if score: rows.append((path,content[:500]))
            rows=sorted(rows,key=lambda r:sum(r[1].lower().count(t.lower()) for t in terms),reverse=True)[:limit]
        return [{"path":p,"excerpt":s} for p,s in rows]

    def map(self, path=None, limit=200):
        """Bounded overview: languages, directories, configuration, tests, entry points and key symbols."""
        prefix=(path or "").strip("/")
        rows=self.db.execute("SELECT path,language FROM files ORDER BY path").fetchall()
        rows=[r for r in rows if not prefix or r[0]==prefix or r[0].startswith(prefix+"/")]
        files=[r[0] for r in rows]
        languages={}
        for _,language in rows: languages[language]=languages.get(language,0)+1
        directories={}
        for p in files:
            parent=str(Path(p).parent).replace("\\","/")
            directories[parent]=directories.get(parent,0)+1
        syms=[r for r in self.db.execute("SELECT path,name,kind,start FROM symbols WHERE kind='class' ORDER BY path,start") if r[0] in set(files)]
        config_names={"pyproject.toml","package.json","cargo.toml","go.mod","requirements.txt","pom.xml","build.gradle","build.gradle.kts","jenkinsfile","dockerfile","docker-compose.yml"}
        result={"files":len(files),"languages":dict(sorted(languages.items(),key=lambda x:-x[1])),
                "directories":dict(sorted(directories.items())[:80]),
                "configuration":[p for p in files if Path(p).name.lower() in config_names][:40],
                "test_paths":[p for p in files if "test" in p.lower()][:40],
                "entry_point_candidates":[p for p in files if Path(p).name in {"__main__.py","main.py","app.py","index.js","index.ts","manage.py","server.ts","Main.java","Application.java"}][:20],
                "classes":[f"{p}:{a} {n}" for p,n,k,a in syms[:limit]]}
        if len(directories)>80 or len(syms)>limit:
            result["note"]="Output bounded; pass path to focus on a subdirectory"
        return result


class ContextManager:
    def __init__(self, index, budget=6000):
        self.index, self.budget = index, budget
        self.recent = []
    def retrieve(self, query):
        results=self.index.search(query,8); chunks=[]; used=0; omitted=0
        for item in results:
            row=self.index.db.execute("SELECT content FROM files WHERE path=?",(item['path'],)).fetchone()
            if not row: continue
            lines=row[0].splitlines(); excerpt=item['excerpt']
            # FTS snippets retain a concise relevant window; fallback is capped.
            chunk=f"FILE {item['path']}\n{excerpt}\n"
            if used+len(chunk)>self.budget: omitted+=1; continue
            chunks.append(chunk); used+=len(chunk); self.recent.append(item['path'])
        self.recent=self.recent[-20:]
        return "\n".join(chunks)+(f"\n[{omitted} relevant files omitted by context budget]" if omitted else "")


REPO_TOOL_SPECS={
    "get_repository_map":("Bounded overview of the indexed repository: languages, directories, configuration, tests, entry points, classes.",{"path":{"type":"string"}}),
    "search_repository":("Ranked full-text search of the index; returns short excerpts per file.",{"query":{"type":"string"}}),
    "find_symbol":("Find classes, functions and methods whose name contains the text; exact matches first, with the enclosing class.",{"name":{"type":"string"}}),
    "get_symbol_definition":("Full source of the symbol with this exact name (Class.method to pick one); other definitions with the same name are listed.",{"name":{"type":"string"}}),
    "find_references":("Lines that use a name (calls, types, fields), grouped by file; falls back to text search where the language has no parser.",{"name":{"type":"string"}}),
    "get_dependencies":("Imports declared by one file.",{"path":{"type":"string"}}),
    "get_file_context":("Line-numbered slice of an indexed file (default 80 lines from start).",{"path":{"type":"string"},"start":{"type":"integer"},"end":{"type":"integer"}}),
}


class RepoTool(BaseTool):
    def __init__(self,index,name,description=None,params=None):
        self.index=index; self.name=name
        spec_description,spec_params=REPO_TOOL_SPECS.get(name,(description,params or {}))
        self.description=spec_description; self.parameters={"type":"object","properties":spec_params}
    def execute(self,**kwargs):
        name=self.name
        if name=="get_repository_map": return self.index.map(kwargs.get("path"))
        if name=="search_repository": return self.index.search(kwargs.get("query",""))
        if name=="find_symbol":
            text=kwargs.get('name','')
            rows=self.index.db.execute("SELECT path,name,kind,start,end,parent FROM symbols WHERE name LIKE ? "
                                       "ORDER BY name<>?, length(name), path, start LIMIT 40",('%'+text+'%',text))
            return [dict(path=p,name=n,kind=k,line=a,end=b,**({"parent":parent} if parent else {})) for p,n,k,a,b,parent in rows]
        if name=="get_symbol_definition": return self._definition(kwargs.get("name") or "")
        if name=="find_references": return self._references(kwargs.get("name") or "")
        if name=="get_dependencies": return [r[0] for r in self.index.db.execute("SELECT dependency FROM imports WHERE path=?",(kwargs.get("path",""),))]
        if name=="get_file_context":
            row=self.index.db.execute("SELECT content FROM files WHERE path=?",(kwargs.get("path",""),)).fetchone()
            if not row:return {"error":"File is not indexed"}
            content=row[0].splitlines(); start=max(1,int(kwargs.get("start") or 1)); end=min(len(content),int(kwargs.get("end") or start+80))
            return {"path":kwargs['path'],"lines":[f"{i}: {content[i-1]}" for i in range(start,end+1)],"truncated":end<len(content)}


    def _definition(self, wanted):
        parent, _, symbol = wanted.rpartition(".") if "." in wanted and not wanted.startswith(".") else ("", "", wanted)
        query = "SELECT path,name,kind,start,end,source,parent FROM symbols WHERE name=?" + (" AND parent=?" if parent else "")
        rows = self.index.db.execute(query + " ORDER BY kind='class' DESC, path, start", (symbol, parent) if parent else (symbol,)).fetchall()
        if not rows and parent:  # a module path or a qualified name the index does not split: try the bare name
            rows = self.index.db.execute("SELECT path,name,kind,start,end,source,parent FROM symbols WHERE name=? "
                                         "ORDER BY path, start", (symbol,)).fetchall()
        if not rows:
            return None
        path, found, kind, start, end, source, owner = rows[0]
        result = {"path": path, "name": found, "kind": kind, "start": start, "end": end, "source": source}
        if owner:
            result["parent"] = owner
        if len(rows) > 1:
            result["also_defined"] = [f"{p}:{a}" + (f" ({o})" if o else "") for p, _, _, a, _, _, o in rows[1:12]]
        return result

    def _references(self, wanted, limit=60):
        symbol = wanted.rpartition(".")[2] or wanted
        rows = self.index.db.execute("SELECT path,line FROM refs WHERE name=? ORDER BY path,line LIMIT ?",
                                     (symbol, limit + 1)).fetchall()
        if not rows:
            return self.index.search(wanted, 20)
        contents, grouped = {}, {}
        for path, line in rows[:limit]:
            if path not in contents:
                row = self.index.db.execute("SELECT content FROM files WHERE path=?", (path,)).fetchone()
                contents[path] = row[0].splitlines() if row else []
            text = contents[path][line - 1].strip() if 0 < line <= len(contents[path]) else ""
            grouped.setdefault(path, []).append(f"{line}: {text[:160]}")
        total = self.index.db.execute("SELECT count(*) FROM refs WHERE name=?", (symbol,)).fetchone()[0]
        definitions = [f"{p}:{a}" for p, a in self.index.db.execute(
            "SELECT path,start FROM symbols WHERE name=? ORDER BY path,start LIMIT 10", (symbol,))]
        result = {"name": symbol, "uses": total, "files": grouped}
        if definitions:
            result["defined_at"] = definitions
        if total > limit:
            result["note"] = f"Showing {limit} of {total} uses; search within one file for the rest"
        return result


class GitTool(BaseTool):
    def __init__(self,workspace,name):
        self.workspace=workspace; self.name=name; self.description=f"Read-only git {name.replace('git_','')} information"
        self.parameters={"type":"object","properties":{"path":{"type":"string"}}}
    def execute(self,path=""):
        args={"git_status":["status","--short"],"git_diff":["diff","--",path] if path else ["diff"],"git_log":["log","-8","--oneline"],"git_show":["show","--stat","--oneline",path] if path else ["show","--stat","--oneline","HEAD"],"git_branch":["branch","--show-current"]}[self.name]
        p=subprocess.run(["git",*args],cwd=self.workspace.root,capture_output=True,text=True,timeout=5)
        return {"returncode":p.returncode,"output":(p.stdout or p.stderr)[:12000]}
