"""Request budgets, interruptible upstream HTTP and trace timings."""
from contextlib import contextmanager
from contextvars import ContextVar
import http.client
import json
import select
import socket
from threading import Event, Thread
import time
from urllib.parse import urlsplit


current_chat = ContextVar("current_chat", default=None)


class ChatError(Exception):
    def __init__(self, code, http_status=503):
        super().__init__(code)
        self.code = code
        self.http_status = http_status


class UpstreamError(Exception):
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"http_{status}")


class ChatRuntime:
    def __init__(self, limits, started=None, client=None):
        self.limits = limits
        self.started = started if started is not None else time.monotonic()
        self.deadline = self.started + limits["timeout_seconds"]
        self.client = client
        self.spans = []
        self.model_calls = []
        self.tools = []
        self.tool_keys = set()
        self.first_fragment_ms = None

    def elapsed(self):
        return round((time.monotonic() - self.started) * 1000, 2)

    def disconnected(self):
        if self.client is None:
            return False
        try:
            readable, _, _ = select.select([self.client], [], [], 0)
            return bool(readable) and not self.client.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def remaining(self):
        if self.disconnected():
            raise ChatError("client_disconnected", 499)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ChatError("request_deadline", 504)
        return remaining

    @contextmanager
    def span(self, name, **fields):
        self.remaining()
        started = self.elapsed()
        span = {"name": name, "start_ms": started, **fields}
        self.spans.append(span)
        try:
            yield span
        except Exception as error:
            span.update(status="failed", error=safe_error(error))
            raise
        else:
            span["status"] = "completed"
        finally:
            span["duration_ms"] = round(self.elapsed() - started, 2)

    def wait(self, delay):
        if delay >= self.remaining():
            raise ChatError("request_deadline", 504)
        end = time.monotonic() + delay
        while time.monotonic() < end:
            self.remaining()
            time.sleep(max(0, min(0.05, end - time.monotonic())))


def safe_error(error):
    if isinstance(error, ChatError):
        return error.code
    if isinstance(error, UpstreamError):
        return str(error)
    if isinstance(error, TimeoutError):
        return "upstream_timeout"
    return type(error).__name__


@contextmanager
def upstream(method, url, data, headers, timeout):
    """Interrupt a blocked read on disconnect or deadline, then close the transport."""
    runtime = current_chat.get()
    address = urlsplit(url)
    transport = http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection
    limit = min(timeout, runtime.remaining()) if runtime else timeout
    connection = transport(address.hostname, address.port, timeout=limit)
    stop = Event()
    watcher = None
    response = None
    deadline = time.monotonic() + limit
    try:
        connection.connect()
        sock = connection.sock

        def interrupt():
            while not stop.wait(0.05):
                if time.monotonic() >= deadline or (runtime and runtime.disconnected()):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return

        watcher = Thread(target=interrupt, daemon=True)
        watcher.start()
        target = address.path or "/"
        if address.query:
            target += "?" + address.query
        connection.request(method, target, body=data, headers=headers)
        response = connection.getresponse()
        yield response
        if runtime:
            runtime.remaining()
        if time.monotonic() >= deadline:
            raise TimeoutError()
    except (OSError, http.client.HTTPException) as error:
        if runtime:
            runtime.remaining()
        if isinstance(error, TimeoutError) or time.monotonic() >= deadline:
            raise TimeoutError() from error
        raise
    finally:
        stop.set()
        if response is not None:
            response.close()
        connection.close()
        if watcher is not None:
            watcher.join()
