"""Resolve the provider's public transport before a proxy hides the endpoint."""

import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROUTES_ENV = "REPLAYBOOK_PROVIDER_ROUTES"
LEGACY_ENV = "REPLAYBOOK_CLAUX_PROVIDER_ROUTES"
ROUTES_FILE = "provider-routes.json"
LEGACY_FILE = "claux-provider-routes.json"
PROTOCOLS = ("chat_completions", "openrouter", "responses", "anthropic")


def parse_routes(raw):
    routes = json.loads(raw)
    if not isinstance(routes, dict) or any(route not in PROTOCOLS for route in routes.values()):
        raise ValueError(f"invalid provider routes, expected a map to {', '.join(PROTOCOLS)}")
    return routes


def resolve_routes(provider, *, env=None):
    env = os.environ if env is None else env
    explicit = env.get(ROUTES_ENV) or env.get(LEGACY_ENV)
    if explicit:
        return parse_routes(explicit)
    upstream = env.get("REPLAYBOOK_OPENAI_UPSTREAM", env.get(
        "REPLAYBOOK_OPENROUTER_UPSTREAM", "https://openrouter.ai"
    ))
    if (provider or "").lower() == "openrouter" and urlsplit(upstream).hostname == "openrouter.ai":
        return {"*": "openrouter"}
    return {}


def frozen_routes(directory):
    for name in (ROUTES_FILE, LEGACY_FILE):
        path = directory / name
        if path.is_file():
            return parse_routes(path.read_text())
    return None


def protocol(routes, model):
    return routes.get(model, routes.get("*", "chat_completions"))


def uses_proxy(provider, routes, model):
    # A protocol override changes the wire format, never OpenRouter authentication.
    return (provider or "").lower() == "openrouter" or protocol(routes, model) == "openrouter"


if __name__ == "__main__":
    try:
        routes = frozen_routes(Path(__file__).parent)
        if routes is None:
            routes = resolve_routes(sys.argv[1])
        selected = protocol(routes, sys.argv[2])
        if "--transport" in sys.argv[3:]:
            print(selected, "true" if uses_proxy(sys.argv[1], routes, sys.argv[2]) else "false")
        else:
            print(selected)
    except ValueError as error:
        sys.exit(f"Invalid provider configuration: {error}")
