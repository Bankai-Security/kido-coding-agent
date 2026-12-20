import httpx
import json
from kido.providers.base import ModelProvider, ToolsUnsupported
from kido.providers.retry import with_retries


# OpenRouter's reasoning effort levels; which ones a model honours varies, OpenRouter maps the rest.
REASONING_EFFORTS={"max","xhigh","high","medium","low","minimal","none"}


class OpenAICompatibleProvider(ModelProvider):
    def __init__(self, endpoint, model, timeout=180, api_key=None, max_tokens=None, temperature=0.1, stream_usage=False,
                 reasoning_effort=None, max_retries=5, max_retry_wait=120):
        self.endpoint=normalize_endpoint(endpoint)
        self.model,self.timeout,self.api_key=model,timeout,api_key
        self.max_tokens,self.temperature=max_tokens,temperature
        # Hosted APIs (OpenAI, OpenRouter) report usage at the end of a stream when asked;
        # some local servers reject the option, so it is opt-in.
        self.stream_usage=stream_usage
        # None leaves reasoning at the model's default, which for many hosted models is on, at high effort.
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning_effort must be one of {', '.join(sorted(REASONING_EFFORTS))}")
        self.reasoning_effort=reasoning_effort
        self.last_usage=None
        # Why the last reply ended ("stop", "tool_calls", "length", ...) and the reasoning it streamed.
        # "length" means the output limit cut it off, often while the model was still reasoning.
        self.last_finish_reason=None
        self.last_reasoning=""
        # OpenRouter shows this name in its dashboard and activity log.
        self.extra_headers={"X-Title":"Kido"} if "openrouter.ai" in self.endpoint else {}
        # Rate limits, overload and dropped connections are retried (see kido.providers.retry).
        # The agent sets should_stop (cancellation while waiting) and on_retry (progress events).
        self.max_retries,self.max_retry_wait=max_retries,max_retry_wait
        self.last_retries=0
        self.should_stop=self.on_retry=None

    def _payload(self, messages, stream, **extra):
        payload={"model":self.model,"messages":messages,**extra,"stream":stream,"temperature":self.temperature}
        if self.max_tokens: payload["max_tokens"]=int(self.max_tokens)
        if getattr(self,"reasoning_effort",None): payload["reasoning"]={"effort":self.reasoning_effort}
        if stream and self.stream_usage: payload["stream_options"]={"include_usage":True}
        self.last_finish_reason,self.last_reasoning=None,""
        return payload

    def _read_choice(self, choice, reasoning, on_chunk):
        """Note a streamed choice's finish reason and reasoning; returns its delta."""
        if choice.get("finish_reason"): self.last_finish_reason=choice["finish_reason"]
        delta=choice.get("delta") or {}
        thought=delta.get("reasoning") or delta.get("reasoning_content") or ""
        if thought:
            reasoning.append(thought)
            # Reasoning can run for minutes; passing it on keeps cancellation responsive.
            if on_chunk: on_chunk(thought)
        return delta

    def _read_message(self, body):
        choice=body["choices"][0]
        message=choice["message"]
        self.last_finish_reason=choice.get("finish_reason")
        self.last_reasoning=message.get("reasoning") or message.get("reasoning_content") or ""
        return message

    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        return with_retries(self, lambda: self._chat_once(messages, structured, stream, on_chunk))

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        """Native function calling. Returns {content, tool_calls:[{id, name, arguments}]}."""
        return with_retries(self, lambda: self._chat_tools_once(messages, tools, stream, on_chunk))

    def _chat_once(self, messages, structured, stream, on_chunk):
        payload=self._payload(messages, stream, **({"response_format":{"type":"json_object"}} if structured else {}))
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            response.raise_for_status()
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            return self._read_message(body)["content"]
        pieces,reasoning=[],[]
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data)
                if item.get("usage"): self.last_usage=_usage(item["usage"])
                if not item.get("choices"): continue
                piece=self._read_choice(item["choices"][0],reasoning,on_chunk).get("content") or ""
                pieces.append(piece)
                if on_chunk and piece: on_chunk(piece)
        self.last_reasoning="".join(reasoning)
        return "".join(pieces)

    def _chat_tools_once(self, messages, tools, stream, on_chunk):
        payload=self._payload(messages, stream, tools=tools, tool_choice="auto")
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            _raise_for_tools(response)
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            message=self._read_message(body)
            return {"content":message.get("content") or "","tool_calls":[
                {"id":call.get("id") or f"call_{i}","name":call["function"]["name"],
                 "arguments":call["function"].get("arguments") or "{}"} for i,call in enumerate(message.get("tool_calls") or [])]}
        content,calls,reasoning=[],{},[]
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
                delta=self._read_choice(item["choices"][0],reasoning,on_chunk)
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
        self.last_reasoning="".join(reasoning)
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
    result={"prompt_tokens":usage.get("prompt_tokens"),"completion_tokens":usage.get("completion_tokens")}
    # OpenRouter reports what the request cost, in dollars.
    if isinstance(usage.get("cost"),(int,float)): result["cost"]=float(usage["cost"])
    details=usage.get("prompt_tokens_details") or {}
    if isinstance(details.get("cached_tokens"),int): result["cache_read_tokens"]=details["cached_tokens"]
    return result


def _raise_for_tools(response):
    if response.status_code in {400,404,422,501}:
        text=response.text.lower()
        if "tool" in text or "function" in text:
            raise ToolsUnsupported(f"HTTP {response.status_code}: {response.text[:200]}")
    response.raise_for_status()
