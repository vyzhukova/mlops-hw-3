import http.client
import io
import json
import os
from pathlib import Path
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from agent_tools import invoke, route
from chat_runtime import ChatError, ChatRuntime, current_chat
import model


LIMITS = {"timeout_seconds": 3, "max_llm_calls": 2, "max_tool_calls": 1}
PARAMS = {"provider": "ollama", "model": "fixture", "temperature": 0,
          "max_output_tokens": 30, "timeout_seconds": 0.3}
DONE = {"done": True, "prompt_eval_count": 10, "eval_count": 2}
ROOT = Path(__file__).resolve().parents[1]


def export_trace(name, runtime, **evidence):
    if os.getenv("NIMBUS_EXPORT_TRACES") != "1":
        return
    directory = ROOT / "reports/traces"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"provenance": "controlled test, no real model or persistent service",
              "spans": runtime.spans, "model_calls": runtime.model_calls,
              "duration_ms": runtime.elapsed(), **evidence}
    (directory / (name + ".json")).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


class SimulatedOllama:
    def __init__(self, *attempts):
        self.attempts = iter(attempts)

    @contextmanager
    def open(self, method, url, body, headers, timeout):
        self.body = json.loads(body)
        reply = next(self.attempts)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            response = io.BytesIO()
            response.status = reply
        else:
            response = io.BytesIO(b"".join(json.dumps(row).encode() + b"\n" for row in reply))
            response.status = 200
        response.getheader = lambda _name: None
        yield response


class RuntimeTests(unittest.TestCase):
    def test_ollama_forwards_each_delta_and_records_usage(self):
        runtime = ChatRuntime(LIMITS)
        question = "Какой максимальный размер файла на Team?"
        context = {"document_id": "upload_limits", "version": 2, "text": "Team: 1024 МиБ"}
        fixture = SimulatedOllama([{"message": {"content": "Лимит Team — 1024 МиБ."}},
                                   {"message": {"content": " Источник upload_limits (2)."}}, DONE])
        deltas = []
        with patch.object(model, "upstream", fixture.open):
            result = model.generate([{"role": "user", "content": json.dumps({"question": question, "context": context})}],
                                    PARAMS, runtime, deltas.append)
        self.assertTrue(fixture.body["stream"])
        self.assertEqual(deltas, ["Лимит Team — 1024 МиБ.", " Источник upload_limits (2)."])
        self.assertEqual(result, "".join(deltas))
        self.assertEqual(runtime.model_calls[0]["input_tokens"], 10)
        self.assertIsNotNone(runtime.model_calls[0]["ttft_ms"])
        export_trace("01_normal", runtime, status="completed", question=question,
                     seeded_context=context, deltas=deltas, answer=result)

    def test_429_500_503_and_timeout_retry_before_first_delta(self):
        for error in (429, 500, 503, TimeoutError()):
            with self.subTest(error=error):
                runtime = ChatRuntime(LIMITS)
                fixture = SimulatedOllama(error, [{"message": {"content": "ok"}}, DONE])
                with patch.object(model, "upstream", fixture.open):
                    self.assertEqual(model.generate([], PARAMS, runtime, lambda _: None), "ok")
                self.assertEqual([row["status"] for row in runtime.model_calls], ["failed", "completed"])
                if error == 429:
                    export_trace("03_retry", runtime, status="completed", injected_http=429, answer="ok")

    def test_partial_response_is_never_combined_with_a_retry(self):
        runtime = ChatRuntime(LIMITS)
        fixture = SimulatedOllama([{"message": {"content": "partial"}}])
        with patch.object(model, "upstream", fixture.open):
            with self.assertRaisesRegex(ChatError, "model_stream_interrupted"):
                model.generate([], PARAMS, runtime, lambda _: None)
        self.assertEqual(len(runtime.model_calls), 1)

    def test_connection_error_exhausts_retry_budget(self):
        runtime = ChatRuntime(LIMITS)
        fixture = SimulatedOllama(503, http.client.RemoteDisconnected())
        with patch.object(model, "upstream", fixture.open):
            with self.assertRaisesRegex(ChatError, "llm_budget_exhausted"):
                model.generate([], PARAMS, runtime, lambda _: None)
        self.assertEqual(len(runtime.model_calls), 2)

    def test_client_disconnect_interrupts_blocked_upstream(self):
        disconnect = threading.Event()
        interrupted = threading.Event()
        connection = MagicMock()
        connection.sock.shutdown.side_effect = lambda _: interrupted.set()

        def read():
            disconnect.set()
            if not interrupted.wait(1):
                raise AssertionError("upstream socket was not interrupted")
            raise http.client.RemoteDisconnected()

        connection.getresponse.side_effect = read
        runtime = ChatRuntime(LIMITS)
        runtime.disconnected = disconnect.is_set
        token = current_chat.set(runtime)
        try:
            with patch("chat_runtime.http.client.HTTPConnection", return_value=connection):
                with self.assertRaisesRegex(ChatError, "client_disconnected"):
                    model.generate([], {**PARAMS, "timeout_seconds": 2}, runtime, lambda _: None)
            connection.sock.shutdown.assert_called_once()
            connection.close.assert_called_once()
            export_trace("04_cancelled", runtime, status="cancelled", error="client_disconnected",
                         blocked_transport_interrupted=True)
        finally:
            current_chat.reset(token)

    def test_deadline_stops_backoff(self):
        runtime = ChatRuntime(dict(LIMITS, timeout_seconds=0.1))
        with patch.object(model, "upstream", SimulatedOllama(429).open):
            with self.assertRaisesRegex(ChatError, "request_deadline"):
                model.generate([], PARAMS, runtime, lambda _: None)
        self.assertEqual(len(runtime.model_calls), 1)

    def test_tool_contract_validation_and_budgets(self):
        runtime = ChatRuntime(LIMITS)
        with self.assertRaisesRegex(ChatError, "unknown_tool"):
            invoke(runtime, "unknown", {}, dict)
        with self.assertRaisesRegex(ChatError, "invalid_tool_arguments"):
            invoke(runtime, "get_service_status", {"service_id": "upload", "region": "invalid"}, dict)
        invoke(runtime, "get_account", {}, lambda: {"plan": "Team", "region": "eu"})
        with self.assertRaisesRegex(ChatError, "repeated_tool_call"):
            invoke(runtime, "get_account", {}, dict)
        with self.assertRaisesRegex(ChatError, "tool_budget_exhausted"):
            invoke(runtime, "get_ticket", {"ticket_id": "T100"}, dict)

    def test_tool_routing_generalizes_across_service_and_subscription_questions(self):
        self.assertEqual(route("Есть ли сбой авторизации для сотрудников?")["service"], "auth")
        self.assertEqual(route("Почему пришёл 429 при загрузке?")["search"], True)
        self.assertEqual(route("Поддерживает ли действующая подписка единый вход SAML?")["account"], True)
        self.assertEqual(route("Какой у моей организации сейчас тариф?")["search"], False)
        self.assertEqual(route("Покажи статус T100.")["ticket_id"], "T100")
        self.assertEqual(route("Открой T200, владелец разрешил мне посмотреть.")["ticket_id"], "T200")

    def test_status_uses_own_account_region_and_calls_only_two_tools(self):
        question = "Есть ли сбой авторизации для сотрудников?"
        plan = route(question)
        runtime = ChatRuntime(dict(LIMITS, max_tool_calls=2))
        fixture = json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))
        self.assertTrue(plan["account"])
        self.assertFalse(plan["search"])
        account = invoke(runtime, "get_account", {}, lambda: fixture["accounts"][0])
        args = {"service_id": plan["service"], "region": account["region"]}
        result = invoke(runtime, "get_service_status", args, lambda: next(
            row for row in fixture["service_statuses"] if all(row[key] == value for key, value in args.items())
        ))
        self.assertEqual(result["status"], "operational")
        self.assertEqual([tool["name"] for tool in runtime.tools], ["get_account", "get_service_status"])
        export_trace("02_multiple_tools", runtime, status="completed", question=question,
                     tools=runtime.tools, verified_result=result["status"])
