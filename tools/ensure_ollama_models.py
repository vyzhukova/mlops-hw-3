"""Pull required Ollama models once before starting the app container."""
from __future__ import annotations

import json
import os
import time
from urllib.request import Request, urlopen


BASE = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/")
MODELS = [os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text"),
          os.getenv("OLLAMA_MODEL", "qwen3.5:4b")]


def request_json(path: str, body: dict | None = None, timeout: int = 10) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(BASE + path, data=data,
                      headers={"Content-Type": "application/json"} if data else {},
                      method="POST" if data else "GET")
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def installed_names() -> set[str]:
    return {str(item.get("name", "")) for item in request_json("/api/tags").get("models", [])}


def is_installed(model: str, names: set[str]) -> bool:
    if ":" in model:
        return model in names
    return model in names or model + ":latest" in names


def pull(name: str) -> None:
    request = Request(BASE + "/api/pull",
                      data=json.dumps({"name": name, "stream": True}).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
    print(f"Pulling Ollama model {name} (may take several minutes on first start).", flush=True)
    with urlopen(request, timeout=3600) as response:
        for line in response:
            if not line.strip():
                continue
            status = json.loads(line).get("status")
            if status:
                print(f"{name}: {status}", flush=True)


def main() -> None:
    for attempt in range(60):
        try:
            installed_names()
            break
        except Exception:
            if attempt == 59:
                raise
            time.sleep(2)
    for model in MODELS:
        if not is_installed(model, installed_names()):
            pull(model)
    print("Required Ollama models are ready.", flush=True)


if __name__ == "__main__":
    main()
