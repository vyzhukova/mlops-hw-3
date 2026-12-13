"""Streaming Ollama transport and bounded generation retries."""
import http.client
import json
import os

from chat_runtime import ChatError, UpstreamError, safe_error, upstream


def settings(config):
    model = config["model"]
    provider = model.get("provider", "inherit")
    if provider == "inherit":
        provider = os.getenv("LLM_PROVIDER", "offline").strip().lower()
    configured_model = (
        os.getenv("DEEPSEEK_MODEL", "deepseek-flash") if provider == "deepseek"
        else os.getenv("OLLAMA_MODEL") or model.get("name") or "qwen3.5:4b"
    )
    return {
        "provider": provider,
        "model": configured_model,
        "temperature": model.get("temperature", 0),
        "max_output_tokens": model.get("max_output_tokens", 500),
        "timeout_seconds": model.get("timeout_seconds", 120),
    }


def generate(messages, params, runtime, emit):
    provider = params["provider"]
    headers = {"Content-Type": "application/json"}
    if provider == "ollama":
        url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
        body = {"model": params["model"], "messages": messages, "stream": True, "think": False,
                "options": {"num_predict": params["max_output_tokens"], "temperature": params["temperature"]}}
    elif provider == "deepseek":
        key = os.getenv("DEEPSEEK_API_KEY")
        if not key:
            raise ChatError("model_unconfigured")
        url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") + "/responses"
        headers["Authorization"] = "Bearer " + key
        body = {"model": params["model"], "instructions": messages[0]["content"],
                "input": messages[1]["content"], "max_output_tokens": params["max_output_tokens"],
                "temperature": params["temperature"]}
    else:
        raise ChatError("unsupported_provider")
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    for attempt in range(runtime.limits["max_llm_calls"]):
        fragments = []
        has_content = False
        try:
            with runtime.span("llm", attempt=attempt + 1, ttft_ms=None, input_tokens=None,
                              output_tokens=None, cost=None, **params) as call:
                runtime.model_calls.append(call)
                call["cost_reason"] = "local_model" if provider == "ollama" else "tariff_not_configured"

                def push(fragment):
                    nonlocal has_content
                    if not fragment:
                        return
                    runtime.remaining()
                    if not has_content and fragment.strip():
                        has_content = True
                        call["ttft_ms"] = round(runtime.elapsed() - call["start_ms"], 2) if provider == "ollama" else None
                    fragments.append(fragment)
                    emit(fragment)

                with upstream("POST", url, data, headers, params["timeout_seconds"]) as response:
                    if response.status >= 400:
                        raise UpstreamError(response.status, response.getheader("Retry-After"))
                    if provider == "ollama":
                        for line in response:
                            runtime.remaining()
                            if not line.strip():
                                continue
                            chunk = json.loads(line)
                            if chunk.get("error"):
                                raise ChatError("model_stream_error")
                            push(chunk.get("message", {}).get("content", ""))
                            if chunk.get("done") is True:
                                call.update(input_tokens=chunk.get("prompt_eval_count"), output_tokens=chunk.get("eval_count"),
                                            provider_total_ns=chunk.get("total_duration"), done_reason=chunk.get("done_reason"))
                                break
                        else:
                            raise http.client.IncompleteRead(b"")
                    else:
                        payload = json.load(response)
                        usage = payload.get("usage") or {}
                        call.update(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
                        for item in payload.get("output", []):
                            if item.get("type") == "message":
                                for part in item.get("content", []):
                                    if part.get("type") == "output_text":
                                        push(part.get("text", ""))
                if not has_content:
                    raise ChatError("model_empty_response")
                return "".join(fragments)
        except (UpstreamError, OSError, http.client.HTTPException, ValueError) as error:
            if isinstance(error, UpstreamError) and error.status != 429 and error.status < 500:
                raise ChatError("model_" + safe_error(error), 502) from error
            if fragments:
                raise ChatError("model_stream_interrupted", 502) from error
            if attempt + 1 >= runtime.limits["max_llm_calls"]:
                raise ChatError("llm_budget_exhausted", 504 if isinstance(error, TimeoutError) else 503) from error
            retry_after = error.retry_after if isinstance(error, UpstreamError) else None
            try:
                delay = max(0.25 * (attempt + 1), float(retry_after or 0))
            except ValueError:
                delay = 0.25 * (attempt + 1)
            runtime.wait(delay)
