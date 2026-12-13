# API quick reference

All protected routes require `Authorization: Bearer <token>`. JSON content type is required for POST.

Model configuration uses `LLM_PROVIDER=ollama` and `OLLAMA_MODEL` (default `qwen3.5:4b`) for local inference. Ollama is called at `OLLAMA_BASE_URL` (default `http://localhost:11434`) using `POST /api/chat`. `LLM_PROVIDER=deepseek` remains an optional remote mode and uses `DEEPSEEK_API_KEY`.

* `GET /health` reports API/SQLite and the selected LLM provider. It does not probe the local model server.
* `POST /chat` `{ "message": "...", "conversation_id": "optional UUID" }`; optional `Accept: text/event-stream` returns SSE.
* `POST /search` `{ "query": "..." }` filters by authenticated user scope.
* `POST /memory` `{ "text": "..." }`; response includes `memory_id`.
* `POST /memory/update` `{ "memory_id": "...", "text": "..." }` increments version.
* `POST /memory/delete` `{ "memory_id": "..." }` marks a tombstone.
* `POST /confirm` `{ "proposal_id": "...", "confirmation": true, "idempotency_key": "stable-key" }`; omit confirmation or use false and no ticket is created.
* `POST /ticket` `{ "ticket_id": "..." }` returns a ticket only to its tenant (or same-tenant operator).

Errors use JSON `{ "error": "..." }`; inaccessible tickets are reported as 404. An idempotency key is unique across the service and bound to caller and payload hash.
