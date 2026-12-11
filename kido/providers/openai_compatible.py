import httpx
import json
from kido.providers.base import ModelProvider, ToolsUnsupported


class OpenAICompatibleProvider(ModelProvider):
    def __init__(self, endpoint, model, timeout=180, api_key=None, max_tokens=None, temperature=0.1, stream_usage=False):
        self.endpoint=normalize_endpoint(endpoint)
        self.model,self.timeout,self.api_key=model,timeout,api_key
        self.max_tokens,self.temperature=max_tokens,temperature
        # Hosted APIs (OpenAI, OpenRouter) report usage at the end of a stream when asked;
        # some local servers reject the option, so it is opt-in.
        self.stream_usage=stream_usage
        self.last_usage=None
        # OpenRouter shows this name in its dashboard and activity log.
        self.extra_headers={"X-Title":"Kido"} if "openrouter.ai" in self.endpoint else {}

    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        payload={"model":self.model,"messages":messages,"stream":stream,"temperature":self.temperature}
        if self.max_tokens: payload["max_tokens"]=int(self.max_tokens)
        if stream and self.stream_usage: payload["stream_options"]={"include_usage":True}
        if structured: payload["response_format"]={"type":"json_object"}
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            response.raise_for_status()
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            return body["choices"][0]["message"]["content"]
        pieces=[]
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data)
                if item.get("usage"): self.last_usage=_usage(item["usage"])
                if not item.get("choices"): continue
                piece=item["choices"][0].get("delta",{}).get("content","") or ""
                pieces.append(piece)
                if on_chunk and piece: on_chunk(piece)
        return "".join(pieces)

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        """Native function calling. Returns {content, tool_calls:[{id, name, arguments}]}."""
        payload={"model":self.model,"messages":messages,"tools":tools,"tool_choice":"auto","stream":stream,
                 "temperature":self.temperature}
        if self.max_tokens: payload["max_tokens"]=int(self.max_tokens)
        if stream and self.stream_usage: payload["stream_options"]={"include_usage":True}
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            _raise_for_tools(response)
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            message=body["choices"][0]["message"]
            return {"content":message.get("content") or "","tool_calls":[
                {"id":call.get("id") or f"call_{i}","name":call["function"]["name"],
                 "arguments":call["function"].get("arguments") or "{}"} for i,call in enumerate(message.get("tool_calls") or [])]}
        content,calls=[],{}
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            if response.status_code>=400:
                response.read()
            _raise_for_tools(response)
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data)
                if item.get("usage"): self.last_usage=_usage(item["usage"])
                if not item.get("choices"): continue
                delta=item["choices"][0].get("delta") or {}
                piece=delta.get("content") or ""
                if piece:
                    content.append(piece)
                    if on_chunk: on_chunk(piece)
                for part in delta.get("tool_calls") or []:
                    slot=calls.setdefault(part.get("index",len(calls)),{"id":None,"name":"","arguments":""})
                    if part.get("id"): slot["id"]=part["id"]
                    function=part.get("function") or {}
                    if function.get("name"): slot["name"]+=function["name"]
                    if function.get("arguments"):
                        slot["arguments"]+=function["arguments"]
                        if on_chunk: on_chunk(function["arguments"])
        return {"content":"".join(content),"tool_calls":[
            {"id":slot["id"] or f"call_{index}","name":slot["name"],"arguments":slot["arguments"] or "{}"}
            for index,slot in sorted(calls.items())]}

    def detect(self):
        try:
            response=httpx.get(self.endpoint.rsplit("/chat/completions",1)[0]+"/models",timeout=3)
            return {"available":response.is_success,"status_code":response.status_code,"capabilities":dict(self.capabilities)}
        except httpx.HTTPError as error:
            return {"available":False,"error":str(error),"capabilities":dict(self.capabilities)}


def normalize_endpoint(endpoint):
    """Accept a base URL in any common form: host, host/v1, host/api/v1 or the full path."""
    url=endpoint.rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.rsplit("/",1)[-1] in {"v1","v2"} or url.endswith("/openai"):
        return url+"/chat/completions"
    return url+"/v1/chat/completions"


def _usage(usage):
    if not usage:
        return None
    return {"prompt_tokens":usage.get("prompt_tokens"),"completion_tokens":usage.get("completion_tokens")}


def _raise_for_tools(response):
    if response.status_code in {400,404,422,501}:
        text=response.text.lower()
        if "tool" in text or "function" in text:
            raise ToolsUnsupported(f"HTTP {response.status_code}: {response.text[:200]}")
    response.raise_for_status()
