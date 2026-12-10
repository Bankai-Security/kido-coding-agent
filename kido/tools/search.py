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


class SearchCodeTool(BaseTool):

    name = "search_code"

    description = "Search source files for a keyword"

    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Text to search for"
            }
        },
        "required": ["query"]
    }

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, query):

        if not query.strip():
            raise ValueError("Empty search query")

        results = []

        extensions = {
            ".py", ".js", ".ts", ".tsx",
            ".java", ".cpp", ".c", ".h",
            ".go", ".rs", ".html", ".css",
            ".json", ".md", ".yaml", ".toml"
        }

        for file in walk_files(self.workspace):

            if file.suffix not in extensions:
                continue

            try:

                if file.stat().st_size > 1000000:
                    continue

                with file.open(
                    "r",
                    encoding="utf-8",
                    errors="replace"
                ) as f:

                    for number, line in enumerate(f, 1):

                        if query.lower() in line.lower():

                            results.append({
                                "file": file.relative_to(
                                    self.workspace.root
                                ).as_posix(),
                                "line": number,
                                "content": line.strip()[:500]
                            })

                        if len(results) >= 50:
                            return results

            except OSError:
                continue

        return results
