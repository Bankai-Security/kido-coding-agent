import httpx

from kido.config import MODEL_NAME, OLLAMA_BASE_URL


class OllamaProvider:

    def __init__(self):
        self.model = MODEL_NAME
        self.base_url = OLLAMA_BASE_URL

    def chat(self, messages):

        response = httpx.post(
            f"{self.base_url}/api/chat",
            json={
                "model": self.model,
                "messages": messages,
                "stream": False
            },
            timeout=180.0
        )

        response.raise_for_status()

        return response.json()["message"]["content"]