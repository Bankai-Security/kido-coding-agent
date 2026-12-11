"""Lets a headless run propose a CI pipeline change it is not allowed to write."""

from kido.tools.base import BaseTool
from kido.tools.policy import is_pipeline_file

MAX_PROPOSAL_BYTES = 200_000


class ProposePipelineChangeTool(BaseTool):
    name = "propose_pipeline_change"
    description = (
        "Propose the full new content of a CI pipeline file (for example Jenkinsfile) that you are not "
        "allowed to edit directly. A human reviews and merges it separately; it is not applied here."
    )
    parameters = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["path", "content", "reason"],
    }

    def __init__(self, workspace):
        self.workspace = workspace
        self.proposals = []

    def execute(self, path, content, reason=""):
        target = self.workspace.resolve(path)
        relative = self.workspace.relative(target)
        if not is_pipeline_file(relative):
            raise PermissionError("Only CI pipeline files can be proposed; edit other files directly")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Proposed content is empty")
        if len(content.encode("utf-8")) > MAX_PROPOSAL_BYTES:
            raise ValueError("Proposed content is too large")
        if "jenkinsfile" in relative.lower():
            from kido.tools.syntax import check_jenkinsfile, format_errors
            checked = check_jenkinsfile(content)
            if not checked["ok"]:
                raise ValueError(f"Proposed Jenkinsfile is not valid: {format_errors(checked)}")
        else:
            from kido.tools.syntax import check_syntax, format_errors
            checked = check_syntax(relative, content)
            if not checked["ok"]:
                raise ValueError(f"Proposed {relative} is not valid: {format_errors(checked)}")
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if current == content:
            raise ValueError("Proposed content is identical to the current file")
        proposal = {"kind": "pipeline_file", "path": relative, "proposed_content": content,
                    "current_content": current, "reason": str(reason)[:2000]}
        # Keep only the latest proposal per path.
        self.proposals = [p for p in self.proposals if p["path"] != relative] + [proposal]
        return {"status": "recorded", "path": relative,
                "note": "Recorded for human review. Do not retry; continue with other fixes or finish."}
