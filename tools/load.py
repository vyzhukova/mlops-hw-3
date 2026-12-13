"""Repeatable local load run with warm-up and per-request measurements."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import platform
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = os.getenv("NIMBUS_APP_URL", "http://127.0.0.1:8000")
QUERY_MIX = [
    "Какой максимальный размер файла на Team?",
    "Сколько версий файла хранит Business?",
    "На какой срок удалённые файлы доступны в корзине?",
    "Что означает ответ 429 и Retry-After: 12 для Business?",
]


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    # Nearest-rank estimator, explicit because each load level has only 30 requests.
    return ordered[max(0, min(len(ordered) - 1, int(q * len(ordered) + 0.999999) - 1))]


def request_once(config: str, index: int, timeout: int) -> dict:
    body = {
        "message": QUERY_MIX[index % len(QUERY_MIX)],
        "conversation_id": str(uuid.uuid4()),
        "experiment_config": config,
    }
    req = urllib.request.Request(
        API + "/chat",
        json.dumps(body, ensure_ascii=False).encode("utf-8"),
        {"Authorization": "Bearer token-alice", "Content-Type": "application/json",
         "Accept": "text/event-stream"},
    )
    started = time.perf_counter()
    try:
        ttft = None
        payload = {}
        event = None
        terminal = None
        request_id = None
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            for raw in response:
                line = raw.decode("utf-8").strip()
                if line.startswith("event:"):
                    event = line.removeprefix("event:").strip()
                elif line.startswith("data:"):
                    data = json.loads(line.removeprefix("data:"))
                    if event == "meta":
                        request_id = data["request_id"]
                    if event == "delta" and ttft is None and data["text"].strip():
                        ttft = time.perf_counter() - started
                    if event in ("done", "error"):
                        terminal, payload = event, data
                        break
        return {
            "index": index, "query": body["message"], "http_status": status,
            "success": terminal == "done",
            "elapsed_seconds": time.perf_counter() - started,
            "request_id": request_id,
            "config": payload.get("config"),
            "versions": payload.get("versions"),
            "ttft_seconds": ttft,
            "metrics": payload.get("metrics"),
            "error": (payload.get("error") or "stream_without_done") if terminal != "done" else None,
        }
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        return {"index": index, "query": body["message"], "http_status": error.code,
                "success": False, "elapsed_seconds": time.perf_counter() - started,
                "error": detail}
    except Exception as error:
        return {"index": index, "query": body["message"], "http_status": None,
                "success": False, "elapsed_seconds": time.perf_counter() - started,
                "error": f"{type(error).__name__}: {error}"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", choices=("baseline", "candidate"), default="baseline")
    parser.add_argument("--concurrency", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()

    warmup = []
    for index in range(args.warmup):
        print(f"Warm-up {index + 1}/{args.warmup}", flush=True)
        warmup.append(request_once(args.config, index, args.timeout))
    warmup_failed = [item for item in warmup if not item["success"]]
    if warmup_failed:
        raise SystemExit(f"Warm-up failed; load not started: {warmup_failed}")

    started = time.perf_counter()
    print(f"Running {args.count} requests at concurrency {args.concurrency}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        pending = [executor.submit(request_once, args.config, index + args.warmup, args.timeout)
                   for index in range(args.count)]
        results = []
        for future in concurrent.futures.as_completed(pending):
            result = future.result()
            results.append(result)
            status = "ok" if result["success"] else "error"
            print(f"Completed {len(results)}/{args.count}: {status} ({result['elapsed_seconds']:.1f}s)", flush=True)
    results.sort(key=lambda item: item["index"])
    wall_seconds = time.perf_counter() - started
    durations = [item["elapsed_seconds"] for item in results]
    ttfts = [item["ttft_seconds"] for item in results if item.get("ttft_seconds") is not None]
    successes = sum(item["success"] for item in results)
    created = datetime.now(timezone.utc)
    output = {
        "run_id": created.strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8],
        "created_at_utc": created.isoformat(),
        "config": args.config,
        "hardware": {"os": platform.platform(), "processor": platform.processor(),
                     "logical_cpus": os.cpu_count()},
        "concurrency": args.concurrency,
        "request_count": args.count,
        "warmup_count": len(warmup),
        "warmup_results": warmup,
        "query_mix": QUERY_MIX,
        "wall_seconds": wall_seconds,
        "successes": successes,
        "errors": args.count - successes,
        "success_rate": successes / args.count if args.count else None,
        "request_duration_seconds": {
            "p50": percentile(durations, 0.50),
            "p95": percentile(durations, 0.95),
            "count": len(durations),
            "method": "nearest-rank; n=30 so p95 has high sampling uncertainty",
        },
        "throughput_rps": successes / wall_seconds if wall_seconds else None,
        "ttft_seconds": {"p50": percentile(ttfts, 0.50), "p95": percentile(ttfts, 0.95), "count": len(ttfts)},
        "retry_requests": sum(bool((item.get("metrics") or {}).get("retries")) for item in results),
        "errors_by_code": {code: sum(item.get("error") == code for item in results)
                           for code in sorted({item["error"] for item in results if item.get("error")})},
        "raw_requests": results,
    }
    output_dir = ROOT / "reports" / "results"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"load-{args.config}-{args.concurrency}-{output['run_id']}.json"
    output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"saved": str(output_path.relative_to(ROOT)),
                      "concurrency": args.concurrency, "successes": successes,
                      "errors": args.count - successes, "wall_seconds": wall_seconds,
                      "p50_seconds": output["request_duration_seconds"]["p50"],
                      "p95_seconds": output["request_duration_seconds"]["p95"],
                      "throughput_rps": output["throughput_rps"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
