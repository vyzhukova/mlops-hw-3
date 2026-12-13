"""One-way, repeatable migration of the former SQLite state into PostgreSQL."""
import json
import os
import sqlite3
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app

LEGACY_DB = Path(os.getenv("NIMBUS_LEGACY_SQLITE_PATH", ROOT / "data" / "nimbus.sqlite3"))
LEGACY_SERVICE_STATE = Path(os.getenv("NIMBUS_LEGACY_SERVICE_STATE", ROOT / "data" / "runtime" / "service_state.json"))
SQLITE_MIGRATION = "sqlite_to_postgres_v1"
RUNTIME_MIGRATION = "runtime_service_state_to_postgres_v1"
APP_RUNNING_EXIT_CODE = 10


class AppRunningError(RuntimeError):
    pass


def needs_migration(pg, source, key):
    return source.exists() and pg.execute(
        "SELECT 1 FROM migration_log WHERE migration_key=%s", (key,)
    ).fetchone() is None


def has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def rows(conn, table):
    return conn.execute(f'SELECT * FROM "{table}"').fetchall()


def migrate_app_data(pg):
    counts = {}
    done = pg.execute("SELECT 1 FROM migration_log WHERE migration_key=%s", (SQLITE_MIGRATION,)).fetchone()
    if done:
        return {"already_migrated": True}
    if not LEGACY_DB.exists():
        return {"source_absent": True}
    old = sqlite3.connect(f"file:{LEGACY_DB.resolve().as_posix()}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    try:
        if has_table(old, "docs"):
            for row in rows(old, "docs"):
                pg.execute("""INSERT INTO docs(id,version,tenant,scope,status,text)
                    VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(id,version) DO UPDATE SET
                    tenant=EXCLUDED.tenant,scope=EXCLUDED.scope,status=EXCLUDED.status,text=EXCLUDED.text""",
                    (row["id"], row["version"], row["tenant"], row["scope"], row["status"], row["text"]))
            counts["docs"] = len(rows(old, "docs"))

        if has_table(old, "conversations"):
            for row in rows(old, "conversations"):
                pg.execute('''INSERT INTO conversations(id,"user",tenant,role) VALUES(%s,%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET "user"=EXCLUDED."user",tenant=EXCLUDED.tenant,role=EXCLUDED.role''',
                    (row["id"], row["user"], row["tenant"], row["role"]))
            counts["conversations"] = len(rows(old, "conversations"))

        if has_table(old, "messages"):
            for row in rows(old, "messages"):
                pg.execute("""INSERT INTO messages(id,conversation,role,text,created) VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET conversation=EXCLUDED.conversation,role=EXCLUDED.role,
                    text=EXCLUDED.text,created=EXCLUDED.created""",
                    (row["id"], row["conversation"], row["role"], row["text"], row["created"]))
            counts["messages"] = len(rows(old, "messages"))
            pg.execute("""SELECT setval(pg_get_serial_sequence('nimbus_app.messages','id'),
                COALESCE(MAX(id),1), MAX(id) IS NOT NULL) FROM messages""")

        if has_table(old, "memories"):
            for row in rows(old, "memories"):
                pg.execute('''INSERT INTO memories(id,"user",version,text,deleted) VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET "user"=EXCLUDED."user",version=EXCLUDED.version,
                    text=EXCLUDED.text,deleted=EXCLUDED.deleted''',
                    (row["id"], row["user"], row["version"], row["text"], bool(row["deleted"])))
            counts["memories"] = len(rows(old, "memories"))

        if has_table(old, "proposals"):
            for row in rows(old, "proposals"):
                pg.execute('''INSERT INTO proposals(id,"user",tenant,text,confirmed) VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET "user"=EXCLUDED."user",tenant=EXCLUDED.tenant,
                    text=EXCLUDED.text,confirmed=EXCLUDED.confirmed''',
                    (row["id"], row["user"], row["tenant"], row["text"], bool(row["confirmed"])))
            counts["proposals"] = len(rows(old, "proposals"))

        if has_table(old, "trace"):
            for row in rows(old, "trace"):
                try:
                    payload = json.loads(row["payload"])
                except (TypeError, json.JSONDecodeError):
                    payload = {"legacy_payload": row["payload"]}
                pg.execute("""INSERT INTO trace(id,payload,created) VALUES(%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET payload=EXCLUDED.payload,created=EXCLUDED.created""",
                    (row["id"], Jsonb(payload), row["created"]))
            counts["trace"] = len(rows(old, "trace"))

        if has_table(old, "idempotency"):
            for row in rows(old, "idempotency"):
                try:
                    result = json.loads(row["result"])
                except (TypeError, json.JSONDecodeError):
                    continue
                ticket = result.get("ticket") if isinstance(result, dict) else None
                if ticket and ticket.get("ticket_id"):
                    pg.execute("""INSERT INTO nimbus_domain.tickets
                        (ticket_id,tenant_id,user_id,description,status,payload)
                        VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(ticket_id) DO NOTHING""",
                        (ticket["ticket_id"],ticket["tenant_id"],ticket["user_id"],ticket["description"],
                         ticket.get("status","open"),Jsonb(ticket)))
                    pg.execute("""INSERT INTO nimbus_domain.ticket_idempotency
                        (idempotency_key,user_id,body_hash,result) VALUES(%s,%s,%s,%s)
                        ON CONFLICT(idempotency_key) DO NOTHING""",
                        (row["key"],row["user"],row["body_hash"],Jsonb(result)))
            counts["idempotency"] = len(rows(old, "idempotency"))
    finally:
        old.close()
    pg.execute("INSERT INTO migration_log(migration_key) VALUES(%s) ON CONFLICT DO NOTHING", (SQLITE_MIGRATION,))
    return counts


def migrate_runtime_service_state(pg):
    done = pg.execute("SELECT 1 FROM migration_log WHERE migration_key=%s", (RUNTIME_MIGRATION,)).fetchone()
    if done:
        return "already_migrated"
    if not LEGACY_SERVICE_STATE.exists():
        return 0
    state = json.loads(LEGACY_SERVICE_STATE.read_text(encoding="utf-8"))
    for account in state.get("accounts", []):
        pg.execute("""INSERT INTO nimbus_domain.accounts(tenant_id,payload) VALUES(%s,%s)
            ON CONFLICT(tenant_id) DO UPDATE SET payload=EXCLUDED.payload""",
            (account["tenant_id"], Jsonb(account)))
    for identity in state.get("identities", []):
        pg.execute("""INSERT INTO nimbus_domain.identities(user_id,tenant_id,role) VALUES(%s,%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id,role=EXCLUDED.role""",
            (identity["user_id"], identity["tenant_id"], identity["role"]))
    for status in state.get("service_statuses", []):
        pg.execute("""INSERT INTO nimbus_domain.service_statuses(service_id,region,payload) VALUES(%s,%s,%s)
            ON CONFLICT(service_id,region) DO UPDATE SET payload=EXCLUDED.payload""",
            (status["service_id"], status["region"], Jsonb(status)))
    tickets = state.get("tickets", [])
    for ticket in tickets:
        pg.execute("""INSERT INTO nimbus_domain.tickets
            (ticket_id,tenant_id,user_id,description,status,payload)
            VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(ticket_id) DO NOTHING""",
            (ticket["ticket_id"],ticket["tenant_id"],ticket["user_id"],ticket["description"],
             ticket.get("status","open"),Jsonb(ticket)))
    pg.execute("INSERT INTO migration_log(migration_key) VALUES(%s) ON CONFLICT DO NOTHING", (RUNTIME_MIGRATION,))
    return len(tickets)


def require_stopped_app():
    try:
        with urlopen("http://127.0.0.1:8000/health", timeout=1):
            raise AppRunningError("Stop the app before migrating its SQLite state.")
    except HTTPError as exc:
        raise AppRunningError("Stop the app before migrating its SQLite state.") from exc
    except URLError:
        pass


def main():
    pg = app.connect()
    try:
        if needs_migration(pg, LEGACY_DB, SQLITE_MIGRATION) or needs_migration(pg, LEGACY_SERVICE_STATE, RUNTIME_MIGRATION):
            require_stopped_app()
        counts = migrate_app_data(pg)
        ticket_count = migrate_runtime_service_state(pg)
        pg.commit()
        print(json.dumps({"migrated_app_rows": counts, "runtime_tickets": ticket_count,
                          "legacy_sqlite_retained": LEGACY_DB.exists()}, ensure_ascii=False))
    except Exception:
        pg.rollback()
        raise
    finally:
        pg.close()


if __name__ == "__main__":
    try:
        main()
    except AppRunningError as error:
        print(error, file=sys.stderr)
        sys.exit(APP_RUNNING_EXIT_CODE)
