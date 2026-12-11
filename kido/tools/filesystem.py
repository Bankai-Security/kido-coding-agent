from kido.tools.base import BaseTool


class ListDirectoryTool(BaseTool):

    name = "list_directory"

    description = "List files and folders in a directory"

    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative directory path"
            }
        }
    }

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, path="."):

        directory = self.workspace.resolve(path)

        if not directory.is_dir():
            raise ValueError("Not a directory")

        results = []

        for item in sorted(directory.iterdir()):

            if item.is_symlink():
                continue

            if self.workspace.is_ignored(item):
                continue

            results.append({
                "name": item.name,
                "type": (
                    "directory"
                    if item.is_dir()
                    else "file"
                )
            })

            if len(results) >= 200:
                break

        return results


class ReadFileTool(BaseTool):

    name = "read_file"

    description = ("Read a text file. Large files are cut; pass start/end (1-based lines) to read a range, "
                   "which also prefixes line numbers.")

    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Relative file path"},
            "start": {"type": "integer"},
            "end": {"type": "integer"}
        },
        "required": ["path"]
    }

    MAX_LINES = 400
    MAX_CHARS = 16000

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, path, start=None, end=None):

        file = self.workspace.resolve(path)

        if not file.is_file():
            raise FileNotFoundError(path)

        if self.workspace.is_ignored(file):
            raise PermissionError("Ignored file")

        if file.stat().st_size > 5_000_000:
            raise ValueError("File is too large to read")

        lines = file.read_bytes().decode("utf-8", errors="replace").splitlines()
        total = len(lines)
        numbered = start is not None or end is not None
        first = max(1, int(start or 1))
        last = min(total, int(end) if end else first + self.MAX_LINES - 1)
        selected, used = [], 0
        for number in range(first, last + 1):
            text = f"{number}: {lines[number - 1]}" if numbered else lines[number - 1]
            if used + len(text) > self.MAX_CHARS and selected:
                last = number - 1
                break
            selected.append(text)
            used += len(text) + 1
        result = {"path": path, "content": "\n".join(selected), "lines": f"{first}-{last} of {total}"}
        if last < total or first > 1:
            result["truncated"] = last < total
            if last < total:
                result["next"] = f"read_file start={last + 1}"
        else:
            result["truncated"] = False
        return result
