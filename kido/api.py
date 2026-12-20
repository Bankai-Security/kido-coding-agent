"""Headless Kido: run the agent from code and get a structured result.

    from kido.api import run_task
    result = run_task("/path/to/clone", "Fix the CI failure", evidence=log, policy="remediation")
    for change in result.changed_files: ...

Kido never commits or pushes. The caller owns version control: it takes
``RunResult.changed_files`` and writes them wherever they belong.
"""

import base64
import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from kido import telemetry
from kido.agent.engine import KidoAgent
from kido.agent.review import SelfReviewer
from kido.tools.guard import check_test_weakening
from kido.tools.syntax import check_syntax, format_errors
from kido.tools.policy import EditPolicy

STATUSES = {"completed", "no_change", "escalated", "guard_rejected", "gave_up",
            "budget_exhausted", "cancelled", "error"}

# Hosted models have large windows, but every step resends the conversation, so the
# history budget and the total-token cap are what bound cost. The output limit is only a ceiling:
# reasoning models think before they answer, and a limit they hit wastes the whole reply.
DEFAULT_HEADLESS_BUDGET = {"max_steps": 40, "max_history_turns": 6, "max_observation_length": 12000,
                           "max_output_tokens": 16384, "history_char_budget": 60000, "max_protocol_errors": 3,
                           "max_total_tokens": 400000, "context_budget": 3000}


@dataclass
class RunResult:
    status: str
    summary: str
    changed_files: list = field(default_factory=list)
    steps: int = 0
    escalation: dict = None
    violations: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    review: dict = None
    pr_description: str = None

    def to_dict(self):
        return asdict(self)


def git_blob_sha(data):
    """The SHA git (and the GitHub API) uses for a blob, so callers can detect drift."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def collect_changes(agent):
    """Net change set since the agent was created: one entry per path, first
    state versus what is on disk now. Edits that cancel out are dropped."""
    root = agent.registry.workspace.root
    first = {}
    for entry in agent.registry.changes.journal:
        first.setdefault(entry["path"], entry)
    changes = []
    for path, entry in first.items():
        target = root / path
        after = target.read_bytes() if target.is_file() else None
        before = entry["before_bytes"] if entry["existed"] else None
        if after == before:
            continue
        op = "delete" if after is None else "create" if before is None else "modify"
        before_text = before.decode("utf-8", errors="replace") if before is not None else None
        after_text = after.decode("utf-8", errors="replace") if after is not None else None
        changes.append({
            "path": path,
            "op": op,
            "diff": agent.registry.changes.unified_diff(path, before_text or "", after_text or ""),
            "content": after_text,
            "before_sha": git_blob_sha(before) if before is not None else None,
            "before": before_text,
            "after": after_text,
        })
    return changes


def _encode(data):
    return base64.b64encode(data).decode("ascii") if data is not None else None


def _decode(text):
    return base64.b64decode(text) if text is not None else None


def file_state(agent):
    """Each changed file's original and current bytes, so a resumed run can rebuild its workspace."""
    root = agent.registry.workspace.root
    first = {}
    for entry in agent.registry.changes.journal:
        first.setdefault(entry["path"], entry)
    files = []
    for path, entry in first.items():
        target = root / path
        files.append({"path": path, "existed": entry["existed"],
                      "before": _encode(entry["before_bytes"]) if entry["existed"] else None,
                      "current": _encode(target.read_bytes()) if target.is_file() else None})
    return files


def restore_file_state(agent, files):
    """Put a checkpoint's files back on disk and in the change journal, so the net change set is unchanged.
    Paths go through the workspace boundary, like any edit."""
    workspace = agent.registry.workspace
    for item in files:
        target = workspace.resolve(item["path"])
        current = _decode(item.get("current"))
        if current is None:
            if target.is_file():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(current)
        agent.registry.changes.journal.append({
            "path": workspace.relative(target), "operation": "restore", "existed": bool(item["existed"]),
            "before_bytes": _decode(item.get("before")), "diff": ""})


def public_changes(changes):
    """Drop the full before-text from a change set before it leaves the process."""
    return [{key: value for key, value in change.items() if key not in {"before", "after"}} for change in changes]


def syntax_checks(changes):
    checks = []
    for change in changes:
        if change["after"] is None:
            continue
        result = check_syntax(change["path"], change["after"])
        if result["kind"]:
            checks.append({"path": change["path"], **result})
    return checks


def resolve_policy(policy):
    if policy is None:
        return EditPolicy.for_mode("remediation")
    if isinstance(policy, EditPolicy):
        return policy
    if isinstance(policy, str):
        return EditPolicy.for_mode(policy)
    return EditPolicy.from_dict(policy, default_mode="remediation")


NO_CHANGE_PREFIX = "NO_CHANGE:"
FINISH_NUDGE = (
    "You finished without changing any file or proposing a pipeline change. Describing a fix does not apply it. "
    "If a change in this repository can fix the failure, make it now with the edit tools. If no repository change "
    f"can fix it, reply with one line that starts with '{NO_CHANGE_PREFIX}' followed by the reason."
)


def pipeline_proposals(agent):
    return agent.registry.pipeline_proposals.proposals if agent.registry.pipeline_proposals else []


def finish_gate(agent, inner=None, max_nudges=1):
    """Review hook that stops a run from ending on a plan instead of an edit.

    Models sometimes reply with prose mid-way ("The fix is to update the Dockerfile...") and the engine
    takes any text reply as the final answer. When the run has changed nothing and proposed nothing, the
    model is asked once to apply the fix or to state that no repository change can fix the problem.
    """
    nudged = 0

    def hook(answer):
        nonlocal nudged
        if (nudged < max_nudges and not collect_changes(agent) and not pipeline_proposals(agent)
                and not (answer or "").lstrip().upper().startswith(NO_CHANGE_PREFIX)):
            nudged += 1
            return FINISH_NUDGE
        return inner(answer) if inner else None

    hook.nudges = lambda: nudged
    return hook


def finalize(agent, outcome, *, check_guard=True):
    """Turn an engine outcome into a RunResult, applying the change-set rules."""
    changes = collect_changes(agent)
    proposals = pipeline_proposals(agent)
    escalation = proposals[-1] if proposals else None
    violations = check_test_weakening(changes) if check_guard else []
    checks = syntax_checks(changes)
    if check_guard:
        violations += [f"{c['path']}: invalid {c['kind']} ({format_errors(c)})" for c in checks if not c["ok"] and c["hard"]]
    status = outcome["status"]
    if violations:
        status = "guard_rejected"
    elif status == "completed" and not changes:
        status = "escalated" if escalation else "no_change"
    summary = outcome["answer"] or ""
    if summary.lstrip().upper().startswith(NO_CHANGE_PREFIX):
        summary = summary.lstrip()[len(NO_CHANGE_PREFIX):].strip()
    return RunResult(status=status, summary=summary, changed_files=public_changes(changes),
                     steps=outcome["steps"], escalation=escalation, violations=violations,
                     usage=agent.usage_report(), checks=checks)


def run_task(workspace, goal, *, evidence=None, policy=None, provider=None, budget=None, model=None,
             on_event=None, cancel_event=None, history=None, self_review=True, lookup_client=None,
             tool_calling=None, checkpoint=None, resume=None):
    """Run Kido autonomously on ``workspace`` until it finishes or runs out of budget.

    ``policy`` is an EditPolicy, a mode name or a dict (see ``EditPolicy.from_dict``).
    ``cancel_event`` is a ``threading.Event`` the caller may set to stop the run.
    ``history`` is an optional list of earlier chat messages to continue from.
    ``self_review`` adds one review pass over the final diff (and a PR description).
    ``lookup_client`` overrides the OSV/registry client (for example an offline fixture client).
    ``checkpoint(data)`` receives a JSON-ready checkpoint after every step; ``resume=data`` continues a run
    from one, in a fresh checkout of the same commit.
    """
    with telemetry.span("kido.run", policy=getattr(resolve_policy(policy), "mode", None), model=model,
                        resumed=bool(resume)) as active:
        result = _run_task(workspace, goal, evidence, policy, provider, budget, model, on_event, cancel_event,
                           history, self_review, lookup_client, tool_calling, checkpoint, resume)
        telemetry.annotate(active, status=result.status, steps=result.steps,
                           total_tokens=result.usage.get("total_tokens"), cost_usd=result.usage.get("cost_usd"),
                           changed_files=len(result.changed_files))
        return result


def _run_task(workspace, goal, evidence, policy, provider, budget, model, on_event, cancel_event, history,
              self_review, lookup_client, tool_calling, checkpoint, resume):
    workspace = Path(workspace)
    resolved = resolve_policy(policy)
    merged_budget = {**DEFAULT_HEADLESS_BUDGET, **(budget or {})}
    agent = None
    try:
        agent = KidoAgent(root=workspace, provider=provider, permission_prompt=resolved.approver(), mode="agent",
                          model=model, policy=resolved, budget=merged_budget, autonomous=True,
                          trust_workspace=False, lookup_client=lookup_client, tool_calling=tool_calling)
        if history:
            agent.history = list(history)
        if cancel_event is not None:
            agent.cancel_event = cancel_event
        if resume:
            restore_file_state(agent, resume.get("files") or [])
            if agent.registry.pipeline_proposals is not None:
                agent.registry.pipeline_proposals.proposals = list(resume.get("proposals") or [])
        save = None
        if checkpoint is not None:
            def save(snapshot):
                checkpoint({**snapshot, "files": file_state(agent), "proposals": pipeline_proposals(agent)})
        reviewer = SelfReviewer(agent, goal, evidence, collect_changes=collect_changes,
                                syntax_checks=syntax_checks) if self_review else None
        outcome = agent.run_structured(goal, on_event, evidence=evidence, clear_cancel=False,
                                       include_brief=not history, review_hook=finish_gate(agent, reviewer),
                                       checkpoint=save, resume=resume)
        result = finalize(agent, outcome)
        if reviewer is not None:
            result.review, result.pr_description = reviewer.review, reviewer.pr_description
            result.usage = agent.usage_report()
            if reviewer.review and on_event:
                on_event("review", reviewer.review)
        return result
    except Exception as error:  # A provider or IO failure must still produce a result.
        changes = public_changes(collect_changes(agent)) if agent else []
        return RunResult(status="error", summary=f"{type(error).__name__}: {error}", changed_files=changes,
                         steps=agent.last_step if agent else 0, usage=agent.usage_report() if agent else {})
    finally:
        if agent:
            agent.close(purge=True)


class KidoSession:
    """A multi-turn conversation over one workspace, for interactive use.

    Edits go through ``permission_prompt`` (``(operation, path, diff) -> "approve" |
    "session" | "reject"``), so a UI can show each diff before it lands.
    """

    def __init__(self, workspace, *, permission_prompt, policy="interactive", provider=None, budget=None,
                 model=None):
        self.policy = resolve_policy(policy)
        self.agent = KidoAgent(root=workspace, provider=provider, permission_prompt=permission_prompt, mode="agent",
                               model=model, policy=self.policy, budget={**DEFAULT_HEADLESS_BUDGET, **(budget or {})},
                               autonomous=False, trust_workspace=False)

    def send(self, message, on_event=None):
        first_turn = not self.agent.history
        try:
            outcome = self.agent.run_structured(message, on_event, include_brief=first_turn)
        except Exception as error:
            return RunResult(status="error", summary=f"{type(error).__name__}: {error}",
                             changed_files=public_changes(collect_changes(self.agent)))
        # Interactive edits were approved by a person, so the guard only reports.
        result = finalize(self.agent, outcome, check_guard=False)
        result.violations = check_test_weakening(collect_changes(self.agent))
        return result

    def changes(self):
        return public_changes(collect_changes(self.agent))

    def cancel(self):
        self.agent.cancel()

    def close(self):
        self.agent.close(purge=True)
