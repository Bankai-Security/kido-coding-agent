"""Entry point inside the agent container: ``python -m kido.bench.security.worker TASK.json WORKSPACE``.

TASK.json holds ``{"task": {...}, "settings": {...}}``. The record is printed on the last line after
``common.RESULT_MARKER``. The OpenRouter key comes from the environment (a Modal secret), never from TASK.json.
"""

import json
import sys
from pathlib import Path

from kido.bench.security.common import RESULT_MARKER, solve, workspace_diff


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m kido.bench.security.worker TASK.json WORKSPACE", file=sys.stderr)
        return 2
    payload = json.loads(Path(argv[0]).read_text(encoding="utf-8"))

    def progress(kind, data):
        if kind in {"step", "tool_call", "retry", "error", "review", "review_feedback", "context_compacted"}:
            print(f"[{kind}] {str(data)[:300]}", file=sys.stderr, flush=True)

    def validate(workspace):
        print("KIDO_VALIDATE " + json.dumps(workspace_diff(workspace)), flush=True)
        response = sys.stdin.readline()
        if not response:
            return {"status": "unavailable", "diagnostics": "Validation channel closed"}
        return json.loads(response)

    def command(request):
        # Runs on the host, in the task's own container (kido.bench.security.environment).
        print("KIDO_EXEC " + json.dumps(request), flush=True)
        response = sys.stdin.readline()
        if not response:
            return {"error": "Command channel closed"}
        return json.loads(response)

    record = solve(payload["task"], argv[1], settings=payload.get("settings") or {}, on_event=progress,
                   validate=validate if payload.get("validate") else None,
                   command_request=command if payload.get("commands") else None)
    print(RESULT_MARKER + json.dumps(record, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
