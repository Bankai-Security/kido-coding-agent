import httpx

from kido.config import (
    MODEL_NAME,
    OLLAMA_BASE_URL,
    MODEL_TIMEOUT,
    CONTEXT_WINDOW
)


class OllamaProvider:

    def __init__(self):
        self.model = MODEL_NAME
        self.base_url = OLLAMA_BASE_URL

    def chat(self, messages, structured=False):

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": 0.1,
                "num_ctx": CONTEXT_WINDOW,
                "num_predict": 1024
            }
        }

        if structured:
            payload["format"] = "json"

        response = httpx.post(
            f"{self.base_url}/api/chat",
            json=payload,
            timeout=MODEL_TIMEOUT
        )

        response.raise_for_status()

        data = response.json()

        return data["message"]["content"]