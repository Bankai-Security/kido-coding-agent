import os
import tomllib
from pathlib import Path


DEFAULTS={"provider":"ollama","model":"qwen2.5-coder:3b","endpoint":"http://127.0.0.1:11434","api_key":None,"context_window":8192,"temperature":0.1,"timeout":180,"context_budget":6000,"command_timeout":120,"session_persistence":True,"validation_commands":[],
          "max_steps":10,"max_history_turns":3,"max_observation_length":6000,"max_output_tokens":1024,
          "history_char_budget":48000,"max_protocol_errors":2,"max_total_tokens":0}

# Environment overrides win over files, so a service can be configured without writing config.
ENV_OVERRIDES={"KIDO_PROVIDER":"provider","KIDO_MODEL":"model","KIDO_ENDPOINT":"endpoint","KIDO_API_KEY":"api_key"}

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
                # An untrusted clone must not redirect Kido (and its API key) to another endpoint.
                for key in ("endpoint","api_key","provider","model"): loaded.pop(key,None)
            config.update(loaded)
    for variable,key in ENV_OVERRIDES.items():
        if os.getenv(variable): config[key]=os.getenv(variable)
    return config


def build_provider(config, model=None):
    from kido.providers.ollama import OllamaProvider
    from kido.providers.openai_compatible import OpenAICompatibleProvider
    if config["provider"] in {"openai-compatible","openai","openrouter","lm-studio"}:
        return OpenAICompatibleProvider(config["endpoint"], model or config["model"], config["timeout"], api_key=config.get("api_key"),
                                        max_tokens=config.get("max_output_tokens"), temperature=config.get("temperature",0.1),
                                        stream_usage=config["provider"] in {"openai","openrouter"})
    return OllamaProvider(model=model or config["model"], base_url=config["endpoint"], timeout=config["timeout"],
                          context_window=config["context_window"], temperature=config.get("temperature",0.1),
                          max_tokens=config.get("max_output_tokens"))
