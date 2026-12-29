import httpx
import json
from kido.providers.base import ModelProvider, ToolsUnsupported
from kido.providers.retry import with_retries


class ReasoningRejected(Exception):
    """The server refused an assistant message that carried the model's earlier reasoning."""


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
        # The reasoning of the last reply, in the fields the server used, to send back on the next
        # request (see _messages). DeepSeek rejects a tool-calling request that leaves it out, and
        # OpenRouter needs it for the model to keep its train of thought across tool calls.
        self.last_replay=None
        self.replay_reasoning=True
        # Earlier turns' reasoning may be left out (kido.agent.context.trim_reasoning); a server that refuses
        # that gets all of it again, from then on.
        self.trim_reasoning=True
        self._sent_trimmed=False
        # OpenRouter shows this name in its dashboard and activity log.
        self.extra_headers={"X-Title":"Kido"} if "openrouter.ai" in self.endpoint else {}
        # Rate limits, overload and dropped connections are retried (see kido.providers.retry).
        # The agent sets should_stop (cancellation while waiting) and on_retry (progress events).
        self.max_retries,self.max_retry_wait=max_retries,max_retry_wait
        self.last_retries=0
        self.should_stop=self.on_retry=None

    def _messages(self, messages):
        """Wire messages: each assistant reply carries back the reasoning it was generated with.

        The engine keeps it in ``provider_blocks``, opaque to it. A list there is another provider's
        format (Claude's content blocks) and is not sent."""
        wire=[]
        self._sent_trimmed=False
        for message in messages:
            if "trimmed_blocks" in message:
                trimmed=message.get("trimmed_blocks")
                message={k:v for k,v in message.items() if k!="trimmed_blocks"}
                if self.trim_reasoning: self._sent_trimmed=True
                else: message["provider_blocks"]=trimmed
            if "provider_blocks" not in message:
                wire.append(message)
                continue
            blocks=message.get("provider_blocks")
            message={k:v for k,v in message.items() if k!="provider_blocks"}
            if self.replay_reasoning and message.get("role")=="assistant" and isinstance(blocks,dict):
                message.update(blocks)
            wire.append(message)
        return wire

    def _payload(self, messages, stream, **extra):
        payload={"model":self.model,"messages":self._messages(messages),**extra,"stream":stream,"temperature":self.temperature}
        if self.max_tokens: payload["max_tokens"]=int(self.max_tokens)
        if getattr(self,"reasoning_effort",None): payload["reasoning"]={"effort":self.reasoning_effort}
        if stream and self.stream_usage: payload["stream_options"]={"include_usage":True}
        self.last_finish_reason,self.last_reasoning,self.last_replay=None,"",None
        return payload

    def _read_choice(self, choice, reasoning, on_chunk, replay):
        """Note a streamed choice's finish reason and reasoning; returns its delta."""
        if choice.get("finish_reason"): self.last_finish_reason=choice["finish_reason"]
        delta=choice.get("delta") or {}
        for field in ("reasoning","reasoning_content"):
            if delta.get(field): replay.setdefault("field",field)
        merge_details(replay.setdefault("details",[]),delta.get("reasoning_details"))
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
        field="reasoning_content" if message.get("reasoning_content") and not message.get("reasoning") else "reasoning"
        self._keep_replay(field,self.last_reasoning,message.get("reasoning_details"))
        return message

    def _keep_replay(self, field, text, details):
        replay={}
        if text: replay[field or "reasoning"]=text
        if details: replay["reasoning_details"]=details
        self.last_replay=replay or None

    def chat(self, messages, structured=False, stream=False, on_chunk=None):
        return self._replaying(lambda: with_retries(self, lambda: self._chat_once(messages, structured, stream, on_chunk)))

    def chat_tools(self, messages, tools, stream=False, on_chunk=None):
        """Native function calling. Returns {content, tool_calls:[{id, name, arguments}]}, plus
        provider_blocks (the reasoning to send back with this reply) when the model reasoned."""
        turn=self._replaying(lambda: with_retries(self, lambda: self._chat_tools_once(messages, tools, stream, on_chunk)))
        if self.last_replay: turn["provider_blocks"]=self.last_replay
        return turn

    def _replaying(self, request):
        """A server that refuses replayed reasoning gets requests without it from then on."""
        try:
            return request()
        except ReasoningRejected:
            if self._sent_trimmed:
                self.trim_reasoning=False  # it wants the earlier reasoning back, not none
                return self._replaying(request)
            self.replay_reasoning=False
            return request()

    def _check(self, response, payload, tools=False):
        if response.status_code==400 and self.replay_reasoning and "reasoning" in response.text.lower() and (
                self._sent_trimmed or any(
                key in message for message in payload["messages"] if message.get("role")=="assistant"
                for key in ("reasoning","reasoning_content","reasoning_details"))):
            raise ReasoningRejected(response.text[:200])
        if tools: _raise_for_tools(response)
        else: response.raise_for_status()

    def _chat_once(self, messages, structured, stream, on_chunk):
        payload=self._payload(messages, stream, **({"response_format":{"type":"json_object"}} if structured else {}))
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            self._check(response,payload)
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            return self._read_message(body)["content"]
        pieces,reasoning,replay=[],[],{}
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            if response.status_code>=400:
                response.read()
            self._check(response,payload)
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data)
                if item.get("usage"): self.last_usage=_usage(item["usage"])
                if not item.get("choices"): continue
                piece=self._read_choice(item["choices"][0],reasoning,on_chunk,replay).get("content") or ""
                pieces.append(piece)
                if on_chunk and piece: on_chunk(piece)
        self.last_reasoning="".join(reasoning)
        self._keep_replay(replay.get("field"),self.last_reasoning,replay.get("details"))
        return "".join(pieces)

    def _chat_tools_once(self, messages, tools, stream, on_chunk):
        payload=self._payload(messages, stream, tools=tools, tool_choice="auto")
        headers={**getattr(self,"extra_headers",{}),**({"Authorization":f"Bearer {self.api_key}"} if self.api_key else {})}
        if not stream:
            response=httpx.post(self.endpoint,json=payload,headers=headers,timeout=self.timeout)
            self._check(response,payload,tools=True)
            body=response.json()
            self.last_usage=_usage(body.get("usage"))
            message=self._read_message(body)
            return {"content":message.get("content") or "","tool_calls":[
                {"id":call.get("id") or f"call_{i}","name":call["function"]["name"],
                 "arguments":call["function"].get("arguments") or "{}"} for i,call in enumerate(message.get("tool_calls") or [])]}
        content,calls,reasoning,replay=[],{},[],{}
        with httpx.stream("POST",self.endpoint,json=payload,headers=headers,timeout=self.timeout) as response:
            if response.status_code>=400:
                response.read()
            self._check(response,payload,tools=True)
            for line in response.iter_lines():
                if not line or not line.startswith("data:"): continue
                data=line[5:].strip()
                if data=="[DONE]": break
                item=json.loads(data)
                if item.get("usage"): self.last_usage=_usage(item["usage"])
                if not item.get("choices"): continue
                delta=self._read_choice(item["choices"][0],reasoning,on_chunk,replay)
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
        self._keep_replay(replay.get("field"),self.last_reasoning,replay.get("details"))
        return {"content":"".join(content),"tool_calls":[
            {"id":slot["id"] or f"call_{index}","name":slot["name"],"arguments":slot["arguments"] or "{}"}
            for index,slot in sorted(calls.items())]}

    def context_tokens(self):
        """The model's context window in tokens, or None when unknown. Set ``context_window`` to state it; for
        OpenRouter it is read once from the model's endpoint list (the pinned provider's, when one is)."""
        if getattr(self, "context_window", None):
            return int(self.context_window)
        if "openrouter.ai" not in self.endpoint or getattr(self, "_context_checked", False):
            return getattr(self, "_context_tokens", None)
        self._context_checked, self._context_tokens = True, None
        base = self.endpoint.rsplit("/chat/completions", 1)[0]
        try:
            response = httpx.get(f"{base}/models/{self.model}/endpoints", timeout=10,
                                 headers={**getattr(self, "extra_headers", {}),
                                          **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})})
            response.raise_for_status()
            self._context_tokens = openrouter_context(response.json(), (getattr(self, "routing", None) or {}).get("order"))
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            pass
        return self._context_tokens

    def detect(self):
        try:
            response=httpx.get(self.endpoint.rsplit("/chat/completions",1)[0]+"/models",timeout=3)
            return {"available":response.is_success,"status_code":response.status_code,"capabilities":dict(self.capabilities)}
        except httpx.HTTPError as error:
            return {"available":False,"error":str(error),"capabilities":dict(self.capabilities)}


def openrouter_context(body, order=None):
    """Context length from OpenRouter's ``/models/{id}/endpoints`` reply: the first pinned provider's, else
    the smallest any endpoint serves (a request may land on any of them)."""
    data = (body or {}).get("data") or {}
    endpoints = [e for e in data.get("endpoints") or [] if isinstance(e, dict) and e.get("context_length")]
    for wanted in order or []:
        for endpoint in endpoints:
            names = {str(endpoint.get(key) or "").lower() for key in ("tag", "provider_name", "name")}
            if any(name == wanted.lower() or name.startswith(wanted.lower() + "/") for name in names):
                return int(endpoint["context_length"])
    if endpoints:
        return min(int(e["context_length"]) for e in endpoints)
    return int(data["context_length"]) if data.get("context_length") else None


def normalize_endpoint(endpoint):
    """Accept a base URL in any common form: host, host/v1, host/api/v1 or the full path."""
    url=endpoint.rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.rsplit("/",1)[-1] in {"v1","v2"} or url.endswith("/openai"):
        return url+"/chat/completions"
    return url+"/v1/chat/completions"


def merge_details(details, chunk):
    """Accumulate streamed reasoning_details (OpenRouter): a piece with the index and type of the
    previous item continues it, so its text is appended; anything else starts a new item."""
    for piece in chunk or []:
        if not isinstance(piece, dict):
            continue
        last=details[-1] if details else None
        if last is not None and piece.get("index",0)==last.get("index",0) and piece.get("type")==last.get("type"):
            for key,value in piece.items():
                if key in {"text","summary","data"} and isinstance(value,str):
                    last[key]=(last.get(key) or "")+value
                elif value is not None and last.get(key) is None:
                    last[key]=value
        else:
            details.append(dict(piece))


def _usage(usage):
    if not usage:
        return None
    result={"prompt_tokens":usage.get("prompt_tokens"),"completion_tokens":usage.get("completion_tokens")}
    # OpenRouter reports what the request cost, in dollars.
    if isinstance(usage.get("cost"),(int,float)): result["cost"]=float(usage["cost"])
    details=usage.get("prompt_tokens_details") or {}
    if isinstance(details.get("cached_tokens"),int): result["cache_read_tokens"]=details["cached_tokens"]
    # DeepSeek's own API reports cache hits at the top level.
    elif isinstance(usage.get("prompt_cache_hit_tokens"),int): result["cache_read_tokens"]=usage["prompt_cache_hit_tokens"]
    return result


def _raise_for_tools(response):
    if response.status_code in {400,404,422,501}:
        text=response.text.lower()
        if "tool" in text or "function" in text:
            raise ToolsUnsupported(f"HTTP {response.status_code}: {response.text[:200]}")
    response.raise_for_status()
