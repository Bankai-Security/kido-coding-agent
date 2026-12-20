"""recall_observation: bring back tool output that history compaction removed.

Compaction replaces old tool observations with a one-line note to keep the conversation within its budget
(see ``kido.agent.context.compact_history``). The full text is kept here, under the id the note names, so the
agent can read it again without re-running the tool: a long command, a search, or a file read before it was
edited. Recalled text is the output as it was then; calling the tool again gives a fresh result.
"""

from kido.tools.base import BaseTool

# Characters kept across all elided observations of a run; the oldest go first past this.
MAX_STORED_CHARS = 2_000_000
# Characters returned per call; pass offset for the rest.
PAGE_CHARS = 10000


class RecallObservationTool(BaseTool):
    name = "recall_observation"
    description = ("Show again a tool observation that was elided to save context, by the id its note gives "
                   "(as it was then; call the original tool for a fresh result). offset pages through long ones")
    parameters = {"type": "object", "properties": {"id": {"type": "integer"}, "offset": {"type": "integer"}},
                  "required": ["id"]}

    def __init__(self):
        self.store = {}

    def keep(self, store):
        """Use ``store`` (filled by compaction) as this run's observations, trimming the oldest past the cap."""
        total = sum(len(text) for text in store.values())
        for key in sorted(store):
            if total <= MAX_STORED_CHARS:
                break
            total -= len(store.pop(key))
        self.store = store

    def execute(self, id=None, offset=0):
        try:
            key, start = int(id), max(0, int(offset or 0))
        except (TypeError, ValueError):
            raise ValueError("id must be the number in the elided observation's note")
        if key not in self.store:
            known = ", ".join(str(k) for k in sorted(self.store)[-12:]) or "none yet"
            raise ValueError(f"No elided observation {key}; ids available: {known}. Call the original tool instead.")
        text = self.store[key]
        page = text[start:start + PAGE_CHARS]
        result = {"status": "recalled", "id": key, "chars": len(text), "observation": page}
        if start + PAGE_CHARS < len(text):
            result["next_offset"] = start + PAGE_CHARS
        return result
