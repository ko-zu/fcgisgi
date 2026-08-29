import unittest
import asyncio
import struct
import threading
from unittest.mock import MagicMock
from concurrent.futures import ThreadPoolExecutor
from fcgisgi.sansio import (
    FCGI_VERSION_1,
    FCGI_BEGIN_REQUEST,
    FCGI_PARAMS,
    FCGI_STDIN,
    FCGI_HEADER_FORMAT,
    FCGI_BEGIN_REQUEST_BODY_FORMAT,
    FastCGIConnection,
)
from fcgisgi.asyncio_server import FastCGIWSGIProtocol, Server


class TestWSGIStdinDeadlock(unittest.IsolatedAsyncioTestCase):
    async def test_stdin_delivery_with_saturated_pool(self):
        """
        Regression test for stdin deadlock.

        With a single-worker executor, an app that blocks reading the request
        body must still receive stdin data. Previously stdin chunks were
        delivered via run_in_executor on the same pool running the app, so a
        saturated pool could never deliver the body and the request deadlocked.
        Stdin is now put directly onto the thread-safe queue from the loop
        thread, so delivery no longer depends on a free worker.

        On the buggy code this test fails via the wait_for timeout instead of
        hanging forever: cleanup force-aborts the request so the worker thread
        is always released and interpreter shutdown does not block.
        """
        received = {}
        started = threading.Event()

        def app(environ, start_response):
            # Signal that the sole worker is now occupied by this request.
            started.set()
            # Block until the full body (EOF) arrives.
            body = environ["wsgi.input"].read()
            received["body"] = body
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"done"]

        # A single worker so the pool saturates as soon as the app starts.
        executor = ThreadPoolExecutor(max_workers=1)
        proto = None
        request_id = 1
        try:
            server = Server(app, is_asgi=False)
            server.loop = asyncio.get_running_loop()

            transport = MagicMock()
            output = bytearray()
            transport.write.side_effect = lambda d: output.extend(d)
            proto = FastCGIWSGIProtocol(app, executor, server)
            proto.connection_made(transport)

            # BEGIN_REQUEST
            content = struct.pack(FCGI_BEGIN_REQUEST_BODY_FORMAT, 1, 0)
            header = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_BEGIN_REQUEST, request_id, len(content), 0)
            proto.data_received(header + content)

            # PARAMS + EOF (this spawns the app on the only worker)
            fcgi = FastCGIConnection()
            params_data = fcgi.encode_pair(b"REQUEST_METHOD", b"POST")
            header_params = struct.pack(
                FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_PARAMS, request_id, len(params_data), 0
            )
            header_params_eof = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_PARAMS, request_id, 0, 0)
            proto.data_received(header_params + params_data + header_params_eof)

            # Wait until the app is actually running (worker saturated).
            # Bounded so a regression in the spawn path fails instead of
            # hanging the suite forever.
            async def wait_started():
                while not started.is_set():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_started(), timeout=3.0)

            # STDIN data, then EOF. Must be delivered without a free worker.
            body = b"payload-body"
            header_stdin = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_STDIN, request_id, len(body), 0)
            proto.data_received(header_stdin + body)

            header_stdin_eof = struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_STDIN, request_id, 0, 0)
            proto.data_received(header_stdin_eof)

            # Wait for completion. Before the fix this never completes, so the
            # timeout turns the deadlock into a clean, bounded test failure.
            async def wait_done():
                while b"done" not in output:
                    await asyncio.sleep(0.05)

            await asyncio.wait_for(wait_done(), timeout=3.0)

            self.assertEqual(received["body"], body)
            self.assertIn(b"Status: 200 OK", output)
        finally:
            # Always release the worker so shutdown/interpreter exit cannot hang.
            # Abort directly on the queue (bypassing delivery) in case the body
            # was never delivered and the app is still blocked in read().
            if proto is not None and proto.adapter is not None:
                req = proto.adapter._requests.get(request_id)
                if req is not None:
                    req.stdin.abort()
            executor.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
