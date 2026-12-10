import httpx
import json
from kido.providers.base import ModelProvider


class OpenAICompatibleProvider(ModelProvider):
    def __init__(self, endpoint, model, timeout=180, api_key=None, max_tokens=None, temperature=0.1):
        self.endpoint=endpoint.rstrip("/")
        if not self.endpoint.endswith("/chat/completions"):
            self.endpoint += "/v1/chat/completions"
        self.model,self.timeout,self.api_key=model,timeout,api_key
        self.max_tokens,self.temperature=max_tokens,temperature

    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        payload={"model":self.model,"messages":messages,"stream":stream,"temperature":self.temperature}
        if self.max_tokens: payload["max_tokens"]=int(self.max_tokens)
        if structured: payload["response_format"]={"type":"json_object"}
        headers={"Authorization":f"Bearer {self.api_key}"} if self.api_key else {}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"]
        pieces=[]
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data); piece=item["choices"][0].get("delta",{}).get("content","") or ""
                pieces.append(piece)
                if on_chunk and piece: on_chunk(piece)
        return "".join(pieces)

    def detect(self):
        try:
            response=httpx.get(self.endpoint.rsplit("/chat/completions",1)[0]+"/models",timeout=3)
            return {"available":response.is_success,"status_code":response.status_code,"capabilities":dict(self.capabilities)}
        except httpx.HTTPError as error:
            return {"available":False,"error":str(error),"capabilities":dict(self.capabilities)}
