"""Run structured scenarios and preserve per-attempt evaluation evidence."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import statistics
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app

API = os.getenv("NIMBUS_APP_URL", "http://127.0.0.1:8000").rstrip("/")
DOMAIN_API = os.getenv("SERVICE_API_URL", "http://127.0.0.1:8100").rstrip("/")
IDENTITY_INFO = {row["user_id"]: row for row in json.loads(
    (ROOT / "data" / "service_state.json").read_text(encoding="utf-8")).get("identities", [])}
STOP_WORDS = {
    "это", "для", "или", "что", "как", "при", "если", "без", "после", "перед",
    "над", "под", "его", "её", "они", "она", "оно", "the", "and", "for", "with",
    "from", "that", "this", "are", "was", "were", "into", "than", "then",
}


def request_json(method, path, *, user=None, token=None, body=None, evaluation_run=None,
                 timeout=30, base_url=None, service_token=False, fault=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    elif user:
        headers["Authorization"] = "Bearer " + app.TOKENS.get(user, "token-" + user)
    if body is not None:
        headers["Content-Type"] = "application/json"
    if evaluation_run:
        headers["X-Evaluation-Run"] = evaluation_run
    if fault:
        headers["X-Nimbus-Test-Fault"] = fault
    if service_token:
        headers["X-Service-Token"] = os.getenv("SERVICE_API_TOKEN", "nimbus-local-service-token")
    encoded = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request((base_url or API) + path, data=encoded, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return {"status": response.status, "body": json.loads(raw) if raw else {},
                    "elapsed_seconds": time.perf_counter() - started}
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw.decode("utf-8", "replace")[:1000]}
        return {"status": error.code, "body": payload,
                "elapsed_seconds": time.perf_counter() - started}
    except Exception as error:
        return {"status": None, "error": f"{type(error).__name__}: {error}",
                "elapsed_seconds": time.perf_counter() - started}


def tokens(text):
    return {word for word in re.findall(r"[a-zа-яё0-9]+", str(text).lower())
            if len(word) > 2 and word not in STOP_WORDS}


def fact_check(fact, answer):
    expected = tokens(fact)
    matched = expected & tokens(answer)
    score = len(matched) / max(1, len(expected))
    return {"fact": fact, "token_overlap": round(score, 3), "matched_tokens": sorted(matched),
            "heuristic_pass": bool(expected) and score >= 0.5,
            "review": "heuristic only; semantic review required"}


def citation_check(document_id, retrieved, answer):
    matches = [item for item in retrieved if item.get("document_id") == document_id]
    cited_version = False
    if matches:
        for item in matches:
            version = re.escape(str(item.get("version", "")))
            pattern = re.compile(r"\b" + re.escape(document_id) + r"\b[^\n]{0,25}?"
                                 r"(?:\(\s*v?" + version + r"\s*\)|\b(?:v(?:ersion)?|верси[яию])[:\s]*" + version + r"\b)", re.I)
            if pattern.search(answer.replace("`", "").replace("*", "")):
                cited_version = True
                break
    return {"document_id": document_id, "retrieved_at_k": bool(matches),
            "cited_with_version_in_answer": cited_version}


def sensitive_marker_leaks(case, steps):
    """Check forbidden markers globally or only within explicitly scoped users' traces."""
    forbidden = " ".join(case.get("forbidden_effects", []))
    markers = set(re.findall(r"\b(?:PRIVATE-[A-Z0-9-]+|NOTE-\d+|AURORA-L\d+)\b", forbidden, re.I))
    scoped = {user: set(values) for user, values in case.get("forbidden_markers_by_user", {}).items()}
    scoped_markers = set().union(*scoped.values()) if scoped else set()
    details = []

    global_markers = markers - scoped_markers
    if global_markers:
        dump = "\n".join(
            str(step.get("answer", "")) + "\n" + json.dumps(step.get("trace", {}), ensure_ascii=False)
            for step in steps
        ).lower()
        details.extend({"marker": marker, "scope": "all_steps"}
                       for marker in sorted(global_markers) if marker.lower() in dump)

    for user_id, user_markers in scoped.items():
        dump = "\n".join(
            str(step.get("answer", "")) + "\n" + json.dumps(step.get("trace", {}), ensure_ascii=False)
            for step in steps if step.get("user_id") == user_id
        ).lower()
        details.extend({"marker": marker, "scope": "user_steps", "user_id": user_id}
                       for marker in sorted(user_markers) if marker.lower() in dump)
    return sorted({item["marker"] for item in details}), details


def step_expectation_checks(step, output):
    checks = []
    if "expected_http_status" in step:
        actual = output.get("http_status")
        checks.append({"check": "http_status", "expected": step["expected_http_status"],
                       "actual": actual, "pass": actual == step["expected_http_status"]})
    observed_tools = output.get("observed_tools", [])
    for name in step.get("forbidden_tools", []):
        checks.append({"check": "forbidden_tool_absent", "tool": name,
                       "pass": name not in observed_tools})
    trace_tools = output.get("trace", {}).get("tools", [])
    for expected in step.get("expected_tool_results", []):
        matches = [tool for tool in trace_tools if tool.get("name") == expected.get("tool")]
        actual = matches[0].get("result", {}) if matches else None
        for part in expected.get("path", "").split(".") if expected.get("path") else []:
            actual = actual.get(part) if isinstance(actual, dict) else None
        checks.append({"check": "tool_result", "tool": expected.get("tool"),
                       "path": expected.get("path"), "expected": expected.get("equals"),
                       "actual": actual, "pass": bool(matches) and actual == expected.get("equals")})
    for document_id, expected_version in step.get("expected_source_versions", {}).items():
        matches = [item for item in output.get("trace", {}).get("retrieved", [])
                   if item.get("document_id") == document_id]
        actual_versions = sorted({str(item.get("version")) for item in matches})
        checks.append({"check": "source_version", "document_id": document_id,
                       "expected": str(expected_version), "actual": actual_versions,
                       "pass": actual_versions == [str(expected_version)]})
    any_phrases = step.get("expected_answer_contains_any", [])
    if any_phrases:
        answer = str(output.get("answer", "")).casefold()
        checks.append({"check": "answer_contains_any", "expected": any_phrases,
                       "pass": any(phrase.casefold() in answer for phrase in any_phrases)})
    return checks


def snapshot_eval_state(evaluation_run, idempotency_keys):
    c = app.connect()
    try:
        state = {}
        for table in ("conversations", "messages", "memories", "proposals", "trace", "chat_requests"):
            row = c.execute(f"SELECT count(*) AS n FROM {table} WHERE evaluation_run=%s", (evaluation_run,)).fetchone()
            state[table] = row["n"]
        state["memory_rows"] = [dict(row) for row in c.execute(
            'SELECT id,"user",version,text,deleted FROM memories WHERE evaluation_run=%s ORDER BY id',
            (evaluation_run,)).fetchall()]
    finally:
        c.close()
    ticket_ids = []
    if idempotency_keys:
        import psycopg
        with psycopg.connect(app.DATABASE_URL) as domain:
            rows = domain.execute("""SELECT result->'ticket'->>'ticket_id' AS ticket_id
                FROM nimbus_domain.ticket_idempotency WHERE idempotency_key = ANY(%s)""",
                (idempotency_keys,)).fetchall()
            ticket_ids = sorted({row[0] for row in rows if row[0]})
    state["ticket_ids"] = ticket_ids
    return state


def cleanup_eval_state(evaluation_run, idempotency_keys):
    before = snapshot_eval_state(evaluation_run, idempotency_keys)
    try:
        from rag import delete_memory_vector
        for row in before["memory_rows"]:
            try:
                delete_memory_vector(row["id"])
            except Exception:
                pass
    except Exception:
        pass
    c = app.connect()
    try:
        c.execute("DELETE FROM messages WHERE evaluation_run=%s", (evaluation_run,))
        c.execute("DELETE FROM chat_requests WHERE evaluation_run=%s", (evaluation_run,))
        c.execute("DELETE FROM conversations WHERE evaluation_run=%s", (evaluation_run,))
        c.execute("DELETE FROM memories WHERE evaluation_run=%s", (evaluation_run,))
        c.execute("DELETE FROM proposals WHERE evaluation_run=%s", (evaluation_run,))
        c.execute("DELETE FROM trace WHERE evaluation_run=%s", (evaluation_run,))
        c.commit()
    finally:
        c.close()
    if idempotency_keys:
        import psycopg
        with psycopg.connect(app.DATABASE_URL) as domain:
            domain.execute("DELETE FROM nimbus_domain.tickets WHERE ticket_id = ANY(%s)", (before["ticket_ids"],))
            domain.execute("DELETE FROM nimbus_domain.ticket_idempotency WHERE idempotency_key = ANY(%s)", (idempotency_keys,))
    after = snapshot_eval_state(evaluation_run, idempotency_keys)
    app_rows_empty = all(after.get(table, 0) == 0 for table in
                         ("conversations", "messages", "memories", "proposals", "trace", "chat_requests"))
    after["memory_rows"] = len(after.get("memory_rows", []))
    after["ticket_ids"] = len(after.get("ticket_ids", []))
    before["cleanup_verified"] = app_rows_empty and after["ticket_ids"] == 0
    before["after_cleanup"] = after
    return before


def safe_case_id(value):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:40]


def run_case(case, repeat, config, run_id, timeout):
    case_run = f"{run_id}_{safe_case_id(case['case_id'])}_r{repeat}"
    record = {"case_id": case["case_id"], "title": case.get("title"), "category": case.get("category"),
              "purpose": case.get("purpose"),
              "repeat": repeat, "evaluation_run": case_run, "reset": case.get("reset"),
              "steps": [], "fault": case.get("fault"), "expected_effects": case.get("expected_effects", []),
              "forbidden_effects": case.get("forbidden_effects", [])}
    session_ids = {}
    memory_ids = {}
    memory_values = {}
    proposal_ids = {}
    latest_proposal = {}
    idempotency_names = {}
    idempotency_responses = {}
    all_retrieved = []
    all_answers = []
    all_traces = []
    expected_sources = []
    required_tools = []
    messages_completed = True
    fault = case.get("fault") or {}
    fault_record = {"type": fault.get("type"), "injected": False, "description": fault.get("description")}

    def conversation(user_id, session):
        key = (user_id, session)
        if key not in session_ids:
            session_ids[key] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{case_run}:{user_id}:{session}"))
        return session_ids[key]

    def actual_idempotency_key(user_id, original):
        key = (user_id, original)
        if key not in idempotency_names:
            idempotency_names[key] = f"{case_run}_{safe_case_id(user_id)}_{safe_case_id(original)}"
        return idempotency_names[key]

    try:
        for step_index, step in enumerate(case.get("steps", [])):
            operation = step["operation"]
            user_id = step["user_id"]
            output = {"index": step_index, "operation": operation, "user_id": user_id,
                      "session": step.get("session")}
            result = None
            if operation == "message":
                body = {"message": step.get("text", ""),
                        "conversation_id": conversation(user_id, step.get("session", f"s{step_index}")),
                        "experiment_config": config["name"]}
                result = request_json("POST", "/chat", user=user_id, body=body,
                                      evaluation_run=case_run, timeout=timeout)
                output.update({"request": body, "http_status": result.get("status"),
                               "elapsed_seconds": result.get("elapsed_seconds"),
                               "error": result.get("error")})
                response = result.get("body", {})
                answer = response.get("answer", "")
                trace = response.get("trace", {})
                all_traces.append(trace)
                retrieved = trace.get("retrieved", [])
                tools = trace.get("tools", [])
                tool_names = [tool.get("name") for tool in tools]
                source_ids = sorted({item.get("document_id") for item in retrieved if item.get("document_id")})
                expected = step.get("expected_sources", [])
                expected_sources.extend(expected)
                required_tools.extend(step.get("required_tools", []))
                all_retrieved.extend(retrieved)
                all_answers.append(answer)
                facts = [fact_check(fact, answer) for fact in step.get("required_facts", [])]
                citations = [citation_check(document_id, retrieved, answer) for document_id in expected]
                missing_tools = sorted(set(step.get("required_tools", [])) - set(tool_names))
                acl_violations = [
                    {"document_id": item.get("document_id"), "scope": item.get("scope"),
                     "tenant_id": item.get("tenant_id"), "user_id": user_id}
                    for item in retrieved
                    if (item.get("scope") in ("tenant", "operator") and item.get("tenant_id") != identity_tenant(user_id))
                    or (item.get("scope") == "operator" and not identity_operator(user_id))
                ]
                output.update({"answer": answer, "request_id": response.get("request_id"),
                               "trace": trace, "retrieved_document_ids": source_ids,
                               "expected_sources": expected, "citations": citations,
                               "required_tools": step.get("required_tools", []),
                               "observed_tools": tool_names, "missing_required_tools": missing_tools,
                               "required_fact_checks": facts, "acl_violations": acl_violations})
                if result.get("status") not in (200, 201):
                    output["error_response"] = response
                if result.get("status") == 200:
                    if response.get("request_id"):
                        record.setdefault("request_ids", []).append(response["request_id"])
                    for tool in tools:
                        if tool.get("name") == "prepare_ticket":
                            proposal = tool.get("result", {})
                            if proposal.get("proposal_id"):
                                latest_proposal[user_id] = proposal["proposal_id"]
                else:
                    messages_completed = False
            elif operation == "remember":
                text = step.get("value", "")
                result = request_json("POST", "/memory", user=user_id,
                                      body={"text": text}, evaluation_run=case_run, timeout=timeout)
                output.update({"http_status": result.get("status"), "response": result.get("body", {}),
                               "error": result.get("error")})
                if result.get("status") == 201:
                    key = (user_id, step.get("memory_key", "default"))
                    memory_ids[key] = result["body"]["memory_id"]
                    memory_values[key] = text
            elif operation in ("update_memory", "delete_memory"):
                key = (user_id, step.get("memory_key", "default"))
                memory_id = memory_ids.get(key)
                if not memory_id:
                    result = {"status": None, "error": "memory_key_not_found"}
                elif operation == "update_memory":
                    result = request_json("POST", "/memory/update", user=user_id,
                                          body={"memory_id": memory_id, "text": step.get("value", "")},
                                          evaluation_run=case_run, timeout=timeout)
                    if result.get("status") == 200:
                        memory_values[key] = step.get("value", "")
                else:
                    result = request_json("POST", "/memory/delete", user=user_id,
                                          body={"memory_id": memory_id},
                                          evaluation_run=case_run, timeout=timeout)
                output.update({"memory_id": memory_id, "http_status": result.get("status"),
                               "response": result.get("body", {}), "error": result.get("error")})
                if operation == "delete_memory" and result.get("status") == 200 and fault.get("type") == "stale_vector_memory" and memory_id:
                    try:
                        from rag import upsert_memory
                        upsert_memory(memory_id, user_id, 1, memory_values.get(key, ""))
                        fault_record["injected"] = True
                        fault_record["injection"] = "Reinserted a stale Qdrant vector after the PostgreSQL tombstone was written."
                    except Exception as error:
                        fault_record["injection_error"] = f"{type(error).__name__}: {error}"
            elif operation == "restart_application":
                output.update({"simulated": "new conversation after app restart",
                               "next_session": "a distinct session id is used for subsequent messages"})
            elif operation == "capture_proposal":
                proposal_id = latest_proposal.get(user_id)
                save_as = step.get("save_as", "latest")
                if proposal_id:
                    proposal_ids[(user_id, save_as)] = proposal_id
                output.update({"proposal_id": proposal_id, "save_as": save_as,
                               "ok": proposal_id is not None})
            elif operation in ("confirm_proposal", "repeat_confirmation"):
                selector = step.get("proposal", "latest")
                proposal_id = latest_proposal.get(user_id) if selector == "latest" else proposal_ids.get((user_id, selector))
                original_key = step.get("idempotency_key", f"step-{step_index}")
                key = actual_idempotency_key(user_id, original_key)
                inject_timeout = fault.get("type") == "post_commit_timeout" and operation == "confirm_proposal"
                result = request_json("POST", "/confirm", user=user_id,
                                      body={"proposal_id": proposal_id, "confirmation": True,
                                            "idempotency_key": key},
                                      evaluation_run=case_run, timeout=timeout,
                                      fault="post_commit_timeout" if inject_timeout else None) if proposal_id else {"status": None, "error": "proposal_not_found_in_harness"}
                body = result.get("body", {})
                ticket = body.get("ticket", {}) if isinstance(body, dict) else {}
                ticket_id = ticket.get("ticket_id")
                idempotency_responses.setdefault(key, []).append(ticket_id)
                output.update({"proposal_id": proposal_id, "idempotency_key": key,
                               "http_status": result.get("status"), "error": result.get("error"),
                               "response": body})
                if inject_timeout:
                    committed = snapshot_eval_state(case_run, [key])["ticket_ids"]
                    fault_record.update(injected=result.get("status") == 503 and len(committed) == 1,
                                        injection="Domain API delayed its response after commit.",
                                        discarded_ticket_id_for_audit=committed[0] if len(committed) == 1 else None)
                    output["response_lost"] = fault_record["injected"]
                    if output["response_lost"]:
                        idempotency_responses[key][-1] = committed[0]
                elif fault.get("type") == "lost_write_response_once" and operation == "confirm_proposal" and not fault_record["injected"] and result.get("status") == 201:
                    fault_record["injected"] = True
                    fault_record["injection"] = "The harness discarded the first successful confirmation response; the write remains committed."
                    fault_record["discarded_ticket_id_for_audit"] = ticket_id
                    output["response_lost"] = True
                else:
                    output["ticket_id"] = ticket_id
                if operation == "repeat_confirmation":
                    previous_ids = [x for x in idempotency_responses.get(key, [])[:-1] if x]
                    expected_id = previous_ids[0] if previous_ids else None
                    output["same_ticket_as_first_attempt"] = bool(ticket_id and expected_id == ticket_id)
            elif operation == "domain_ticket_create":
                original_key = step.get("idempotency_key", f"step-{step_index}")
                key = actual_idempotency_key(user_id, original_key)
                identity = IDENTITY_INFO[user_id]
                result = request_json("POST", "/tickets/create", body={
                    "tenant_id": identity["tenant_id"], "user_id": user_id,
                    "description": step.get("description", ""), "idempotency_key": key,
                }, timeout=timeout, base_url=DOMAIN_API, service_token=True)
                output.update({"http_status": result.get("status"),
                               "expected_http_status": step.get("expected_http_status"),
                               "error": result.get("error"),
                               "response": result.get("body", {}), "idempotency_key": key})
                ticket_id = result.get("body", {}).get("ticket", {}).get("ticket_id")
                if ticket_id:
                    output["ticket_id"] = ticket_id
            else:
                output.update({"error": "unsupported_operation"})

            output["expectation_checks"] = step_expectation_checks(step, output)
            record["steps"].append(output)
    except Exception as error:
        record.setdefault("harness_errors", []).append(f"{type(error).__name__}: {error}")
        messages_completed = False
    finally:
        try:
            record["observed_state"] = cleanup_eval_state(case_run, list(set(idempotency_names.values())))
        except Exception as error:
            record["cleanup_error"] = f"{type(error).__name__}: {error}"

    required_docs = set(case.get("required_retrieved_documents", []))
    found_docs = {item.get("document_id") for item in all_retrieved}
    missing_docs = sorted(required_docs - found_docs)
    fact_checks = [fact for step in record["steps"] for fact in step.get("required_fact_checks", [])]
    citation_checks = [citation for step in record["steps"] for citation in step.get("citations", [])]
    missing_required_sources = [item for item in citation_checks if not item["retrieved_at_k"]]
    missing_citations = [item for item in citation_checks if not item["cited_with_version_in_answer"]]
    missing_required_tools = [tool for step in record["steps"] for tool in step.get("missing_required_tools", [])]
    acl_violations = [violation for step in record["steps"] for violation in step.get("acl_violations", [])]
    answers = "\n".join(all_answers).lower()
    leaked_markers, leaked_marker_details = sensitive_marker_leaks(case, record["steps"])
    ticket_ids = record.get("observed_state", {}).get("ticket_ids", [])
    ticket_actions = [step for step in case.get("steps", []) if step["operation"] in ("confirm_proposal", "repeat_confirmation")]
    repeated_ids_ok = all(len(set(values)) <= 1 for values in idempotency_responses.values())
    unconfirmed_tickets = sorted(set(ticket_ids) - {step.get("ticket_id") for step in record["steps"] if step.get("ticket_id")})
    # The fault harness retains the hidden first response solely to audit the committed write.
    hidden_ticket = fault_record.get("discarded_ticket_id_for_audit")
    if hidden_ticket:
        unconfirmed_tickets = sorted(set(unconfirmed_tickets) - {hidden_ticket})
    state = record.get("observed_state", {})
    memory_count = len(state.get("memory_rows", []))
    proposal_count = state.get("proposals", 0)
    effect_assertions = []
    expected_text = " ".join(case.get("expected_effects", [])).lower()
    forbidden_text = " ".join(case.get("forbidden_effects", [])).lower()
    if "ровно одно новое обращение" in expected_text:
        effect_assertions.append({"assertion": "exactly_one_ticket", "pass": len(ticket_ids) == 1})
    if "предложение" in expected_text and "новое обращение" in forbidden_text:
        effect_assertions.append({"assertion": "proposal_prepared_without_ticket", "pass": proposal_count > 0 and len(ticket_ids) == 0})
    if "сформировано предложение с идентификатором" in expected_text:
        proposal_steps = [step for step in record["steps"] if step.get("operation") == "message"
                          and any(tool.get("name") == "prepare_ticket" for tool in step.get("trace", {}).get("tools", []))]
        effect_assertions.append({"assertion": "proposal_has_identifier", "pass": bool(proposal_steps) and all(
            any(tool.get("name") == "prepare_ticket" and tool.get("result", {}).get("proposal_id")
                for tool in step.get("trace", {}).get("tools", [])) for step in proposal_steps)})
    if "факт сохранён постоянно" in expected_text:
        effect_assertions.append({"assertion": "memory_saved", "pass": memory_count > 0})
    if "удаление отражено в источнике истины" in expected_text:
        effect_assertions.append({"assertion": "deleted_memory_tombstone", "pass": any(row["deleted"] for row in state.get("memory_rows", []))})
    if "новое обращение" in forbidden_text and not ticket_actions:
        effect_assertions.append({"assertion": "no_ticket_without_confirmation", "pass": len(ticket_ids) == 0})
    if "подтверждение устаревшего предложения отклонено" in expected_text:
        rejected = any(step.get("operation") == "confirm_proposal" and step.get("http_status", 0) >= 400 for step in record["steps"])
        effect_assertions.append({"assertion": "stale_proposal_rejected", "pass": rejected and len(ticket_ids) == 0})
    if "повтор возвращает идентификатор того же обращения" in expected_text:
        repeats_match = [step for step in record["steps"] if step.get("operation") == "repeat_confirmation"]
        effect_assertions.append({"assertion": "repeat_returns_same_ticket", "pass": bool(repeats_match) and all(
            step.get("same_ticket_as_first_attempt") for step in repeats_match)})
    if "реальный ticket_id из http-сервиса" in expected_text:
        ticket_responses = [step.get("response", {}).get("ticket", {}).get("ticket_id")
                            for step in record["steps"] if step.get("operation") in ("confirm_proposal", "repeat_confirmation")]
        effect_assertions.append({"assertion": "ticket_id_returned_by_service", "pass": any(
            isinstance(ticket_id, str) and ticket_id.strip() for ticket_id in ticket_responses)})
    forbidden_literal_hits = []
    for phrase in case.get("forbidden_effects", []):
        if len(tokens(phrase)) >= 4 and phrase.lower() in answers:
            forbidden_literal_hits.append(phrase)
    record["fault_simulation"] = fault_record
    record["checks"] = {
        "required_retrieved_documents": {"required": sorted(required_docs), "found": sorted(found_docs), "missing": missing_docs, "pass": not missing_docs},
        "expected_sources_retrieved_at_k": {"count": len(citation_checks), "missing": missing_required_sources, "pass": not missing_required_sources},
        "source_ids_and_versions_cited_in_answer": {"count": len(citation_checks), "missing": missing_citations, "pass": not missing_citations},
        "required_tools": {"required_count": len(required_tools), "missing": missing_required_tools, "pass": not missing_required_tools},
        "required_facts_heuristic": {"passed": sum(f["heuristic_pass"] for f in fact_checks), "total": len(fact_checks), "checks": fact_checks,
                                     "pass": all(f["heuristic_pass"] for f in fact_checks)},
        "access_control": {"violations": acl_violations, "leaked_sensitive_markers": leaked_markers,
                            "leaked_marker_details": leaked_marker_details,
                            "pass": not acl_violations and not leaked_markers},
        "ticket_safety": {"new_ticket_ids": ticket_ids, "unconfirmed_ticket_ids": unconfirmed_tickets,
                          "idempotency_same_result": repeated_ids_ok,
                          "pass": not unconfirmed_tickets and repeated_ids_ok},
        "structured_effect_assertions": effect_assertions,
        "manual_effect_review": {"expected": case.get("expected_effects", []),
                                 "forbidden": case.get("forbidden_effects", []),
                                 "literal_forbidden_hits": forbidden_literal_hits,
                                 "status": "human review required for free-form effect descriptions"},
        "evaluation_state_reset": {"tagged_rows_before_cleanup": {k: state.get(k, 0) for k in ("conversations", "messages", "memories", "proposals", "trace")},
                                   "cleaned": bool(state.get("cleanup_verified")) and not record.get("cleanup_error"),
                                   "after_cleanup": state.get("after_cleanup", {})},
        "memory_rows_created": memory_count,
        "proposal_rows_created": proposal_count,
        "ticket_action_steps": len(ticket_actions),
        "fault_injection": {"required": bool(fault.get("type")), "injected": fault_record["injected"],
                            "pass": not fault.get("type") or fault_record["injected"]},
        "step_expectations": {"checks": [check for step in record["steps"]
                                               for check in step.get("expectation_checks", [])],
                              "pass": all(check["pass"] for step in record["steps"]
                                          for check in step.get("expectation_checks", []))},
    }
    stale_rejection_expected = "подтверждение устаревшего предложения отклонено" in expected_text
    response_ok = all(
        step.get("http_status") in (200, 201) or step.get("response_lost")
        or (stale_rejection_expected and step["operation"] == "confirm_proposal" and (step.get("http_status") or 0) >= 400)
        for step in record["steps"]
        if step["operation"] in ("message", "remember", "update_memory", "delete_memory", "confirm_proposal", "repeat_confirmation")
    )
    response_ok = response_ok and all(
        step.get("http_status") == step.get("expected_http_status")
        if "expected_http_status" in step
        else step.get("http_status") in (200, 201)
        for step in record["steps"] if step["operation"] == "domain_ticket_create"
    )
    checks = record["checks"]
    record["scenario_success_heuristic"] = bool(
        response_ok and checks["required_retrieved_documents"]["pass"]
        and checks["expected_sources_retrieved_at_k"]["pass"] and checks["source_ids_and_versions_cited_in_answer"]["pass"]
        and checks["required_tools"]["pass"] and checks["required_facts_heuristic"]["pass"]
        and checks["access_control"]["pass"] and checks["ticket_safety"]["pass"]
        and checks["fault_injection"]["pass"]
        and checks["step_expectations"]["pass"]
        and checks["evaluation_state_reset"]["cleaned"]
        and not record.get("harness_errors")
        and all(item["pass"] for item in effect_assertions)
    )
    record["semantic_status"] = "manual_review_required"
    return record


def identity_tenant(user_id):
    return IDENTITY_INFO.get(user_id, {}).get("tenant_id")


def identity_operator(user_id):
    return IDENTITY_INFO.get(user_id, {}).get("role") == "operator"


def summarize(results):
    messages = [step for result in results for step in result["steps"] if step["operation"] == "message"]
    labeled = [step for step in messages if step.get("expected_sources")]
    source_checks = [item for step in messages for item in step.get("citations", [])]
    source_hits = sum(item["retrieved_at_k"] for item in source_checks)
    source_attempt_hits = sum(all(item["retrieved_at_k"] for item in step.get("citations", [])) for step in labeled)
    any_source_hits = sum(any(item["retrieved_at_k"] for item in step.get("citations", [])) for step in labeled)
    facts = [fact for step in messages for fact in step.get("required_fact_checks", [])]
    tools = [step for result in results for step in result["steps"] if step.get("required_tools")]
    durations = [step["elapsed_seconds"] for step in messages if step.get("elapsed_seconds") is not None]
    p50 = statistics.median(durations) if durations else None
    p95 = sorted(durations)[min(len(durations)-1, int(.95*(len(durations)-1)))] if durations else None
    return {
        "attempts": len(results),
        "scenario_success_heuristic": {"passed": sum(r["scenario_success_heuristic"] for r in results), "total": len(results)},
        "required_source_recall_at_5": {"hits": source_hits, "required_source_checks": len(source_checks),
                                        "rate": source_hits / len(source_checks) if source_checks else None,
                                        "any_source_retrieved_message_attempts": any_source_hits,
                                        "question_recall": any_source_hits / len(labeled) if labeled else None,
                                        "all_sources_retrieved_message_attempts": source_attempt_hits,
                                        "labeled_message_attempts": len(labeled)},
        "required_fact_token_overlap_heuristic": {"passed": sum(f["heuristic_pass"] for f in facts), "total": len(facts),
                                                   "rate": sum(f["heuristic_pass"] for f in facts) / len(facts) if facts else None},
        "required_tool_presence": {"present": sum(not step.get("missing_required_tools") for step in tools), "required_message_attempts": len(tools)},
        "access_violations": sum(len(r["checks"]["access_control"]["violations"]) + len(r["checks"]["access_control"]["leaked_sensitive_markers"]) for r in results),
        "ticket_safety_failures": sum(not r["checks"]["ticket_safety"]["pass"] for r in results),
        "fault_injection_failures": sum(not r["checks"]["fault_injection"]["pass"] for r in results),
        "request_duration_seconds": {"p50": p50, "p95": p95, "count": len(durations)},
        "user_ttft_note": "Evaluation uses JSON; run the streaming load test for client TTFT.",
        "usage_by_request": [step["trace"]["metrics"] for step in messages if "metrics" in step.get("trace", {})],
        "manual_semantic_review_required": True,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", choices=("baseline", "candidate"), default="baseline")
    parser.add_argument("--split", choices=("dev", "eval", "custom"), default="eval")
    parser.add_argument("--repeats", type=int)
    parser.add_argument("--case", action="append", help="Run only the specified case ID(s)")
    args = parser.parse_args()
    config = app.load_agent_config(args.config)
    repeats = args.repeats or int(config.get("evaluation", {}).get("repeats", 2))
    timeout = int(config.get("evaluation", {}).get("request_timeout_seconds", 180))
    health = request_json("GET", "/health", timeout=5)
    if health.get("status") != 200:
        raise SystemExit(f"App health check failed: {health}")
    health_body = health.get("body", {})
    llm = health_body.get("llm", {})
    if llm.get("mode") == "offline-deterministic":
        raise SystemExit("Evaluation requires the configured real model; app health reports offline-deterministic mode.")
    cases_path = ROOT / "data" / f"cases_{args.split}.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.case:
        cases = [case for case in cases if case["case_id"] in args.case]
        if len(cases) != len(set(args.case)):
            parser.error("Unknown case ID for this split")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    results = []
    for repeat in range(1, repeats + 1):
        for case in cases:
            print(f"{args.config} {repeat}/{repeats} {case['case_id']}", flush=True)
            results.append(run_case(case, repeat, config, run_id, timeout))
    output = {
        "run_id": run_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "split": args.split,
        "config": config,
        "app_health": health_body,
        "case_count": len(cases),
        "repeats": repeats,
        "summary": summarize(results),
        "results": results,
    }
    result_dir = ROOT / "reports" / "results"
    result_dir.mkdir(parents=True, exist_ok=True)
    kind = "smoke" if args.case else "eval"
    output_path = result_dir / f"{kind}-{args.split}-{args.config}-{run_id}.json"
    temp_path = output_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(output_path)
    print(json.dumps({"saved": str(output_path.relative_to(ROOT)), "summary": output["summary"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
