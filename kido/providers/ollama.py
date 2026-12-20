import httpx
import json
from kido.providers.base import ModelProvider, ToolsUnsupported

from kido.config import (
    MODEL_NAME,
    OLLAMA_BASE_URL,
    MODEL_TIMEOUT,
    CONTEXT_WINDOW
)


class OllamaProvider(ModelProvider):

    def __init__(self, model=None, base_url=None, timeout=None, context_window=None, temperature=0.1, max_tokens=None, workspace=None):
        from kido.configuration import load_config
        config=load_config(workspace)
        self.max_tokens = max_tokens or config.get("max_output_tokens") or 1024
        self.model = model or config["model"] or MODEL_NAME
        self.base_url = (base_url or config["endpoint"] or OLLAMA_BASE_URL).rstrip("/")
        self.timeout = timeout or config["timeout"] or MODEL_TIMEOUT
        self.context_window = context_window or config["context_window"] or CONTEXT_WINDOW
        self.temperature = temperature
        self.last_usage = None
        # "length" when num_predict cut the reply off (Ollama's done_reason).
        self.last_finish_reason = None

    def context_tokens(self):
        """The num_ctx sent with every request: the window the model really gets."""
        return int(self.context_window)

    def chat(self, messages, structured=False, stream=False, on_chunk=None):

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": stream,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.context_window,
                "num_predict": self.max_tokens
            }
        }

        if structured:
            payload["format"] = "json"
        self.last_finish_reason = None

        if not stream:
            response = httpx.post(f"{self.base_url}/api/chat",json=payload,timeout=self.timeout)
            response.raise_for_status()
            body=response.json()
            self.last_usage=_usage(body)
            self.last_finish_reason=body.get("done_reason")
            return body["message"]["content"]
        pieces=[]
        with httpx.stream("POST",f"{self.base_url}/api/chat",json=payload,timeout=self.timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line: continue
                item=json.loads(line)
                piece=item.get("message",{}).get("content","")
                pieces.append(piece)
                if on_chunk and piece: on_chunk(piece)
                if item.get("done"):
                    self.last_usage=_usage(item)
                    self.last_finish_reason=item.get("done_reason")
                    break
        return "".join(pieces)

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        """Native function calling through /api/chat (non-streaming; Ollama sends tool calls whole)."""
        converted=[]
        for message in messages:
            if message.get("tool_calls"):
                converted.append({"role":"assistant","content":message.get("content") or "","tool_calls":[
                    {"function":{"name":c["function"]["name"],"arguments":json.loads(c["function"]["arguments"] or "{}")}}
                    for c in message["tool_calls"]]})
            elif message.get("role")=="tool":
                converted.append({"role":"tool","content":message.get("content") or ""})
            else:
                converted.append({"role":message["role"],"content":message.get("content") or ""})
        payload={"model":self.model,"messages":converted,"tools":tools,"stream":False,
                 "options":{"temperature":self.temperature,"num_ctx":self.context_window,"num_predict":self.max_tokens}}
        self.last_finish_reason=None
        response=httpx.post(f"{self.base_url}/api/chat",json=payload,timeout=self.timeout)
        if response.status_code==400 and "tool" in response.text.lower():
            raise ToolsUnsupported(response.text[:200])
        response.raise_for_status()
        body=response.json()
        self.last_usage=_usage(body)
        self.last_finish_reason=body.get("done_reason")
        message=body.get("message") or {}
        if on_chunk and message.get("content"): on_chunk(message["content"])
        return {"content":message.get("content") or "","tool_calls":[
            {"id":f"call_{i}","name":c["function"]["name"],"arguments":c["function"].get("arguments") or {}}
            for i,c in enumerate(message.get("tool_calls") or [])]}

    def detect(self):
        try:
            response=httpx.get(f"{self.base_url}/api/tags",timeout=3)
            response.raise_for_status()
            names=[m.get("name") for m in response.json().get("models",[])]
            return {"available":True,"model_installed":self.model in names,"models":names,"capabilities":dict(self.capabilities)}
        except (httpx.HTTPError,ValueError) as error:
            return {"available":False,"error":str(error),"capabilities":dict(self.capabilities)}


def _usage(item):
    if "prompt_eval_count" not in item and "eval_count" not in item:
        return None
    return {"prompt_tokens": item.get("prompt_eval_count", 0), "completion_tokens": item.get("eval_count", 0)}
