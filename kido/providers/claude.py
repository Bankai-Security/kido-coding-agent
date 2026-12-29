"""Claude through Anthropic's Messages API, using the official ``anthropic`` SDK (the ``anthropic`` extra).

Kido keeps its conversation in the OpenAI chat format; this provider translates it on every request:

- Prompt caching: one breakpoint on the system prompt (which also covers the tools, rendered before it)
  and top-level automatic caching, which moves a breakpoint to the end of the conversation as it grows.
  Each step then pays full price only for what it added.
- Thinking: current models always think, and their thinking blocks are bound to the conversation that
  produced them. Blocks are passed back unchanged, except where Kido's history compaction has since
  rewritten an earlier message: every block after that edit is dropped (a trailing run, which the API
  allows), so the request is not rejected. A rejection that still happens drops them all and retries once.
- Sampling parameters are not sent: current models reject ``temperature``.
- Retries: the SDK's own retries are off. Failures are converted to the httpx errors
  ``kido.providers.retry`` already handles, so waits honour ``retry-after``, can be cancelled, and are
  reported as ``retry`` events.
- Refusals: on models that support it, a server-side fallback re-runs a declined request on another model
  (``refusal_fallback``). A request that is still declined ends the run with ``ModelRefused``.
"""

import json

import httpx

from kido.providers.base import ModelProvider, StreamCancelled
from kido.providers.retry import with_retries

DEFAULT_MODEL = "claude-opus-5-5"
# Streaming requests can afford a high ceiling; only generated tokens are billed, and thinking counts.
MIN_OUTPUT_TOKENS = 64000
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
# Models that accept the server-side refusal fallback.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Anthropic stop reasons in the vocabulary the agent reads ("length" means the output limit cut it off).
FINISH_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop", "tool_use": "tool_calls",
                  "max_tokens": "length", "refusal": "refusal"}
# An error event inside a stream arrives with HTTP 200; give it the status the same error has as a response.
STREAM_ERROR_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500, "timeout_error": 504}
THINKING_TYPES = {"thinking", "redacted_thinking"}
ENDPOINT = "https://api.anthropic.com/v1/messages"


class ModelRefused(Exception):
    """The model declined the request, and no fallback model took it over."""


class AnthropicProvider(ModelProvider):
    native_default = True
    # Every current Claude model serves at least this; Kido caps the history well below it anyway.
    CONTEXT_TOKENS = 200000

    def context_tokens(self):
        return self.CONTEXT_TOKENS

    def __init__(self, model=DEFAULT_MODEL, api_key=None, endpoint=None, timeout=180, max_tokens=None,
                 reasoning_effort=None, max_retries=5, max_retry_wait=120, refusal_fallback=True, client=None):
        if reasoning_effort is not None and reasoning_effort not in EFFORTS:
            raise ValueError(f"reasoning_effort for Claude must be one of {', '.join(sorted(EFFORTS))}")
        self.model, self.api_key, self.endpoint, self.timeout = model or DEFAULT_MODEL, api_key, endpoint, timeout
        self.max_tokens = max(int(max_tokens or 0), MIN_OUTPUT_TOKENS)
        self.reasoning_effort = reasoning_effort
        self.refusal_fallback = refusal_fallback
        self.client = client
        self.last_usage = None
        self.last_finish_reason = None
        self.last_reasoning = ""
        self.max_retries, self.max_retry_wait = max_retries, max_retry_wait
        self.last_retries = 0
        self.should_stop = self.on_retry = None
        # What the previous request sent (each message without its thinking blocks), to notice history edits.
        self._previous = None
        self._dropped = set()

    # -- public interface ------------------------------------------------------------------

    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        return self._request(messages, None, on_chunk)["content"]

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        """Native tool use. Returns {content, tool_calls:[{id, name, arguments}], provider_blocks}."""
        return self._request(messages, [_tool(schema) for schema in tools], on_chunk)

    def detect(self):
        try:
            self._client().models.retrieve(self.model)
            return {"available": True, "model": self.model, "capabilities": dict(self.capabilities)}
        except Exception as error:  # a missing package, key or model all mean "not available"
            return {"available": False, "error": str(error), "capabilities": dict(self.capabilities)}

    # -- one request -------------------------------------------------------------------------

    def _client(self):
        if self.client is None:
            try:
                import anthropic
            except ImportError as error:
                raise RuntimeError("Provider 'anthropic' needs the anthropic package: "
                                   "pip install 'kido-cli[anthropic]'") from error
            options = {"max_retries": 0, "timeout": self.timeout}
            if self.api_key:
                options["api_key"] = self.api_key
            if self.endpoint:
                options["base_url"] = self.endpoint
            # Without a key, the SDK finds ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
            self.client = anthropic.Anthropic(**options)
        return self.client

    def _request(self, messages, tools, on_chunk):
        def send():
            try:
                return self._stream_once(messages, tools, on_chunk)
            except Exception as error:
                if _bound_elsewhere(error) and not getattr(send, "stripped", False):
                    # A thinking block the edit tracking missed: drop every block and try once more.
                    send.stripped = True
                    self._dropped.update(_signatures(_to_anthropic(messages)[1]))
                    return self._stream_once(messages, tools, on_chunk)
                converted = _as_httpx_error(error)
                if converted is not None:
                    raise converted from error
                raise
        return with_retries(self, send)

    def _params(self, messages, tools):
        system, converted = _to_anthropic(messages)
        self._forget_edited(system, tools, converted)
        converted = [_without_dropped(message, self._dropped) for message in converted]
        converted = [message for message in converted if message["content"]]
        params = {"model": self.model, "max_tokens": int(self.max_tokens), "messages": converted,
                  "cache_control": {"type": "ephemeral"}}
        if system:
            params["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if tools:
            params["tools"] = tools
            params["tool_choice"] = {"type": "auto"}
        if self.reasoning_effort:
            params["output_config"] = {"effort": self.reasoning_effort}
        if self.refusal_fallback and self.model in FALLBACK_MODELS:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    def _stream_once(self, messages, tools, on_chunk):
        params = self._params(messages, tools)
        self.last_finish_reason, self.last_reasoning, self.last_usage = None, "", None
        with self._client().beta.messages.stream(**params) as stream:
            for event in stream:
                if self.should_stop and self.should_stop():
                    raise StreamCancelled("Generation cancelled")
                piece = _event_text(event)
                if piece and on_chunk:
                    on_chunk(piece)
            message = stream.get_final_message()
        return self._read(message)

    def _read(self, message):
        self.last_finish_reason = FINISH_REASONS.get(message.stop_reason, message.stop_reason)
        if message.stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise ModelRefused("The model declined the request" + (f" ({category})" if category else ""))
        usage = message.usage
        written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        self.last_usage = {"prompt_tokens": int(usage.input_tokens or 0) + written + read,
                           "completion_tokens": int(usage.output_tokens or 0),
                           "cache_read_tokens": read, "cache_write_tokens": written}
        blocks = [block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in message.content]
        self.last_reasoning = "".join(block.get("thinking", "") for block in blocks if block["type"] == "thinking")
        return {"content": "".join(block["text"] for block in blocks if block["type"] == "text"),
                "tool_calls": [{"id": block["id"], "name": block["name"], "arguments": json.dumps(block.get("input") or {})}
                               for block in blocks if block["type"] == "tool_use"],
                # Passed back unchanged on the next request: thinking blocks only stay valid that way.
                "provider_blocks": blocks}

    def _forget_edited(self, system, tools, converted):
        """Drop the thinking blocks that an edit to the history (or the system prompt or tools) invalidated."""
        current = {"head": json.dumps([system, sorted(tool["name"] for tool in tools or [])]),
                   "messages": [_fingerprint(message) for message in converted]}
        previous, self._previous = self._previous, current
        if previous is None:
            return
        start = 0 if previous["head"] != current["head"] else None
        if start is None:
            for index, (before, now) in enumerate(zip(previous["messages"], current["messages"])):
                if before != now:
                    start = index
                    break
            else:
                if len(current["messages"]) < len(previous["messages"]):
                    start = len(current["messages"])
        if start is not None:
            self._dropped.update(_signatures(converted[start:]))


# -- conversion ---------------------------------------------------------------------------------

def _tool(schema):
    function = schema.get("function", schema)
    parameters = function.get("parameters") or {}
    return {"name": function["name"], "description": function.get("description", ""),
            "input_schema": {"type": "object", "properties": {}, **parameters}}


def _to_anthropic(messages):
    """OpenAI-format messages -> (system text, Anthropic messages). Consecutive user turns, including
    tool results, are merged into one message, tool results first."""
    system, converted = "", []

    def add(role, blocks):
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": list(blocks)})

    for position, message in enumerate(messages):
        role, content = message["role"], message.get("content")
        if role == "system" and position == 0:
            system = content or ""
        elif role == "tool":
            text = content or "(no output)"
            add("user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": text,
                          **({"is_error": True} if text.startswith('{"success":false') else {})}])
        elif role in {"user", "system"}:
            if content:
                text = content if role == "user" else f"<system-reminder>\n{content}\n</system-reminder>"
                add("user", [{"type": "text", "text": text}])
        elif role == "assistant":
            blocks = message.get("provider_blocks")
            if not isinstance(blocks, list):  # None, or another provider's reasoning (a dict)
                blocks = ([{"type": "text", "text": content}] if content else []) + [
                    {"type": "tool_use", "id": call["id"], "name": call["function"]["name"],
                     "input": _arguments(call["function"].get("arguments"))}
                    for call in message.get("tool_calls") or []]
            if blocks:
                add("assistant", [dict(block) for block in blocks])
    return system, converted


def _arguments(arguments):
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _signature(block):
    return block.get("signature") or block.get("data")


def _signatures(messages):
    return {_signature(block) for message in messages for block in message["content"]
            if block.get("type") in THINKING_TYPES and _signature(block)}


def _without_dropped(message, dropped):
    return {**message, "content": [block for block in message["content"]
                                   if not (block.get("type") in THINKING_TYPES and _signature(block) in dropped)]}


def _fingerprint(message):
    return json.dumps({"role": message["role"], "content": [block for block in message["content"]
                                                            if block.get("type") not in THINKING_TYPES]},
                      sort_keys=True, default=str)


def _event_text(event):
    kind = getattr(event, "type", None)
    if kind == "text":
        return event.text
    if kind == "input_json":
        return event.partial_json
    if kind == "thinking":
        return event.thinking
    return ""


# -- errors ---------------------------------------------------------------------------------------

def _bound_elsewhere(error):
    """The API rejected a thinking block bound to a different version of the conversation."""
    return (type(error).__name__ == "BadRequestError" and "thinking" in str(error)
            and ("different conversation" in str(error) or "signature" in str(error)))


def _as_httpx_error(error):
    """The SDK's error as the httpx error ``with_retries`` understands, or None for anything else."""
    try:
        import anthropic
    except ImportError:
        return None
    if isinstance(error, anthropic.APIConnectionError):  # includes timeouts
        return httpx.TransportError(str(error))
    if not isinstance(error, anthropic.APIStatusError):
        return None
    status = error.status_code
    if status == 200:
        status = STREAM_ERROR_STATUS.get(getattr(error, "type", None), 500)
    headers = dict(error.response.headers) if getattr(error, "response", None) is not None else {}
    request = httpx.Request("POST", ENDPOINT)
    return httpx.HTTPStatusError(f"Anthropic HTTP {status}: {getattr(error, 'message', error)}", request=request,
                                 response=httpx.Response(status, headers=headers, request=request))
