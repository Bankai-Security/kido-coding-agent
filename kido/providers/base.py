from abc import ABC, abstractmethod

import httpx


class StreamCancelled(Exception):
    """Raised by a consumer to close an active streamed response."""


class ProviderUnavailable(httpx.HTTPError):
    """A request kept failing for a passing reason (rate limit, overload, network) and retries ran out,
    or the provider asked for a longer wait than allowed. An httpx.HTTPError, so callers that report
    model errors still catch it."""


class ToolsUnsupported(Exception):
    """The endpoint or model rejected native function calling."""


class ModelProvider(ABC):
    capabilities = {"streaming": True, "structured": True}

    @abstractmethod
    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        raise NotImplementedError

    def detect(self):
        return {"available": True, "capabilities": dict(self.capabilities)}
