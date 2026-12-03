import json


class ProtocolError(Exception):
    pass


class AgentProtocol:

    @staticmethod
    def parse(response):

        try:
            data = json.loads(response)

        except json.JSONDecodeError as error:
            raise ProtocolError("Invalid JSON response") from error

        if not isinstance(data, dict):
            raise ProtocolError("Expected a JSON object")

        action = data.get("action")

        if action == "tool":

            tool = data.get("tool")
            arguments = data.get("arguments", {})

            if not isinstance(tool, str) or not tool.strip():
                raise ProtocolError("Invalid tool name")

            if not isinstance(arguments, dict):
                raise ProtocolError("Invalid tool arguments")

            return {
                "action": "tool",
                "tool": tool,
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

        raise ProtocolError("Unknown action type")