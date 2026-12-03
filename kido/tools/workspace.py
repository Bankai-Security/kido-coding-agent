from pathlib import Path


class Workspace:

    IGNORED_DIRECTORIES = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "dist",
        "build"
    }

    def __init__(self, root=None):

        self.root = Path(
            root or Path.cwd()
        ).resolve()

        if not self.root.is_dir():
            raise ValueError("Invalid workspace directory")

    def resolve(self, path="."):

        target = (self.root / path).resolve()

        if not target.is_relative_to(self.root):
            raise PermissionError(
                "Access outside workspace is prohibited"
            )

        return target

    def is_ignored(self, path):

        relative = path.relative_to(self.root)

        return any(
            part in self.IGNORED_DIRECTORIES
            for part in relative.parts
        )