from kido.providers.ollama import OllamaProvider
from kido.config import SYSTEM_PROMPT

class KidoAgent:
    
    def __init__(self):
        self.provider = OllamaProvider()
        self.messages = [
            {
                "role": "system", 
                "content": SYSTEM_PROMPT
            }
        ]
    
    def run(self, prompt):
        
        messages = self.messages + [
            {
                "role": "user", 
                "content": prompt
            }
        ]
    
        response = self.provider.chat(messages)

        messages.append({
            "role": "assistant",
            "content": response
        })

        self.messages = messages

        return response