import asyncio
import codecs
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable

from .sansio import (
    FastCGIConnection,
    RequestStarted,
    ParamsReceived,
    StdinReceived,
    EndOfStdin,
    AbortRequest,
    Event,
    GetValues,
    FCGI_RESPONDER,
    FCGI_REQUEST_COMPLETE,
    FCGI_OVERLOADED,
    FCGI_KEEP_CONN,
)


class DisconnectedError(OSError):
    """Exception raised when trying to send data over a closed connection."""

    pass


# Default grace for aborted requests before hard cancel. Module-level so
# tests can monkey-patch it (resolved at __init__ time, not def time).
DEFAULT_SHUTDOWN_TIMEOUT = 55.0


@dataclass
class ASGIRequest:
    id: int
    input_queue: asyncio.Queue
    task: asyncio.Task | None = None
    cancel_task: asyncio.Task | None = None
    scope: dict[str, Any] | None = None
    aborted: bool = False
    response_started: bool = False
    response_complete: bool = False


class ASGIAdapter:
    def __init__(
        self,
        app: Callable,
        send_func: Callable[[bytes], None],
        on_close: Callable[[], None],
        force_script_name: str | None = None,
        lifespan_state: dict[str, Any] | None = None,
        shutdown_timeout: float | None = None,
        server: Any | None = None,
        encoding: str = "latin-1",
    ):
        self.encoding = encoding
        self._is_default_encoding = codecs.lookup(encoding).name == "iso8859-1"
        self._crlf = "\r\n".encode(encoding)
        self.app = app
        self.send_func = send_func
        self.on_close = on_close
        self.fcgi = FastCGIConnection()
        self._requests: dict[int, ASGIRequest] = {}
        self._keep_conn = True
        self.server = server
        self.force_script_name = force_script_name
        self.lifespan_state = lifespan_state or {}
        # Resolve at runtime so patching DEFAULT_SHUTDOWN_TIMEOUT takes effect.
        self.shutdown_timeout = DEFAULT_SHUTDOWN_TIMEOUT if shutdown_timeout is None else shutdown_timeout
        self._cancel_tasks = set()

    def _is_startup_complete(self) -> bool:
        # The server owns the lifespan state, so read it live: a later
        # lifespan failure is immediately visible as OVERLOADED.
        # Without a server (standalone/test usage) there is no lifespan
        # to wait for, so treat startup as complete.
        if self.server is None:
            return True
        return self.server.startup_complete

    def handle_data(self, data: bytes):
        events = self.fcgi.feed_data(data)
        for event in events:
            self.handle_event(event)

    def handle_event(self, event: Event):
        if isinstance(event, RequestStarted):
            if event.role != FCGI_RESPONDER:
                self.send_func(self.fcgi.send_end_request(event.request_id, 0, 3))
                return

            if not self._is_startup_complete():
                self.send_func(self.fcgi.send_end_request(event.request_id, 0, FCGI_OVERLOADED))
                return

            keep_conn = bool(event.flags & FCGI_KEEP_CONN)
            if not keep_conn:
                self._keep_conn = False

            self._requests[event.request_id] = ASGIRequest(id=event.request_id, input_queue=asyncio.Queue())

        elif isinstance(event, ParamsReceived):
            req = self._requests.get(event.request_id)
            if req:
                req.scope = self._build_scope(event.request_id, event.params)
                req.task = asyncio.create_task(self._run_app(req))

        elif isinstance(event, StdinReceived):
            req = self._requests.get(event.request_id)
            if req:
                req.input_queue.put_nowait(
                    {
                        "type": "http.request",
                        "body": event.data,
                        "more_body": True,
                    }
                )

        elif isinstance(event, EndOfStdin):
            req = self._requests.get(event.request_id)
            if req:
                req.input_queue.put_nowait(
                    {
                        "type": "http.request",
                        "body": b"",
                        "more_body": False,
                    }
                )

        elif isinstance(event, AbortRequest):
            self._abort_request(event.request_id)

        elif isinstance(event, GetValues):
            from .sansio import FCGI_MAX_CONNS, FCGI_MAX_REQS, FCGI_MPXS_CONNS

            values = {
                FCGI_MAX_CONNS: b"100",
                FCGI_MAX_REQS: b"100",
                FCGI_MPXS_CONNS: b"1",
            }
            self.send_func(self.fcgi.send_get_values_result(values))

    def _abort_request(self, request_id: int):
        req = self._requests.get(request_id)
        if req and not req.aborted:
            req.aborted = True
            req.input_queue.put_nowait({"type": "http.disconnect"})
            if req.task and not req.task.done():
                cancel_task = asyncio.create_task(self._delayed_cancel(req.task))
                req.cancel_task = cancel_task
                self._cancel_tasks.add(cancel_task)
                cancel_task.add_done_callback(self._cancel_tasks.discard)

    async def _delayed_cancel(self, task: asyncio.Task):
        try:
            await asyncio.sleep(self.shutdown_timeout)
        finally:
            if not task.done():
                task.cancel()

    async def wait_all(self):
        """Wait for all active request tasks to complete."""
        tasks = []
        for req in list(self._requests.values()):
            if req.task and not req.task.done():
                tasks.append(req.task)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def cancel_all_tasks(self):
        """Force-cancel all request tasks and their delayed-cancel timers.

        Used on shutdown timeout to cancel everything including timers and
        proceed immediately to close transports. Shielded tasks are expected
        to be short-lived; if they persist it is an application bug.
        """
        for req in list(self._requests.values()):
            if req.task and not req.task.done():
                req.task.cancel()
            if req.cancel_task and not req.cancel_task.done():
                req.cancel_task.cancel()
        for t in list(self._cancel_tasks):
            if not t.done():
                t.cancel()

    def close_all(self):
        """Abort all active requests in this connection."""
        for request_id in list(self._requests.keys()):
            self._abort_request(request_id)

    def _to_asgi_bytes(self, raw: bytes) -> bytes:
        if self._is_default_encoding:
            return raw
        text = raw.decode(self.encoding, "surrogateescape")
        try:
            return text.encode("latin-1")
        except UnicodeEncodeError:
            return text.encode("utf-8", "surrogateescape")

    @staticmethod
    def _from_asgi_bytes(raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    def _build_scope(self, request_id: int, params: list[tuple[bytes, bytes]]) -> dict[str, Any]:
        # Decode parameter keys using the configured encoding, preserving first-wins
        # prioritization via reversed() for metadata keys.
        decoded_pairs = [(k.decode(self.encoding, "surrogateescape"), v) for k, v in params]
        p = dict(reversed(decoded_pairs))
        text_encoding = "utf-8" if self._is_default_encoding else self.encoding

        # According to CGI spec:
        # - SCRIPT_NAME and PATH_INFO are expected to be percent-decoded (usually UTF-8, or self.encoding).
        # - QUERY_STRING and REQUEST_URI are usually raw percent-encoded ASCII/latin-1 (or self.encoding).
        # ASGI expects 'path' to be a decoded string and 'raw_path'/'query_string'/'headers' to be ASCII/latin-1 bytes.
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": p["REQUEST_METHOD"].decode(self.encoding, "surrogateescape") if "REQUEST_METHOD" in p else "GET",
            "query_string": self._to_asgi_bytes(p["QUERY_STRING"]) if "QUERY_STRING" in p else b"",
            "scheme": (
                "https"
                if ("HTTPS" in p and p["HTTPS"].decode(self.encoding, "surrogateescape") in ("on", "1"))
                else "http"
            ),
            "state": self.lifespan_state.copy(),
            "extensions": {
                "fcgisgi": {"fcgi_params": list(params)},
            },
        }

        if self.force_script_name is not None:
            scope["root_path"] = self.force_script_name
        else:
            scope["root_path"] = (
                p["SCRIPT_NAME"].decode(text_encoding, "surrogateescape") if "SCRIPT_NAME" in p else ""
            )

        scope["path"] = scope["root_path"] + (
            p["PATH_INFO"].decode(text_encoding, "surrogateescape") if "PATH_INFO" in p else ""
        )

        if "REQUEST_URI" in p:
            scope["raw_path"] = self._to_asgi_bytes(p["REQUEST_URI"]).split(b"?", 1)[0]

        # Normalize HTTP version string to follow ASGI spec (e.g., "1.1", "2", "3")
        raw_protocol = (
            p["SERVER_PROTOCOL"].decode(self.encoding, "surrogateescape") if "SERVER_PROTOCOL" in p else "HTTP/1.1"
        )
        http_version = raw_protocol.split("/")[-1]
        if http_version in ("2.0", "3.0"):
            http_version = http_version[0]
        elif http_version not in ("1.0", "1.1", "2", "3"):
            http_version = "1.1"
        scope["http_version"] = http_version

        if "REMOTE_ADDR" in p:
            scope["client"] = (
                p["REMOTE_ADDR"].decode(text_encoding, "surrogateescape"),
                int(p["REMOTE_PORT"].decode(self.encoding)) if "REMOTE_PORT" in p else 0,
            )
        if "SERVER_ADDR" in p:
            scope["server"] = (
                p["SERVER_ADDR"].decode(text_encoding, "surrogateescape"),
                int(p["SERVER_PORT"].decode(self.encoding)) if "SERVER_PORT" in p else None,
            )

        # Process headers: Preserve all duplicate headers as per ASGI spec.
        # Headers are converted from HTTP_VAR_NAME to header-name format.
        headers = []
        for k_str, v in decoded_pairs:
            if k_str.startswith("HTTP_"):
                header_name = k_str[5:].replace("_", "-").lower().encode("latin-1", "surrogateescape")
                headers.append((header_name, self._to_asgi_bytes(v)))
            elif k_str in ("CONTENT_TYPE", "CONTENT_LENGTH"):
                header_name = k_str.replace("_", "-").lower().encode("latin-1", "surrogateescape")
                headers.append((header_name, self._to_asgi_bytes(v)))
        scope["headers"] = headers
        return scope

    async def _run_app(self, req: ASGIRequest):
        request_id = req.id

        async def receive():
            return await req.input_queue.get()

        async def send(message):
            if req.aborted or req.response_complete:
                raise DisconnectedError("Connection closed or response already completed")
            unsupported_type = None
            try:
                if message["type"] == "http.response.start":
                    req.response_started = True
                    status = message["status"]
                    headers = message.get("headers", [])
                    res = [f"Status: {status}\r\n".encode(self.encoding)]
                    if self._is_default_encoding:
                        for name, value in headers:
                            res.append(name + b": " + value + b"\r\n")
                        res.append(b"\r\n")
                    else:
                        for name, value in headers:
                            header_line = f"{self._from_asgi_bytes(name)}: {self._from_asgi_bytes(value)}\r\n"
                            res.append(header_line.encode(self.encoding))
                        res.append(self._crlf)
                    self.send_func(self.fcgi.send_stdout(request_id, b"".join(res)))
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        self.send_func(self.fcgi.send_stdout(request_id, body))
                    if not message.get("more_body", False):
                        req.response_complete = True
                        self.send_func(self.fcgi.send_stdout(request_id, b""))  # EOF
                        self.send_func(self.fcgi.send_end_request(request_id, 0, FCGI_REQUEST_COMPLETE))
                else:
                    unsupported_type = message["type"]
            except Exception:
                self._abort_request(request_id)
                raise DisconnectedError("Connection lost during send")

            if unsupported_type:
                raise ValueError(f"Unsupported ASGI message type: {unsupported_type}")

        try:
            await self.app(req.scope, receive, send)
        except asyncio.CancelledError:
            pass
        except Exception:
            if not req.response_started and not req.aborted:
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 500,
                            "headers": [(b"content-type", b"text/plain")],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"Internal Server Error",
                        }
                    )
                except Exception:
                    pass
        finally:
            if req.cancel_task and not req.cancel_task.done():
                req.cancel_task.cancel()
            self._requests.pop(request_id, None)
            if not self._keep_conn and not self._requests:
                self.on_close()
