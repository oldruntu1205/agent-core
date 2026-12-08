from .base import Adapter
from .cli import CLIAdapter
from .http_openai import OpenAIHTTPAdapter
from .acp import ACPAdapter
from .metered import Metered

REGISTRY = {"cli": CLIAdapter, "http_openai": OpenAIHTTPAdapter, "acp": ACPAdapter}

def build(name: str, cfg: dict) -> Adapter:
    return REGISTRY[cfg["type"]](name, cfg)
