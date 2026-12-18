import os
from fnmatch import fnmatch
from pathlib import Path

from kido.tools.base import BaseTool


def walk_files(workspace):

    for root, dirs, files in os.walk(workspace.root):

        dirs[:] = [
            d for d in dirs
            if d not in workspace.IGNORED_DIRECTORIES
            and not (Path(root) / d).is_symlink()
            and not workspace.is_ignored(Path(root) / d)
        ]

        for filename in files:

            path = Path(root) / filename

            if not path.is_symlink() and not workspace.is_ignored(path):
                yield path


class SearchFilesTool(BaseTool):

    name = "search_files"

    description = "Find files matching a filename pattern"

    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Filename pattern such as *.py"
            }
        },
        "required": ["pattern"]
    }

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, pattern):

        results = []

        for file in walk_files(self.workspace):

            if fnmatch(file.name, pattern):

                results.append(
                    file.relative_to(
                        self.workspace.root
                    ).as_posix()
                )

            if len(results) >= 100:
                break

        return results


BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".jar", ".war", ".class",
                   ".so", ".dll", ".exe", ".pyc", ".woff", ".woff2", ".ttf", ".mp4", ".mp3", ".lock"}


class SearchCodeTool(BaseTool):

    name = "search_code"

    description = ("Case-insensitive text search across all text files (code, XML, YAML, Jenkinsfile, Dockerfile, ...). "
                   "Optional glob narrows the files, e.g. *.java or src/**.")

    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Text to search for"},
            "glob": {"type": "string"}
        },
        "required": ["query"]
    }

    MAX_RESULTS = 40
    TOP_FILES = 8

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, query, glob=None):

        if not query.strip():
            raise ValueError("Empty search query")

        needle = query.lower()
        results = []
        counts, named, total = {}, [], 0
        for file in walk_files(self.workspace):
            relative = file.relative_to(self.workspace.root).as_posix()
            if file.suffix.lower() in BINARY_SUFFIXES:
                continue
            if glob and not (fnmatch(relative, glob) or fnmatch(file.name, glob)):
                continue
            if needle in file.name.lower():
                named.append(relative)
            try:
                if file.stat().st_size > 1_000_000:
                    continue
                data = file.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:4096]:
                continue
            for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if needle in line.lower():
                    total += 1
                    counts[relative] = counts.get(relative, 0) + 1
                    if len(results) < self.MAX_RESULTS:
                        results.append({"file": relative, "line": number, "content": line.strip()[:200]})
        if total > len(results):
            # Matches are listed in file order, so a common word fills the limit with whichever files
            # come first. Say where the matches concentrate, so the next step can go there directly.
            ranked = sorted(counts, key=lambda path: (-counts[path], path))[:self.TOP_FILES]
            results.append({"note": f"Result limit reached: showing {len(results)} of {total} matches in "
                                    f"{len(counts)} files. Refine the query or add a glob, or read the files below.",
                            "files_with_most_matches": [f"{path} ({counts[path]})" for path in ranked],
                            "files_named_like_query": sorted(named, key=len)[:self.TOP_FILES]})
        return results
