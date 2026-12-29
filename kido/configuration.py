import os
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path


DEFAULTS={"provider":"ollama","model":"qwen2.5-coder:3b","endpoint":"http://127.0.0.1:11434","api_key":None,"context_window":8192,"temperature":0.1,"timeout":180,"context_budget":6000,"command_timeout":600,"session_persistence":True,"validation_commands":[],
          "max_steps":10,"max_history_turns":3,"max_observation_length":6000,"max_output_tokens":1024,
          "history_char_budget":48000,"max_protocol_errors":2,"max_total_tokens":0,
          "lookups":True,"tool_calling":"auto","reasoning_effort":None,
          "max_retries":5,"max_retry_wait":120,"refusal_fallback":True}

# Environment overrides win over files, so a service can be configured without writing config.
ENV_OVERRIDES={"KIDO_PROVIDER":"provider","KIDO_MODEL":"model","KIDO_ENDPOINT":"endpoint","KIDO_API_KEY":"api_key",
             "KIDO_REASONING_EFFORT":"reasoning_effort","KIDO_PRICE_INPUT":"price_input","KIDO_PRICE_OUTPUT":"price_output",
             "KIDO_PRICE_CACHE_READ":"price_cache_read","KIDO_PRICE_CACHE_WRITE":"price_cache_write"}
# Hosted providers get their public endpoint when none was configured, instead of the local Ollama default.
PROVIDER_ENDPOINTS={"openrouter":"https://openrouter.ai/api/v1","openai":"https://api.openai.com/v1"}
# Claude: the SDK knows its endpoint, and finds a key in ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN or an
# `ant auth login` profile when KIDO_API_KEY is not set.
HOSTED_PROVIDERS=set(PROVIDER_ENDPOINTS)|{"anthropic"}

def load_config(workspace=None, trust_workspace=True):
    config=dict(DEFAULTS)
    global_path=Path(os.getenv("APPDATA",Path.home()))/"Kido"/"config.toml"
    project_path=Path(workspace or Path.cwd())/".kido.toml"
    for path in (global_path,project_path):
        if path.is_file():
            try:
                with path.open("rb") as stream: loaded=tomllib.load(stream)
            except (OSError,tomllib.TOMLDecodeError): continue
            if path==project_path and not trust_workspace:
                # An untrusted clone must not redirect Kido (and its API key) to another endpoint,
                # nor raise reasoning effort, which multiplies what each request costs, nor make a
                # rate-limited service run wait for hours, nor change what runs are reported to cost.
                for key in ("endpoint","api_key","provider","model","reasoning_effort","max_retries","max_retry_wait",
                            "price_input","price_output","price_cache_read","price_cache_write"):
                    loaded.pop(key,None)
            config.update(loaded)
    for variable,key in ENV_OVERRIDES.items():
        if os.getenv(variable): config[key]=os.getenv(variable)
    if config["endpoint"]==DEFAULTS["endpoint"] and config["provider"] in PROVIDER_ENDPOINTS:
        config["endpoint"]=PROVIDER_ENDPOINTS[config["provider"]]
    if config["provider"]=="anthropic":
        from kido.providers.claude import DEFAULT_MODEL
        if config["endpoint"]==DEFAULTS["endpoint"]: config["endpoint"]=None
        if config["model"]==DEFAULTS["model"]: config["model"]=DEFAULT_MODEL
    return config


def check_service_config(config):
    """Problems that would make every headless run fail; returned as messages (no secrets)."""
    problems=[]
    anthropic_key=config["provider"]=="anthropic" and (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))
    if config["provider"] in HOSTED_PROVIDERS and not config.get("api_key") and not anthropic_key:
        problems.append(f"KIDO_API_KEY is not set, but provider '{config['provider']}' needs an API key")
    if config["provider"] in HOSTED_PROVIDERS and any(h in str(config["endpoint"] or "") for h in ("127.0.0.1","localhost")):
        problems.append(f"KIDO_ENDPOINT points at {config['endpoint']}, but provider '{config['provider']}' is hosted")
    if not config.get("model") or (config["provider"] in HOSTED_PROVIDERS and config["model"]==DEFAULTS["model"]):
        problems.append("KIDO_MODEL is not set to a model the provider serves (for example an OpenRouter model ID)")
    return problems


def build_provider(config, model=None):
    provider=_make_provider(config, model)
    # Hosted OpenAI-style APIs support function calling reliably; local servers vary by model.
    provider.native_default=config["provider"] in {"openai","openrouter","anthropic"}
    return provider


def _make_provider(config, model=None):
    from kido.providers.ollama import OllamaProvider
    from kido.providers.openai_compatible import OpenAICompatibleProvider
    if config["provider"]=="anthropic":
        from kido.providers.claude import AnthropicProvider
        return AnthropicProvider(model or config["model"], api_key=config.get("api_key"), endpoint=config.get("endpoint"),
                                 timeout=config["timeout"], max_tokens=config.get("max_output_tokens"),
                                 reasoning_effort=config.get("reasoning_effort") or None,
                                 max_retries=int(config.get("max_retries",5)),
                                 max_retry_wait=float(config.get("max_retry_wait",120)),
                                 refusal_fallback=bool(config.get("refusal_fallback",True)))
    if config["provider"] in {"openai-compatible","openai","openrouter","lm-studio"}:
        return OpenAICompatibleProvider(config["endpoint"], model or config["model"], config["timeout"], api_key=config.get("api_key"),
                                        max_tokens=config.get("max_output_tokens"), temperature=config.get("temperature",0.1),
                                        stream_usage=config["provider"] in {"openai","openrouter"},
                                        reasoning_effort=config.get("reasoning_effort") or None,
                                        max_retries=int(config.get("max_retries",5)),
                                        max_retry_wait=float(config.get("max_retry_wait",120)))
    return OllamaProvider(model=model or config["model"], base_url=config["endpoint"], timeout=config["timeout"],
                          context_window=config["context_window"], temperature=config.get("temperature",0.1),
                          max_tokens=config.get("max_output_tokens"))
