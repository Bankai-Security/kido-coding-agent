import httpx
import json
from kido.providers.base import ModelProvider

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

        if not stream:
            response = httpx.post(f"{self.base_url}/api/chat",json=payload,timeout=self.timeout)
            response.raise_for_status()
            body=response.json()
            self.last_usage=_usage(body)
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
                    break
        return "".join(pieces)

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
