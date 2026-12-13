"""Small local read-only browser for application traces stored in PostgreSQL."""
from __future__ import annotations

import html
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import psycopg


DATABASE_URL = os.getenv("NIMBUS_DATABASE_URL", "postgresql://nimbus:nimbus-local@127.0.0.1:15432/nimbus")
APP_SCHEMA = os.getenv("NIMBUS_APP_SCHEMA", "nimbus_app")


def connect():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def page(title: str, content: str) -> bytes:
    return ("<!doctype html><html lang='ru'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>"
            "body{font:15px system-ui,sans-serif;max-width:1100px;margin:32px auto;padding:0 18px;color:#17202a}"
            "a{color:#1457a6}table{border-collapse:collapse;width:100%;margin-top:20px}"
            "th,td{text-align:left;border-bottom:1px solid #dce2e8;padding:10px;vertical-align:top}"
            "code{font-size:12px;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;"
            "background:#f3f6f8;padding:16px;border-radius:8px} .muted{color:#586574}"
            "</style><body>" + content + "</body></html>").encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/health":
            try:
                with connect() as conn:
                    conn.execute("SELECT 1 FROM nimbus_app.trace LIMIT 1")
                self.send(200, b"ok", "text/plain; charset=utf-8")
            except Exception as error:
                self.send(503, str(error).encode("utf-8", "replace")[:500], "text/plain; charset=utf-8")
            return
        if parsed.path == "/api/traces":
            query = parse_qs(parsed.query)
            try:
                limit = max(1, min(500, int(query.get("limit", ["100"])[0])))
            except ValueError:
                limit = 100
            try:
                with connect() as conn:
                    rows = conn.execute(
                        "SELECT id,created,evaluation_run,payload FROM nimbus_app.trace ORDER BY created DESC LIMIT %s",
                        (limit,)).fetchall()
                result = [{"trace_id": row[0], "created": row[1], "evaluation_run": row[2], "payload": row[3]}
                          for row in rows]
                self.send(200, json.dumps(result, ensure_ascii=False, default=str).encode("utf-8"),
                          "application/json; charset=utf-8")
            except Exception as error:
                self.send(503, json.dumps({"error": str(error)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if parsed.path.startswith("/trace/"):
            trace_id = unquote(parsed.path.removeprefix("/trace/"))
            try:
                with connect() as conn:
                    row = conn.execute(
                        "SELECT id,created,evaluation_run,payload FROM nimbus_app.trace WHERE id=%s",
                        (trace_id,)).fetchone()
                if not row:
                    self.send(404, page("Трасса не найдена", "<p>Трасса не найдена. <a href='/'>К списку</a></p>"))
                    return
                payload = row[3] if isinstance(row[3], dict) else json.loads(row[3])
                body = ("<p><a href='/'>← Все трассы</a></p><h1>Трасса</h1>"
                        f"<p><b>ID:</b> <code>{html.escape(str(row[0]))}</code><br>"
                        f"<b>Время (Unix):</b> {html.escape(str(row[1]))}<br>"
                        f"<b>Evaluation run:</b> {html.escape(str(row[2] or '—'))}</p>"
                        f"<pre>{html.escape(json.dumps(payload, ensure_ascii=False, indent=2, default=str))}</pre>")
                self.send(200, page("Трасса NimbusDesk", body))
            except Exception as error:
                self.send(503, page("Ошибка", f"<h1>Ошибка чтения трассы</h1><pre>{html.escape(str(error))}</pre>"))
            return
        if parsed.path != "/":
            self.send(404, page("Не найдено", "<p>Страница не найдена.</p>"))
            return
        try:
            with connect() as conn:
                rows = conn.execute(
                    "SELECT id,created,evaluation_run,payload FROM nimbus_app.trace ORDER BY created DESC LIMIT 200"
                ).fetchall()
            items = []
            for trace_id, created, evaluation_run, payload in rows:
                payload = payload if isinstance(payload, dict) else json.loads(payload)
                config = payload.get("config", {})
                tools = ", ".join(tool.get("name", "?") for tool in payload.get("tools", [])) or "—"
                sources = ", ".join(source.get("document_id", "?") for source in payload.get("sources", [])) or "—"
                items.append("<tr>"
                             f"<td><a href='/trace/{html.escape(str(trace_id))}'><code>{html.escape(str(trace_id))}</code></a></td>"
                             f"<td>{html.escape(str(created))}</td>"
                             f"<td>{html.escape(str(evaluation_run or '—'))}</td>"
                             f"<td>{html.escape(str(config.get('name', '—')))}</td>"
                             f"<td>{html.escape(tools)}</td><td>{html.escape(sources)}</td></tr>")
            content = ("<h1>NimbusDesk · трассы</h1><p class='muted'>Последние 200 записей из PostgreSQL. "
                       "Просмотр только читает сохранённые трассы.</p>"
                       "<table><thead><tr><th>ID</th><th>Unix time</th><th>Evaluation run</th>"
                       "<th>Конфиг</th><th>Инструменты</th><th>Источники</th></tr></thead><tbody>"
                       + "".join(items) + "</tbody></table>")
            self.send(200, page("Трассы NimbusDesk", content))
        except Exception as error:
            self.send(503, page("Ошибка", f"<h1>Не удалось загрузить трассы</h1><pre>{html.escape(str(error))}</pre>"))


if __name__ == "__main__":
    port = int(os.getenv("TRACE_VIEWER_PORT", "8090"))
    print(f"Trace viewer listening on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
