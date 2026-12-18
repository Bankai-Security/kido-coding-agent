import json
import re


class ProtocolError(Exception):
    pass


FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _first_json_object(text):
    """Find the first balanced {...} in text, respecting strings."""
    start = text.find("{")
    while start != -1:
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start:index + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def _load(response):
    """Strict JSON first; then tolerate the usual wrappers models add (code fences, prose, <think> blocks)."""
    try:
        return json.loads(response)
    except (json.JSONDecodeError, TypeError):
        pass
    text = re.sub(r"<think>.*?</think>", "", str(response or ""), flags=re.S).strip()
    for candidate in [m.group(1) for m in FENCE.finditer(text)] + [text]:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            found = _first_json_object(candidate)
            if found is not None:
                return found
    raise ProtocolError("Invalid JSON response")


FINAL_SYNONYMS = {"final", "finish", "done", "answer", "final_answer"}


class AgentProtocol:

    @staticmethod
    def parse(response, tool_names=None):
        """``tool_names``: registered tools. Small local models often name the tool in ``action``
        and put its arguments beside it ({"action": "read_file", "path": "a.py"}); that shape is
        accepted for a registered tool name only."""

        data = _load(response)

        if not isinstance(data, dict):
            raise ProtocolError("Expected a JSON object")

        action = data.get("action")

        if action in FINAL_SYNONYMS and "answer" in data:
            action = "final"

        shorthand = isinstance(action, str) and tool_names is not None and action.strip() in tool_names
        if action in {"tool", "tool_call"} or shorthand:

            if shorthand:
                tool = action.strip()
                arguments = data.get("arguments", data.get("args"))
                if arguments is None:
                    arguments = {k: v for k, v in data.items() if k not in {"action", "tool", "name"}}
            else:
                tool = data.get("tool") or data.get("name")
                arguments = data.get("arguments", data.get("args", {}))

            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments) if arguments.strip() else {}
                except json.JSONDecodeError as error:
                    raise ProtocolError("Invalid tool arguments") from error

            if arguments is None:
                arguments = {}

            if not isinstance(tool, str) or not tool.strip():
                raise ProtocolError("Invalid tool name")

            if not isinstance(arguments, dict):
                raise ProtocolError("Invalid tool arguments")

            return {
                "action": "tool",
                "tool": tool.strip(),
                "arguments": arguments
            }

        if action == "final":

            answer = data.get("answer")

            if not isinstance(answer, str) or not answer.strip():
                raise ProtocolError("Missing final answer")

            return {
                "action": "final",
                "answer": answer
            }

        raise ProtocolError(f"Unknown action type {str(action)[:40]!r}. To call a tool reply "
                            '{"action": "tool", "tool": "<tool name>", "arguments": {...}}; to finish reply '
                            '{"action": "final", "answer": "..."}')
