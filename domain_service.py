"""HTTP API for NimbusDesk's authoritative account, status, and ticket data."""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.getenv(
    "SERVICE_DATABASE_URL",
    "postgresql://nimbus:nimbus-local@127.0.0.1:15432/nimbus",
)
SERVICE_TOKEN = os.getenv("SERVICE_API_TOKEN", "nimbus-local-service-token")
STATE_FIXTURE = Path(os.getenv("SERVICE_STATE_FIXTURE", ROOT / "data" / "service_state.json"))


class DomainError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=5)


def initialize() -> None:
    state = json.loads(STATE_FIXTURE.read_text(encoding="utf-8"))
    with connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS nimbus_domain")
        # Move tables created by the previous layout into their dedicated schema.
        for table in ("accounts", "identities", "service_statuses", "tickets", "ticket_idempotency"):
            legacy = conn.execute("SELECT to_regclass(%s) AS name", (f"public.{table}",)).fetchone()["name"]
            current = conn.execute("SELECT to_regclass(%s) AS name", (f"nimbus_domain.{table}",)).fetchone()["name"]
            if legacy and not current:
                conn.execute(f"ALTER TABLE public.{table} SET SCHEMA nimbus_domain")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS nimbus_domain.accounts (
                tenant_id TEXT PRIMARY KEY,
                payload JSONB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS nimbus_domain.identities (
                user_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL REFERENCES nimbus_domain.accounts(tenant_id),
                role TEXT NOT NULL CHECK (role IN ('user', 'operator'))
            );
            CREATE TABLE IF NOT EXISTS nimbus_domain.service_statuses (
                service_id TEXT NOT NULL,
                region TEXT NOT NULL,
                payload JSONB NOT NULL,
                PRIMARY KEY (service_id, region)
            );
            CREATE TABLE IF NOT EXISTS nimbus_domain.tickets (
                ticket_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL REFERENCES nimbus_domain.accounts(tenant_id),
                user_id TEXT NOT NULL REFERENCES nimbus_domain.identities(user_id),
                description TEXT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS nimbus_domain.ticket_idempotency (
                idempotency_key TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES nimbus_domain.identities(user_id),
                body_hash TEXT NOT NULL,
                result JSONB
            );
        """)
        for account in state.get("accounts", []):
            conn.execute(
                "INSERT INTO nimbus_domain.accounts (tenant_id, payload) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (account["tenant_id"], Jsonb(account)),
            )
        for user in state.get("identities", []):
            conn.execute(
                "INSERT INTO nimbus_domain.identities (user_id, tenant_id, role) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (user["user_id"], user["tenant_id"], user["role"]),
            )
        for status in state.get("service_statuses", []):
            conn.execute(
                "INSERT INTO nimbus_domain.service_statuses (service_id, region, payload) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (status["service_id"], status["region"], Jsonb(status)),
            )
        for ticket in state.get("tickets", []):
            conn.execute(
                """INSERT INTO nimbus_domain.tickets (ticket_id, tenant_id, user_id, description, status, payload)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (ticket["ticket_id"], ticket["tenant_id"], ticket["user_id"],
                 ticket["description"], ticket.get("status", "open"), Jsonb(ticket)),
            )


def get_identity(user_id: str):
    with connect() as conn:
        return conn.execute(
            "SELECT user_id, tenant_id, role FROM nimbus_domain.identities WHERE user_id = %s", (user_id,)
        ).fetchone()


def get_account(tenant_id: str):
    with connect() as conn:
        row = conn.execute("SELECT payload FROM nimbus_domain.accounts WHERE tenant_id = %s", (tenant_id,)).fetchone()
        return row["payload"] if row else None


def get_status(service_id: str, region: str):
    with connect() as conn:
        row = conn.execute(
            "SELECT payload FROM nimbus_domain.service_statuses WHERE service_id = %s AND region = %s",
            (service_id, region),
        ).fetchone()
        return row["payload"] if row else None


def get_ticket(ticket_id: str, requester: dict):
    with connect() as conn:
        row = conn.execute(
            "SELECT tenant_id, user_id, payload FROM nimbus_domain.tickets WHERE ticket_id = %s",
            (ticket_id,),
        ).fetchone()
    if not row or row["tenant_id"] != requester["tenant_id"]:
        return None
    if requester["role"] != "operator" and row["user_id"] != requester["user_id"]:
        return None
    return row["payload"]


def create_ticket(payload: dict):
    required = ("tenant_id", "user_id", "description", "idempotency_key")
    if any(not isinstance(payload.get(key), str) or not payload[key].strip() for key in required):
        raise DomainError(400, "invalid_ticket_request")
    if len(payload["description"]) > 4000 or len(payload["idempotency_key"]) > 200:
        raise DomainError(400, "ticket_request_too_large")
    digest = hashlib.sha256(payload["description"].encode("utf-8")).hexdigest()
    with connect() as conn:
        identity = conn.execute(
            "SELECT tenant_id FROM nimbus_domain.identities WHERE user_id = %s", (payload["user_id"],)
        ).fetchone()
        if not identity or identity["tenant_id"] != payload["tenant_id"]:
            raise DomainError(403, "ticket_owner_forbidden")
        conn.execute(
            """INSERT INTO nimbus_domain.ticket_idempotency (idempotency_key, user_id, body_hash)
               VALUES (%s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING""",
            (payload["idempotency_key"], payload["user_id"], digest),
        )
        existing = conn.execute(
            "SELECT user_id, body_hash, result FROM nimbus_domain.ticket_idempotency WHERE idempotency_key = %s FOR UPDATE",
            (payload["idempotency_key"],),
        ).fetchone()
        if existing["user_id"] != payload["user_id"] or existing["body_hash"] != digest:
            raise DomainError(409, "idempotency_key_conflict")
        if existing["result"] is not None:
            return existing["result"]
        ticket = {
            "ticket_id": "T-" + uuid.uuid4().hex[:10],
            "tenant_id": payload["tenant_id"],
            "user_id": payload["user_id"],
            "description": payload["description"],
            "status": "open",
        }
        conn.execute(
            """INSERT INTO nimbus_domain.tickets (ticket_id, tenant_id, user_id, description, status, payload)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (ticket["ticket_id"], ticket["tenant_id"], ticket["user_id"], ticket["description"], ticket["status"], Jsonb(ticket)),
        )
        result = {"ticket": ticket}
        conn.execute(
            "UPDATE nimbus_domain.ticket_idempotency SET result = %s WHERE idempotency_key = %s",
            (Jsonb(result), payload["idempotency_key"]),
        )
        return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path != "/health":
            self.send_json(404, {"error": "not_found"})
            return
        try:
            with connect() as conn:
                conn.execute("SELECT 1")
            self.send_json(200, {"service": "nimbus-domain-api", "database": "ok"})
        except Exception:
            self.send_json(503, {"service": "nimbus-domain-api", "database": "unavailable"})

    def do_POST(self):
        if self.headers.get("X-Service-Token") != SERVICE_TOKEN:
            self.send_json(401, {"error": "unauthorized_service"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 65536:
                raise DomainError(400, "invalid_request_size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise DomainError(400, "invalid_request")
            path = urlparse(self.path).path
            if path == "/identity":
                result = get_identity(payload.get("user_id", ""))
                if not result:
                    raise DomainError(404, "identity_not_found")
            elif path == "/account":
                result = get_account(payload.get("tenant_id", ""))
                if not result:
                    raise DomainError(404, "account_not_found")
            elif path == "/service-status":
                result = get_status(payload.get("service_id", ""), payload.get("region", ""))
                if not result:
                    raise DomainError(404, "service_status_not_found")
            elif path == "/tickets/get":
                requester = payload.get("requester", {})
                if not isinstance(requester, dict):
                    raise DomainError(400, "invalid_request")
                result = get_ticket(payload.get("ticket_id", ""), requester)
                if not result:
                    raise DomainError(404, "ticket_not_found")
            elif path == "/tickets/create":
                result = create_ticket(payload)
                if os.getenv("NIMBUS_TEST_FAULTS") == "1" and self.headers.get("X-Nimbus-Test-Fault") == "post_commit_timeout":
                    # The transaction is already committed. Delay past the app's 5 s read timeout.
                    time.sleep(6)
            else:
                raise DomainError(404, "not_found")
            self.send_json(200, result)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except DomainError as exc:
            self.send_json(exc.status, {"error": exc.code})
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self.send_json(400, {"error": "invalid_json"})
        except Exception:
            self.send_json(500, {"error": "internal_error"})


def main():
    last_error = None
    for _ in range(30):
        try:
            initialize()
            break
        except psycopg.OperationalError as exc:
            last_error = exc
            time.sleep(2)
    else:
        raise RuntimeError("PostgreSQL did not become available") from last_error
    port = int(os.getenv("SERVICE_API_PORT", "8100"))
    print(f"NimbusDesk domain API listening on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
