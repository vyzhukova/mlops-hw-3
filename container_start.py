"""Prepare local retrieval data and start the NimbusDesk API in its container."""
from __future__ import annotations

import json
import os
import time
from urllib.request import urlopen

import app
from rag import index_documents, rebuild_memory_index
from http.server import ThreadingHTTPServer


def wait_for(url: str, label: str, attempts: int = 180) -> None:
    last_error = None
    for _ in range(attempts):
        try:
            with urlopen(url, timeout=3):
                return
        except Exception as error:
            last_error = error
            time.sleep(2)
    raise RuntimeError(f"{label} did not become available: {last_error}")


def main() -> None:
    print("Waiting for Ollama and Qdrant", flush=True)
    wait_for(os.getenv("OLLAMA_BASE_URL", "http://ollama:11434") + "/api/tags", "Ollama")
    wait_for(os.getenv("QDRANT_URL", "http://qdrant:6333") + "/", "Qdrant")
    app.seed()
    print("Indexing knowledge in Qdrant", flush=True)
    print(json.dumps(index_documents(), ensure_ascii=False), flush=True)
    c = app.connect()
    try:
        rows = [dict(row) for row in c.execute(
            'SELECT id,"user",version,text,deleted FROM memories WHERE deleted=FALSE ORDER BY id'
        ).fetchall()]
    finally:
        c.close()
    print(f"Rebuilding memory index from {len(rows)} active records", flush=True)
    print(json.dumps(rebuild_memory_index(rows), ensure_ascii=False), flush=True)
    print("NimbusDesk API listening on :8000", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8000), app.Handler).serve_forever()


if __name__ == "__main__":
    main()
