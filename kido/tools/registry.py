from kido.tools.workspace import Workspace

from kido.tools.filesystem import (
    ListDirectoryTool,
    ReadFileTool
)

from kido.tools.search import (
    SearchFilesTool,
    SearchCodeTool
)
from kido.tools.permissions import PermissionManager
from kido.tools.modification import ChangeManager, ModificationTool
from kido.tools.repository import RepositoryIndex, ContextManager, RepoTool, GitTool


class ToolRegistry:

    def __init__(self, root=None, permission_prompt=None, policy=None, lookup_client=None, command_prompt=None,
                 validation_commands=(), command_timeout=120):

        self.workspace = Workspace(root, policy=policy)
        self.policy = policy

        self.tools = {}
        self.permissions = PermissionManager(permission_prompt)
        self.changes = ChangeManager(self.workspace, self.permissions)
        self.index = RepositoryIndex(self.workspace)
        self.context = ContextManager(self.index)
        from kido.agent.workflow import TaskStore, CommandRunner, DevelopmentWorkflow
        self.tasks = TaskStore(self.workspace)
        self.command_runner = CommandRunner(self.workspace, command_prompt or (lambda argv: False),
                                            timeout=command_timeout)
        self.workflow = DevelopmentWorkflow(self.tasks, self.command_runner)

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
        schemas = {
            "create_file": ("Propose creating a new file", {"path": {"type": "string"}, "content": {"type": "string"}}, "create_file"),
            "edit_file": ("Replace old_text (required: lines copied exactly from the file, occurring once) with new_text. To add code, use the lines it should follow as old_text and repeat them at the start of new_text. Pass edits=[{old_text,new_text},...] for several replacements in one file", {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}, "edits": {"type": "array"}}, "edit_file"),
            "apply_patch": ("Propose applying a unified diff to one file", {"path": {"type": "string"}, "patch": {"type": "string"}}, "apply_patch"),
            "delete_file": ("Propose deleting a file; requires user approval", {"path": {"type": "string"}}, "delete_file"),
        }
        for name, (description, props, operation) in schemas.items():
            self.register(ModificationTool(self.changes, name, description, props, operation))
        for name in ("get_repository_map","find_symbol","get_symbol_definition","find_references","get_dependencies","get_file_context","search_repository"):
            self.register(RepoTool(self.index,name))
        from kido.tools.buildlog import AnalyzeBuildLogTool
        self.register(AnalyzeBuildLogTool(self.workspace))
        from kido.tools.project import ProjectTool
        for name in ProjectTool.SPECS:
            self.register(ProjectTool(self.workspace,name))
        for name in ("git_status","git_diff","git_log","git_show","git_branch"):
            self.register(GitTool(self.workspace,name))
        self.lookup_client = lookup_client
        if lookup_client is not None:
            from kido.tools.lookups import LookupTool
            for name in LookupTool.SPECS:
                self.register(LookupTool(lookup_client, name))
        # Set by the agent for each run, so tools can read CI evidence (for example a dependency tree).
        self.evidence = ""
        from kido.tools.transitive import ExplainDependencyTool
        self.register(ExplainDependencyTool(self.workspace, lookup_client, lambda: self.evidence))
        if command_prompt is not None:
            # Only a person can approve running code, so headless runs never get this tool.
            from kido.agent.workflow import detect_test_command
            from kido.tools.testing import RunTestsTool, resolve_test_command
            configured = list(validation_commands)
            self.register(RunTestsTool(self.command_runner,
                                       lambda: resolve_test_command(configured, detect_test_command(self.workspace.root)),
                                       self.known_paths))
        self.pipeline_proposals = None
        if policy is not None and policy.pipeline_files == "escalate":
            from kido.tools.escalation import ProposePipelineChangeTool
            self.pipeline_proposals = ProposePipelineChangeTool(self.workspace)
            self.register(self.pipeline_proposals)

    def known_paths(self):
        """Workspace-relative paths from the index, so paths in logs can be mapped onto real files."""
        try:
            return [row[0] for row in self.index.db.execute("SELECT path FROM files LIMIT 50000")]
        except Exception:
            return None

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
                "success": result.get("status") not in {"rejected", "failed"} if isinstance(result, dict) else True,
                "result": result
            }

        except Exception as error:

            return {
                "success": False,
                "error": str(error)
            }

    def close(self, purge=False):
        if self.lookup_client is not None:
            self.lookup_client.close()
        self.index.close()
        self.tasks.db.close()
        if purge:
            # Headless runs work in throwaway clones; drop their caches too.
            for path in (self.index.db_path, self.tasks.db_path):
                try: path.unlink()
                except OSError: pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
