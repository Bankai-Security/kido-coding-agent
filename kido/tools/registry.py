from kido.tools.workspace import Workspace

from kido.tools.filesystem import (
    ListDirectoryTool,
    ReadFileTool
)

from kido.tools.search import (
    SearchFilesTool,
    SearchCodeTool
)


class ToolRegistry:

    def __init__(self, root=None):

        self.workspace = Workspace(root)

        self.tools = {}

        self.register(
            ListDirectoryTool(self.workspace)
        )

        self.register(
            ReadFileTool(self.workspace)
        )

        self.register(
            SearchFilesTool(self.workspace)
        )

        self.register(
            SearchCodeTool(self.workspace)
        )

    def register(self, tool):

        self.tools[tool.name] = tool

    def get_schemas(self):

        return [
            tool.schema()
            for tool in self.tools.values()
        ]

    def execute(self, name, arguments=None):

        if name not in self.tools:

            return {
                "success": False,
                "error": f"Unknown tool: {name}"
            }

        try:

            result = self.tools[name].execute(
                **(arguments or {})
            )

            return {
                "success": True,
                "result": result
            }

        except Exception as error:

            return {
                "success": False,
                "error": str(error)
            }