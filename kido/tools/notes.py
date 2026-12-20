"""update_notes: the agent's working memory for one run.

Long runs drop old tool output from the conversation to stay within the history budget, and with it what
the agent learned from that output. Notes are what it keeps on purpose: the plan, facts it confirmed (paths,
symbols, how to reproduce the problem) and approaches that failed. The latest notes are never trimmed (see
``kido.agent.context.compact_history``); earlier versions are, since each call replaces them.

The notes live in the conversation itself, as the tool's latest observation, so checkpoints and resumed runs
keep them without any extra state.
"""

from kido.tools.base import BaseTool

MAX_NOTES_CHARS = 4000

GUIDANCE = """Working notes: old tool output is trimmed from your context as a run grows, but your latest
update_notes call is always kept. After you learn something you will need later, call update_notes with the
complete notes (each call replaces the previous ones), in short sections:
Plan: the remaining steps.
Facts: what you confirmed, with paths, symbols and line numbers (where the problem is, how to reproduce it).
Tried: approaches that failed, and why.
Keep them brief. Notes are your own memory, not evidence: still check files before editing them."""


class UpdateNotesTool(BaseTool):
    name = "update_notes"
    description = ("Replace your working notes (plan, confirmed facts, failed attempts). The latest notes stay in "
                   f"your context when old tool output is trimmed. At most {MAX_NOTES_CHARS} characters")
    parameters = {"type": "object", "properties": {"notes": {"type": "string"}}, "required": ["notes"]}

    def __init__(self):
        self.current = ""

    def execute(self, notes=None):
        if not isinstance(notes, str) or not notes.strip():
            raise ValueError("notes must be a non-empty string: pass the complete notes, which replace the old ones")
        if len(notes) > MAX_NOTES_CHARS:
            raise ValueError(f"notes are {len(notes)} characters; condense them to at most {MAX_NOTES_CHARS}")
        self.current = notes.strip()
        return {"status": "saved", "notes": self.current}
