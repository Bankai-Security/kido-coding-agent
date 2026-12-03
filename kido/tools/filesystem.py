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

    description = "Read the contents of a source file"

    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative file path"
            }
        },
        "required": ["path"]
    }

    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, path):

        file = self.workspace.resolve(path)

        if not file.is_file():
            raise FileNotFoundError(path)

        if self.workspace.is_ignored(file):
            raise PermissionError("Ignored file")

        with file.open("rb") as f:
            content = f.read(20001)

        return {
            "path": path,
            "content": content[:20000].decode(
                "utf-8", errors="replace"
            ),
            "truncated": len(content) > 20000
        }