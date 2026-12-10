from abc import ABC, abstractmethod


class StreamCancelled(Exception):
    """Raised by a consumer to close an active streamed response."""


class ModelProvider(ABC):
    capabilities = {"streaming": True, "structured": True}

    @abstractmethod
    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        raise NotImplementedError

    def detect(self):
        return {"available": True, "capabilities": dict(self.capabilities)}
