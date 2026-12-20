"""Entry point inside the agent container: ``python -m kido.bench.security.worker TASK.json WORKSPACE``.

TASK.json holds ``{"task": {...}, "settings": {...}}``. The record is printed on the last line after
``common.RESULT_MARKER``. The OpenRouter key comes from the environment (a Modal secret), never from TASK.json.
"""

import json
import select
import sys
import threading
import time
from pathlib import Path

from kido.bench.security.common import RESULT_MARKER, solve, workspace_diff


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3):
        print("usage: python -m kido.bench.security.worker TASK.json WORKSPACE [SECONDS]", file=sys.stderr)
        return 2
    payload = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    cancelled = threading.Event()
    deadline = time.monotonic() + float(argv[2]) if len(argv) == 3 else None

    def reply():
        if deadline is not None:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([sys.stdin], [], [], remaining)[0]:
                cancelled.set()
                return ""
        return sys.stdin.readline()

    def progress(kind, data):
        if kind in {"step", "tool_call", "retry", "error", "review", "review_feedback", "context_compacted"}:
            print(f"[{kind}] {str(data)[:300]}", file=sys.stderr, flush=True)

    def validate(workspace):
        print("KIDO_VALIDATE " + json.dumps(workspace_diff(workspace)), flush=True)
        response = reply()
        if not response:
            return {"status": "unavailable", "diagnostics": "Validation channel closed"}
        return json.loads(response)

    def command(request):
        # Runs on the host, in the task's own container (kido.bench.security.environment).
        print("KIDO_EXEC " + json.dumps(request), flush=True)
        response = reply()
        if not response:
            return {"error": "Command channel closed"}
        return json.loads(response)

    timer = None
    if deadline is not None:
        timer = threading.Timer(max(0, deadline - time.monotonic()), cancelled.set)
        timer.daemon = True
        timer.start()
    try:
        settings = {**(payload.get("settings") or {}), "_worker_deadline": deadline}
        record = solve(payload["task"], argv[1], settings=settings, on_event=progress,
                       validate=validate if payload.get("validate") else None, deadline_event=cancelled,
                       command_request=command if payload.get("commands") else None)
    finally:
        if timer:
            timer.cancel()
    print(RESULT_MARKER + json.dumps(record, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
