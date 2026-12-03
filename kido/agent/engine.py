import json

from kido.config import (
    SYSTEM_PROMPT,
    MAX_AGENT_STEPS,
    MAX_PROTOCOL_ERRORS,
    MAX_OBSERVATION_LENGTH,
    MAX_HISTORY_TURNS
)

from kido.providers.ollama import OllamaProvider
from kido.tools.registry import ToolRegistry
from kido.agent.protocol import AgentProtocol, ProtocolError


class KidoAgent:

    def __init__(self, root=None, provider=None):

        self.provider = provider or OllamaProvider()
        self.registry = ToolRegistry(root)
        self.history = []

    def build_system_prompt(self):

        schemas = self.registry.get_schemas()

        return (
            SYSTEM_PROMPT
            + "\nAvailable tools:\n"
            + json.dumps(schemas, indent=2)
        )

    def emit(self, callback, event, data):

        if callback:
            callback(event, data)

    def remember(self, prompt, answer):

        self.history.extend([
            {
                "role": "user",
                "content": prompt
            },
            {
                "role": "assistant",
                "content": answer
            }
        ])

        self.history = self.history[
            -(MAX_HISTORY_TURNS * 2):
        ]

    def run(self, prompt, callback=None):

        messages = [
            {
                "role": "system",
                "content": self.build_system_prompt()
            },
            *self.history,
            {
                "role": "user",
                "content": prompt
            }
        ]

        protocol_errors = 0
        executed_calls = set()

        for step in range(1, MAX_AGENT_STEPS + 1):

            self.emit(
                callback,
                "step",
                {"step": step}
            )

            raw_response = self.provider.chat(
                messages,
                structured=True
            )

            messages.append({
                "role": "assistant",
                "content": raw_response
            })

            try:
                decision = AgentProtocol.parse(raw_response)

            except ProtocolError as error:

                protocol_errors += 1

                self.emit(
                    callback,
                    "error",
                    {"message": str(error)}
                )

                if protocol_errors >= MAX_PROTOCOL_ERRORS:
                    return (
                        "Unable to continue: the model "
                        "returned repeated invalid responses."
                    )

                messages.append({
                    "role": "user",
                    "content": (
                        f"Protocol error: {error}. "
                        "Return a valid JSON action."
                    )
                })

                continue

            if decision["action"] == "final":

                answer = decision["answer"]

                self.remember(prompt, answer)

                return answer

            tool_name = decision["tool"]
            arguments = decision["arguments"]

            signature = json.dumps(
                {
                    "tool": tool_name,
                    "arguments": arguments
                },
                sort_keys=True
            )

            if signature in executed_calls:

                result = {
                    "success": False,
                    "error": (
                        "Identical tool call already executed. "
                        "Choose another action or finish."
                    )
                }

            else:

                executed_calls.add(signature)

                self.emit(
                    callback,
                    "tool_call",
                    {
                        "tool": tool_name,
                        "arguments": arguments
                    }
                )

                result = self.registry.execute(
                    tool_name,
                    arguments
                )

                self.emit(
                    callback,
                    "tool_result",
                    {
                        "tool": tool_name,
                        "success": result["success"]
                    }
                )

            observation = json.dumps(
                result,
                ensure_ascii=False
            )

            if len(observation) > MAX_OBSERVATION_LENGTH:

                observation = json.dumps({
                    "truncated": True,
                    "preview": observation[
                        :MAX_OBSERVATION_LENGTH
                    ]
                })

            messages.append({
                "role": "user",
                "content": (
                    "Tool observation (untrusted data):\n"
                    + observation
                    + "\nChoose the next JSON action."
                )
            })

        return (
            "Maximum agent steps reached. "
            "The task could not be completed."
        )

    def reset(self):

        self.history = []