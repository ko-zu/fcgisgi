import asyncio
import struct
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

from fcgisgi.asgi_adapter import ASGIAdapter
from fcgisgi.asyncio_server import FastCGIASGIProtocol, FastCGIWSGIProtocol, Server
from fcgisgi.sansio import (
    FCGI_BEGIN_REQUEST,
    FCGI_BEGIN_REQUEST_BODY_FORMAT,
    FCGI_GET_VALUES,
    FCGI_GET_VALUES_RESULT,
    FCGI_HEADER_FORMAT,
    FCGI_HEADER_LEN,
    FCGI_KEEP_CONN,
    FCGI_MAX_CONNS,
    FCGI_MAX_REQS,
    FCGI_MPXS_CONNS,
    FCGI_PARAMS,
    FCGI_RESPONDER,
    FCGI_STDIN,
    FCGI_STDOUT,
    FCGI_VERSION_1,
    FastCGIConnection,
)
from fcgisgi.wsgi_adapter import WSGIAdapter


def make_begin_request(request_id: int) -> bytes:
    body = struct.pack(FCGI_BEGIN_REQUEST_BODY_FORMAT, FCGI_RESPONDER, FCGI_KEEP_CONN)
    return struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_BEGIN_REQUEST, request_id, len(body), 0) + body


def make_params_records(request_id: int, pairs: list[tuple[bytes, bytes]]) -> bytes:
    fcgi = FastCGIConnection()
    content = b"".join(fcgi.encode_pair(k, v) for k, v in pairs)
    res = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_PARAMS, request_id, len(content), 0) + content
    res += struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_PARAMS, request_id, 0, 0)
    return res


def extract_records(data: bytes, record_type: int) -> list[bytes]:
    pos = 0
    chunks = []
    while pos + FCGI_HEADER_LEN <= len(data):
        _, type_, _, content_len, padding_len = struct.unpack(FCGI_HEADER_FORMAT, data[pos : pos + FCGI_HEADER_LEN])
        pos += FCGI_HEADER_LEN
        content = data[pos : pos + content_len]
        pos += content_len + padding_len
        if type_ == record_type:
            chunks.append(content)
    return chunks


class TestEncodingValidation(unittest.TestCase):
    def test_invalid_encoding_raises_lookup_error(self):
        with self.assertRaises(LookupError):
            ASGIAdapter(
                lambda s, r, send: None,
                lambda d: None,
                on_close=lambda: None,
                encoding="invalid-encoding-xyz",
            )

        with self.assertRaises(LookupError):
            WSGIAdapter(
                lambda e, s: [],
                lambda d: None,
                spawn_func=lambda f, a: None,
                call_soon_func=lambda f, *a: None,
                on_close=lambda: None,
                encoding="invalid-encoding-xyz",
            )

        with self.assertRaises(LookupError):
            Server(lambda s, r, send: None, encoding="invalid-encoding-xyz")

    def test_default_encoding_is_latin1(self):
        asgi = ASGIAdapter(lambda s, r, send: None, lambda d: None, on_close=lambda: None)
        wsgi = WSGIAdapter(
            lambda e, s: [],
            lambda d: None,
            spawn_func=lambda f, a: None,
            call_soon_func=lambda f, *a: None,
            on_close=lambda: None,
        )
        server = Server(lambda s, r, send: None)
        self.assertEqual(asgi.encoding, "latin-1")
        self.assertEqual(wsgi.encoding, "latin-1")
        self.assertEqual(server.encoding, "latin-1")

    def test_latin1_alias_preserves_default_utf8_path_decoding(self):
        adapter = ASGIAdapter(lambda s, r, send: None, lambda d: None, on_close=lambda: None, encoding="latin1")
        scope = adapter._build_scope(
            1,
            [
                (b"REQUEST_METHOD", b"GET"),
                (b"PATH_INFO", "/hello 世界!".encode()),
                (b"REQUEST_URI", b"/hello%20%e4%b8%96%e7%95%8c%21"),
            ],
        )
        self.assertEqual(scope["path"], "/hello 世界!")
        self.assertEqual(scope["raw_path"], b"/hello%20%e4%b8%96%e7%95%8c%21")


class TestASGIEncoding(unittest.IsolatedAsyncioTestCase):
    async def test_asgi_cp037_full_scope_and_response_headers(self):
        recorded_scope = None
        output = bytearray()

        async def app(scope, receive, send):
            nonlocal recorded_scope
            if scope["type"] == "http":
                recorded_scope = scope
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/plain"), (b"x-custom", b"abc")],
                    }
                )
                await send({"type": "http.response.body", "body": b"Hello ASGI Body"})

        adapter = ASGIAdapter(app, output.extend, on_close=lambda: None, encoding="cp037")

        raw_pairs = [
            ("REQUEST_METHOD".encode("cp037"), "POST".encode("cp037")),
            ("HTTPS".encode("cp037"), "on".encode("cp037")),
            ("SCRIPT_NAME".encode("cp037"), "/cgi".encode("cp037")),
            ("PATH_INFO".encode("cp037"), "/test".encode("cp037")),
            ("QUERY_STRING".encode("cp037"), "a=1&b=2".encode("cp037")),
            ("REQUEST_URI".encode("cp037"), "/cgi/test?a=1&b=2".encode("cp037")),
            ("SERVER_PROTOCOL".encode("cp037"), "HTTP/1.0".encode("cp037")),
            ("REMOTE_ADDR".encode("cp037"), "127.0.0.1".encode("cp037")),
            ("REMOTE_PORT".encode("cp037"), "12345".encode("cp037")),
            ("SERVER_ADDR".encode("cp037"), "192.168.1.1".encode("cp037")),
            ("SERVER_PORT".encode("cp037"), "443".encode("cp037")),
            ("CONTENT_TYPE".encode("cp037"), "application/json".encode("cp037")),
            ("CONTENT_LENGTH".encode("cp037"), "2".encode("cp037")),
            ("HTTP_COOKIE".encode("cp037"), "a=1".encode("cp037")),
            ("HTTP_COOKIE".encode("cp037"), "b=2".encode("cp037")),
            ("HTTP_X_CUSTOM".encode("cp037"), "v1".encode("cp037")),
        ]

        adapter.handle_data(make_begin_request(1))
        adapter.handle_data(make_params_records(1, raw_pairs))
        adapter.handle_data(struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_STDIN, 1, 0, 0))

        await asyncio.sleep(0.1)

        self.assertIsNotNone(recorded_scope)
        self.assertEqual(recorded_scope["method"], "POST")
        self.assertEqual(recorded_scope["scheme"], "https")
        self.assertEqual(recorded_scope["root_path"], "/cgi")
        self.assertEqual(recorded_scope["path"], "/cgi/test")
        self.assertEqual(recorded_scope["query_string"], b"a=1&b=2")
        self.assertEqual(recorded_scope["raw_path"], b"/cgi/test")
        self.assertEqual(recorded_scope["http_version"], "1.0")
        self.assertEqual(recorded_scope["client"], ("127.0.0.1", 12345))
        self.assertEqual(recorded_scope["server"], ("192.168.1.1", 443))
        self.assertEqual(
            recorded_scope["headers"],
            [
                (b"content-type", b"application/json"),
                (b"content-length", b"2"),
                (b"cookie", b"a=1"),
                (b"cookie", b"b=2"),
                (b"x-custom", b"v1"),
            ],
        )
        self.assertEqual(recorded_scope["extensions"]["fcgisgi"]["fcgi_params"], raw_pairs)

        stdout_payload = b"".join(extract_records(bytes(output), FCGI_STDOUT))
        expected = (
            "Status: 200\r\ncontent-type: text/plain\r\nx-custom: abc\r\n\r\n".encode("cp037") + b"Hello ASGI Body"
        )
        self.assertEqual(stdout_payload, expected)

    async def test_asgi_cp037_500_error_headers_encoded(self):
        output = bytearray()

        async def failing_app(scope, receive, send):
            if scope["type"] == "http":
                raise RuntimeError("boom")

        adapter = ASGIAdapter(failing_app, output.extend, on_close=lambda: None, encoding="cp037")
        adapter.handle_data(make_begin_request(1))
        adapter.handle_data(make_params_records(1, [("REQUEST_METHOD".encode("cp037"), "GET".encode("cp037"))]))
        await asyncio.sleep(0.1)

        stdout_payload = b"".join(extract_records(bytes(output), FCGI_STDOUT))
        expected = "Status: 500\r\ncontent-type: text/plain\r\n\r\n".encode("cp037") + b"Internal Server Error"
        self.assertEqual(stdout_payload, expected)

    async def test_asgi_utf8_headers_roundtrip(self):
        recorded_scope = None
        output = bytearray()

        async def app(scope, receive, send):
            nonlocal recorded_scope
            if scope["type"] == "http":
                recorded_scope = scope
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"x-price", "10€".encode())],
                    }
                )
                await send({"type": "http.response.body", "body": "Hola €".encode()})

        adapter = ASGIAdapter(app, output.extend, on_close=lambda: None, encoding="utf-8")
        adapter.handle_data(make_begin_request(1))
        adapter.handle_data(
            make_params_records(
                1,
                [
                    (b"REQUEST_METHOD", b"GET"),
                    (b"PATH_INFO", "/café".encode()),
                    (b"HTTP_X_PRICE", "10€".encode()),
                ],
            )
        )
        await asyncio.sleep(0.1)

        self.assertEqual(recorded_scope["path"], "/café")
        self.assertIn((b"x-price", "10€".encode()), recorded_scope["headers"])
        stdout_payload = b"".join(extract_records(bytes(output), FCGI_STDOUT))
        expected = "Status: 200\r\ncontent-type: text/plain; charset=utf-8\r\nx-price: 10€\r\n\r\nHola €".encode()
        self.assertEqual(stdout_payload, expected)

    def test_asgi_get_values_not_reencoded(self):
        output = bytearray()
        adapter = ASGIAdapter(lambda s, r, send: None, output.extend, on_close=lambda: None, encoding="cp037")

        fcgi = FastCGIConnection()
        content = fcgi.encode_pair(FCGI_MAX_CONNS, b"")
        header = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_GET_VALUES, 0, len(content), 0)
        adapter.handle_data(header + content)

        records = extract_records(bytes(output), FCGI_GET_VALUES_RESULT)
        self.assertEqual(len(records), 1)
        pairs = dict(fcgi._decode_pairs(records[0]))
        self.assertEqual(pairs[FCGI_MAX_CONNS], b"100")
        self.assertEqual(pairs[FCGI_MAX_REQS], b"100")
        self.assertEqual(pairs[FCGI_MPXS_CONNS], b"1")


class TestWSGIEncoding(unittest.TestCase):
    def test_wsgi_cp037_params_and_headers(self):
        recorded_environ = None
        output = bytearray()

        def app(environ, start_response):
            nonlocal recorded_environ
            recorded_environ = environ
            start_response("200 OK", [("Content-Type", "text/plain"), ("X-Custom", "abc")])
            return [b"Hello WSGI Body"]

        adapter = WSGIAdapter(
            app,
            output.extend,
            spawn_func=lambda f, args: threading.Thread(target=f, args=args).start(),
            call_soon_func=lambda f, *args: f(*args),
            on_close=lambda: None,
            encoding="cp037",
        )

        raw_pairs = [
            ("REQUEST_METHOD".encode("cp037"), "GET".encode("cp037")),
            ("SCRIPT_NAME".encode("cp037"), "/cgi".encode("cp037")),
            ("PATH_INFO".encode("cp037"), "/test".encode("cp037")),
            ("HTTP_COOKIE".encode("cp037"), "a=1".encode("cp037")),
            ("HTTP_COOKIE".encode("cp037"), "b=2".encode("cp037")),
            ("HTTP_X_CUSTOM".encode("cp037"), "v1".encode("cp037")),
        ]

        adapter.handle_data(make_begin_request(1))
        adapter.handle_data(make_params_records(1, raw_pairs))

        deadline = time.time() + 1.0
        while time.time() < deadline:
            if b"".join(extract_records(bytes(output), FCGI_STDOUT)).endswith(b"Hello WSGI Body"):
                break
            time.sleep(0.01)

        self.assertIsNotNone(recorded_environ)
        self.assertEqual(recorded_environ["REQUEST_METHOD"], "GET")
        self.assertEqual(recorded_environ["SCRIPT_NAME"], "/cgi")
        self.assertEqual(recorded_environ["PATH_INFO"], "/test")
        self.assertEqual(recorded_environ["HTTP_COOKIE"], "a=1; b=2")
        self.assertEqual(recorded_environ["HTTP_X_CUSTOM"], "v1")
        self.assertEqual(recorded_environ["fcgisgi.fcgi_params"], raw_pairs)

        stdout_payload = b"".join(extract_records(bytes(output), FCGI_STDOUT))
        expected_headers = "Status: 200 OK\r\nContent-Type: text/plain\r\nX-Custom: abc\r\n\r\n".encode("cp037")
        self.assertEqual(stdout_payload, expected_headers + b"Hello WSGI Body")

    def test_wsgi_utf8_str_body_and_headers(self):
        output = bytearray()

        def app(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8"), ("X-Price", "10€")])
            return ["Hola €"]

        adapter = WSGIAdapter(
            app,
            output.extend,
            spawn_func=lambda f, args: threading.Thread(target=f, args=args).start(),
            call_soon_func=lambda f, *args: f(*args),
            on_close=lambda: None,
            encoding="utf-8",
        )

        adapter.handle_data(make_begin_request(1))
        adapter.handle_data(make_params_records(1, [(b"REQUEST_METHOD", b"GET")]))

        deadline = time.time() + 1.0
        expected_body = "Hola €".encode()
        while time.time() < deadline:
            if expected_body in b"".join(extract_records(bytes(output), FCGI_STDOUT)):
                break
            time.sleep(0.01)

        stdout_payload = b"".join(extract_records(bytes(output), FCGI_STDOUT))
        expected = ("Status: 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nX-Price: 10€\r\n\r\nHola €").encode()
        self.assertEqual(stdout_payload, expected)

    def test_wsgi_get_values_not_reencoded(self):
        gv_output = bytearray()
        gv_adapter = WSGIAdapter(
            lambda e, s: [],
            gv_output.extend,
            spawn_func=lambda f, a: None,
            call_soon_func=lambda f, *a: None,
            on_close=lambda: None,
            encoding="cp037",
        )
        fcgi = FastCGIConnection()
        content = fcgi.encode_pair(FCGI_MAX_CONNS, b"")
        header = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_GET_VALUES, 0, len(content), 0)
        gv_adapter.handle_data(header + content)
        records = extract_records(bytes(gv_output), FCGI_GET_VALUES_RESULT)
        pairs = dict(fcgi._decode_pairs(records[0]))
        self.assertEqual(pairs[FCGI_MAX_CONNS], b"100")
        self.assertEqual(pairs[FCGI_MAX_REQS], b"100")
        self.assertEqual(pairs[FCGI_MPXS_CONNS], b"1")


class TestServerEncodingWiring(unittest.IsolatedAsyncioTestCase):
    async def test_server_passes_encoding_to_asgi_and_wsgi_protocols(self):
        async def asgi_app(scope, receive, send):
            if scope["type"] == "http":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"x-mode", b"asgi"), (b"x-method", scope["method"].encode("ascii"))],
                    }
                )
                await send({"type": "http.response.body", "body": b"ok"})

        asgi_server = Server(asgi_app, is_asgi=True, encoding="cp037")
        asgi_server.startup_complete = True
        asgi_transport = MagicMock()
        asgi_output = bytearray()
        asgi_transport.write.side_effect = asgi_output.extend
        asgi_proto = FastCGIASGIProtocol(asgi_app, asgi_server)
        asgi_proto.connection_made(asgi_transport)

        asgi_proto.data_received(make_begin_request(1))
        asgi_proto.data_received(make_params_records(1, [("REQUEST_METHOD".encode("cp037"), "GET".encode("cp037"))]))
        await asyncio.sleep(0.1)

        asgi_stdout = b"".join(extract_records(bytes(asgi_output), FCGI_STDOUT))
        self.assertEqual(
            asgi_stdout,
            "Status: 200\r\nx-mode: asgi\r\nx-method: GET\r\n\r\n".encode("cp037") + b"ok",
        )

        def wsgi_app(environ, start_response):
            start_response("200 OK", [("X-Mode", environ.get("REQUEST_METHOD", ""))])
            return [b"ok"]

        wsgi_server = Server(wsgi_app, is_asgi=False, encoding="cp037")
        wsgi_server.loop = asyncio.get_running_loop()
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            wsgi_transport = MagicMock()
            wsgi_output = bytearray()
            wsgi_transport.write.side_effect = wsgi_output.extend
            wsgi_proto = FastCGIWSGIProtocol(wsgi_app, executor, wsgi_server)
            wsgi_proto.connection_made(wsgi_transport)

            wsgi_proto.data_received(make_begin_request(1))
            params_payload = make_params_records(1, [("REQUEST_METHOD".encode("cp037"), "GET".encode("cp037"))])
            wsgi_proto.data_received(params_payload)
            await asyncio.sleep(0.1)

            wsgi_stdout = b"".join(extract_records(bytes(wsgi_output), FCGI_STDOUT))
            self.assertEqual(wsgi_stdout, "Status: 200 OK\r\nX-Mode: GET\r\n\r\n".encode("cp037") + b"ok")
        finally:
            executor.shutdown()


if __name__ == "__main__":
    unittest.main()
