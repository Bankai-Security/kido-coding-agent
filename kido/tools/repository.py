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
CODE_EXTENSIONS = {k for k, v in LANGUAGES.items() if v not in {"Markdown", "JSON", "TOML", "YAML", "HTML", "CSS", "XML", "Properties", "Text"}}


class RepositoryIndex:
    def __init__(self, workspace):
        self.workspace = workspace
        from kido.paths import state_dir
        cache_root = state_dir("repository-index")
        cache_key = hashlib.sha256(str(workspace.root).encode()).hexdigest()
        self.db_path = cache_root / f"{cache_key}.sqlite3"
        self.db = sqlite3.connect(self.db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, language TEXT, size INTEGER, hash TEXT, mtime REAL, content TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS symbols(path TEXT, name TEXT, kind TEXT, start INTEGER, end INTEGER, source TEXT, PRIMARY KEY(path,name,kind,start))")
        self.db.execute("CREATE TABLE IF NOT EXISTS imports(path TEXT, dependency TEXT)")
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
            row = self.db.execute("SELECT size,mtime,hash FROM files WHERE path=?", (rel,)).fetchone()
            if not force and row and row == (stat.st_size, stat.st_mtime, digest):
                continue
            symbols, imports = self._analyze(rel, content)
            self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)", (rel, language, stat.st_size, digest, stat.st_mtime, content))
            self.db.execute("DELETE FROM symbols WHERE path=?", (rel,)); self.db.execute("DELETE FROM imports WHERE path=?", (rel,))
            self.db.executemany("INSERT INTO symbols VALUES(?,?,?,?,?,?)", [(rel,*s) for s in symbols])
            self.db.executemany("INSERT INTO imports VALUES(?,?)", [(rel, x) for x in imports])
            if self.fts:
                self.db.execute("DELETE FROM fts WHERE path=?", (rel,)); self.db.execute("INSERT INTO fts VALUES(?,?)", (rel, content))
            changed += 1
        existing = [r[0] for r in self.db.execute("SELECT path FROM files")]
        deleted = [p for p in existing if p not in seen]
        for p in deleted:
            self.db.execute("DELETE FROM files WHERE path=?", (p,)); self.db.execute("DELETE FROM symbols WHERE path=?", (p,)); self.db.execute("DELETE FROM imports WHERE path=?", (p,))
            if self.fts: self.db.execute("DELETE FROM fts WHERE path=?", (p,))
        self.db.commit()
        return {"indexed": changed, "deleted": len(deleted), "seconds": round(time.perf_counter()-start, 4), "files": self.db.execute("SELECT count(*) FROM files").fetchone()[0]}

    def _analyze(self, path, text):
        symbols=[]; imports=[]
        if path.endswith(".py"):
            try: tree=ast.parse(text)
            except SyntaxError: return symbols, imports
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    end=getattr(node,"end_lineno",node.lineno)
                    symbols.append((node.name,"class" if isinstance(node,ast.ClassDef) else "function",node.lineno,end,"\n".join(text.splitlines()[node.lineno-1:end])))
                elif isinstance(node,ast.Import): imports.extend(a.name for a in node.names)
                elif isinstance(node,ast.ImportFrom): imports.append(node.module or "")
        elif "." + path.rsplit(".", 1)[-1].lower() in SYMBOL_TABLE:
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
    "find_symbol":("Find classes, functions and methods whose name contains the text.",{"name":{"type":"string"}}),
    "get_symbol_definition":("Source of the first symbol with this exact name (Python: full body; other languages: declaration line).",{"name":{"type":"string"}}),
    "find_references":("Files that mention a name, with excerpts.",{"name":{"type":"string"}}),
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
        if name=="find_symbol": return [dict(path=p,name=n,kind=k,line=a) for p,n,k,a,b in self.index.db.execute("SELECT path,name,kind,start,end FROM symbols WHERE name LIKE ? LIMIT 40",('%'+kwargs.get('name','')+'%',))]
        if name=="get_symbol_definition":
            row=self.index.db.execute("SELECT path,name,kind,start,end,source FROM symbols WHERE name=? LIMIT 1",(kwargs.get("name"),)).fetchone()
            return dict(zip(("path","name","kind","start","end","source"),row)) if row else None
        if name=="find_references": return self.index.search(kwargs.get("name",""),20)
        if name=="get_dependencies": return [r[0] for r in self.index.db.execute("SELECT dependency FROM imports WHERE path=?",(kwargs.get("path",""),))]
        if name=="get_file_context":
            row=self.index.db.execute("SELECT content FROM files WHERE path=?",(kwargs.get("path",""),)).fetchone()
            if not row:return {"error":"File is not indexed"}
            content=row[0].splitlines(); start=max(1,int(kwargs.get("start") or 1)); end=min(len(content),int(kwargs.get("end") or start+80))
            return {"path":kwargs['path'],"lines":[f"{i}: {content[i-1]}" for i in range(start,end+1)],"truncated":end<len(content)}


class GitTool(BaseTool):
    def __init__(self,workspace,name):
        self.workspace=workspace; self.name=name; self.description=f"Read-only git {name.replace('git_','')} information"
        self.parameters={"type":"object","properties":{"path":{"type":"string"}}}
    def execute(self,path=""):
        args={"git_status":["status","--short"],"git_diff":["diff","--",path] if path else ["diff"],"git_log":["log","-8","--oneline"],"git_show":["show","--stat","--oneline",path] if path else ["show","--stat","--oneline","HEAD"],"git_branch":["branch","--show-current"]}[self.name]
        p=subprocess.run(["git",*args],cwd=self.workspace.root,capture_output=True,text=True,timeout=5)
        return {"returncode":p.returncode,"output":(p.stdout or p.stderr)[:12000]}
