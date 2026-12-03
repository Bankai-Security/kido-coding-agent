from abc import ABC, abstractmethod


class BaseTool(ABC):

    name: str
    description: str
    parameters: dict

    @abstractmethod
    def execute(self, **kwargs):
        pass

    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
            }
        }