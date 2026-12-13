"""Verify baseline → candidate → baseline against the same persisted conversation."""
import json
import os
import subprocess
from datetime import datetime, timezone
from uuid import uuid4

from evaluate import ROOT, app, cleanup_eval_state, request_json


def activate(config):
    subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", "-p", "mlops-hw-3",
         "up", "-d", "--no-deps", "--wait", "--wait-timeout", "360", "app"],
        cwd=ROOT, env={**os.environ, "AGENT_CONFIG": config}, check=True,
    )
    health = request_json("GET", "/health", timeout=10)
    active = health.get("body", {}).get("agent_config", {}).get("name")
    if health["status"] != 200 or active != config:
        raise RuntimeError(f"Expected default {config}, health returned {health}")


def main():
    run = "release_" + uuid4().hex
    conversation = uuid4().hex
    steps = []
    active = None
    try:
        for config in ("baseline", "candidate", "baseline"):
            active = None
            activate(config)
            active = config
            reply = request_json("POST", "/chat", user="alice", evaluation_run=run, timeout=30,
                                 body={"conversation_id": conversation, "message": "Проверь статус T100."})
            if reply["status"] != 200 or reply["body"]["config"]["name"] != config:
                raise RuntimeError(f"Chat selected the wrong configuration: {reply}")
            result = reply["body"]
            if steps:
                previous = request_json("GET", f"/chat/{steps[0]['request_id']}", user="alice")
                if previous["status"] != 200 or previous["body"]["status"] != "completed":
                    raise RuntimeError("Original request was lost after changing configuration")
            with app.connect() as c:
                count = c.execute("SELECT count(*) AS n FROM messages WHERE conversation=%s", (conversation,)).fetchone()["n"]
            if count != 2 * (len(steps) + 1):
                raise RuntimeError(f"Expected message history to survive restart, found {count} messages")
            steps.append({"config": result["config"], "request_id": result["request_id"],
                          "versions": result["trace"]["versions"], "history_message_count": count})
    finally:
        try:
            if active != "baseline":
                activate("baseline")
        finally:
            cleanup_eval_state(run, [])
    output = ROOT / "reports/results" / f"rollback-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{run[-8:]}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"conversation_id": conversation, "steps": steps}, indent=2), encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
