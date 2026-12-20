"""Entry point inside the agent container: ``python -m kido.bench.security.worker TASK.json WORKSPACE``.

TASK.json holds ``{"task": {...}, "settings": {...}}``. The record is printed on the last line after
``common.RESULT_MARKER``. The OpenRouter key comes from the environment (a Modal secret), never from TASK.json.
"""

import json
import sys
import threading
import time
from pathlib import Path

from kido.bench.security.common import RESULT_MARKER, solve, workspace_diff


class Channel:
    """Requests to the host over stdout, replies over stdin, matched by id.

    Parallel attempts send commands and validations at the same time, so each request carries an ``id`` and
    each reply ``{"id", "reply"}``; one reader thread hands replies to whoever waits for them. A request that
    gets no reply before the worker's deadline returns None and sets ``cancelled``."""

    def __init__(self, deadline, cancelled, stdin=None, stdout=None):
        self.deadline, self.cancelled = deadline, cancelled
        self.stdin, self.stdout = stdin or sys.stdin, stdout or sys.stdout
        self.lock = threading.Lock()
        self.pending = {}
        self.next_id = 0
        self.closed = False
        self.reader = None

    def _read(self):
        for line in self.stdin:
            try:
                data = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                slot = self.pending.get(data.get("id")) if isinstance(data, dict) else None
            if slot is not None:
                slot["reply"] = data.get("reply")
                slot["done"].set()
        with self.lock:
            self.closed = True
            for slot in self.pending.values():
                slot["done"].set()

    def request(self, kind, payload):
        with self.lock:
            if self.reader is None:
                self.reader = threading.Thread(target=self._read, daemon=True, name="kido-channel")
                self.reader.start()
            if self.closed:
                return None
            self.next_id += 1
            number = self.next_id
            slot = self.pending[number] = {"done": threading.Event(), "reply": None}
            self.stdout.write(f"{kind} " + json.dumps({"id": number, **payload}) + "\n")
            self.stdout.flush()
        remaining = None if self.deadline is None else max(0, self.deadline - time.monotonic())
        if not slot["done"].wait(remaining):
            self.cancelled.set()
        with self.lock:
            self.pending.pop(number, None)
        return slot["reply"]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3):
        print("usage: python -m kido.bench.security.worker TASK.json WORKSPACE [SECONDS]", file=sys.stderr)
        return 2
    payload = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    cancelled = threading.Event()
    deadline = time.monotonic() + float(argv[2]) if len(argv) == 3 else None
    channel = Channel(deadline, cancelled)

    def progress(kind, data):
        if kind in {"step", "tool_call", "retry", "error", "review", "review_feedback", "context_compacted"}:
            print(f"[{kind}] {str(data)[:300]}", file=sys.stderr, flush=True)

    def validate(workspace):
        response = channel.request("KIDO_VALIDATE", {"patch": workspace_diff(workspace)})
        if not isinstance(response, dict):
            return {"status": "unavailable", "diagnostics": "Validation channel closed"}
        return response

    def command(request):
        # Runs on the host, in the task's own container (kido.bench.security.environment).
        response = channel.request("KIDO_EXEC", request)
        if not isinstance(response, dict):
            return {"error": "Command channel closed"}
        return response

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
