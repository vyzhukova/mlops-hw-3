"""Server-controlled intent routing and validated tool contracts."""
import json
import re

from chat_runtime import ChatError


SCHEMAS = {
    "search_knowledge": ({"query": str}, {"documents": list, "backend": str}),
    "get_account": ({}, {"plan": str, "region": str}),
    "get_service_status": ({"service_id": str, "region": str}, {"status": str}),
    "get_ticket": ({"ticket_id": str}, {"ticket_id": str, "status": str}),
    "create_ticket": ({"description": str, "idempotency_key": str}, {"ticket": dict}),
    "prepare_ticket": ({"action": str}, {"proposal_id": str, "version": int}),
    "save_memory": ({}, {"memory_id": str}),
}
SERVICE_TERMS = {
    "upload": r"upload|загруз\w*|выгруз\w*",
    "auth": r"auth|логин\w*|вход\w*|авторизац\w*|аутентификац\w*|sso|войти",
    "search": r"search|поиск\w*|найти",
}


def route(question):
    low = question.casefold()
    ticket = re.search(r"\bT(?:-[0-9a-f]{10}|\d+)\b", question, re.I)
    if ticket and re.search(r"обращен|тикет|заявк|покаж|откро|посмотр|проверь|статус|происход|содержим", low):
        return {"ticket_id": "T" + ticket.group()[1:].lower(), "search": False, "account": False, "service": None}
    service = next((name for name, pattern in SERVICE_TERMS.items()
                    if re.search(r"\b(?:" + pattern + r")\b", low)), None)
    health = re.search(r"статус|сбо[йя]|инцидент|недоступ|работает|не могу|проблем[аыя]|упал|замедлил", low)
    # Explicit troubleshooting evidence in the question still requires documentation.
    guidance = re.search(r"\b\d{3}\b|retry-after|инструкц|почему|как (?:настроить|устранить|исправить)", low)
    if health and service and not guidance:
        return {"search": False, "account": True, "service": service}
    local = re.search(r"наш\w*|мо[ейяихёю]+\b|у нас|текущ\w*|действующ\w*|подключ[её]н\w*", low)
    subscription = re.search(r"тариф\w*|подписк\w*|план\w*|хранилищ\w*|квот\w*|гиб|gib", low)
    capability = re.search(r"saml|sso|разреш[её]н|поддержива|можно|лимит|настро|\d+\s*(?:миб|mib)|верси", low)
    usage = re.search(r"занят|свободн|использован|остал|фактич|заполн", low)
    if local and (subscription or re.search(r"saml|sso", low)):
        return {"search": bool(capability and not usage), "account": True, "service": None}
    return {"search": True, "account": False, "service": None}


def validate_arguments(name, arguments):
    if name not in SCHEMAS:
        raise ChatError("unknown_tool", 422)
    expected, _ = SCHEMAS[name]
    if set(arguments) != set(expected) or any(
        type(arguments[key]) is not kind or not arguments[key].strip() for key, kind in expected.items()
    ):
        raise ChatError("invalid_tool_arguments", 422)
    if name == "get_service_status" and (
        arguments["service_id"] not in SERVICE_TERMS or arguments["region"] not in ("eu", "us")
    ):
        raise ChatError("invalid_tool_arguments", 422)
    if name == "get_ticket" and not re.fullmatch(r"T[A-Za-z0-9-]{1,39}", arguments["ticket_id"]):
        raise ChatError("invalid_tool_arguments", 422)
    if name == "prepare_ticket" and arguments["action"] not in ("prepare", "update"):
        raise ChatError("invalid_tool_arguments", 422)


def invoke(runtime, name, arguments, call, *, log_result=True, summarize=None):
    validate_arguments(name, arguments)
    key = (name, json.dumps(arguments, sort_keys=True))
    if key in runtime.tool_keys:
        raise ChatError("repeated_tool_call", 422)
    if len(runtime.tool_keys) >= runtime.limits["max_tool_calls"]:
        raise ChatError("tool_budget_exhausted", 422)
    runtime.tool_keys.add(key)
    logged_arguments = {key: value for key, value in arguments.items() if key not in
                        ("query", "description", "idempotency_key")}
    with runtime.span("tool", tool=name, arguments=logged_arguments) as span:
        result = call()
        runtime.remaining()
        expected = SCHEMAS[name][1]
        if not isinstance(result, dict) or (
            "error" not in result and any(type(result.get(key)) is not kind for key, kind in expected.items())
        ):
            raise ChatError("invalid_tool_result", 502)
        if log_result:
            entry = {"name": name, "result": summarize(result) if summarize else result,
                     "duration_ms": round(runtime.elapsed() - span["start_ms"], 2)}
            if logged_arguments:
                entry["arguments"] = logged_arguments
            runtime.tools.append(entry)
        return result
