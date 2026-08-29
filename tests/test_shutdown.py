import unittest
import asyncio
import socket
import struct
import threading
from fcgisgi import Server
from fcgisgi.sansio import (
    FCGI_VERSION_1,
    FCGI_BEGIN_REQUEST,
    FCGI_PARAMS,
    FCGI_STDIN,
    FCGI_HEADER_FORMAT,
    FCGI_BEGIN_REQUEST_BODY_FORMAT,
    FCGI_KEEP_CONN,
    FastCGIConnection,
)

HOST = "127.0.0.1"


def _record(rtype, rid, content=b"", flags=None):
    pad = -len(content) & 7
    return struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, rtype, rid, len(content), pad) + content + b"\x00" * pad


def _begin(rid, keep_conn=False):
    flags = FCGI_KEEP_CONN if keep_conn else 0
    return _record(FCGI_BEGIN_REQUEST, rid, struct.pack(FCGI_BEGIN_REQUEST_BODY_FORMAT, 1, flags))


def _params(rid):
    fc = FastCGIConnection()
    data = fc.encode_pair(b"REQUEST_METHOD", b"POST")
    return _record(FCGI_PARAMS, rid, data) + _record(FCGI_PARAMS, rid, b"")


def _stdin(rid, body=b""):
    return _record(FCGI_STDIN, rid, body) + _record(FCGI_STDIN, rid, b"")


class TestGracefulShutdown(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_with_stalled_and_keepalive_connections(self):
        """
        Regression test: the server must shut down cleanly even when a client
        holds connections open.

        Two blocking scenarios are exercised:
          * a request whose app is blocked reading a body that never arrives
            (stalled client), and
          * an idle keep-alive connection whose transport is not closed by the
            normal request-completion path.

        Since Python 3.12, Server.wait_closed() waits for all active
        connections to end, so the shutdown sequence must abort in-flight
        requests and close remaining transports before calling wait_closed(),
        otherwise it deadlocks.
        """
        started = threading.Event()

        def app(environ, start_response):
            started.set()
            # Blocks until EOF (complete request) or abort (stalled request).
            body = environ["wsgi.input"].read()
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"got:" + body]

        # Ephemeral port to avoid collisions with other tests/runners.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
        probe.close()
        server = Server(app, is_asgi=False, max_workers=4, shutdown_timeout=10.0)
        run_task = asyncio.create_task(server.run((HOST, port)))
        await asyncio.sleep(0.3)

        try:
            # Connection A: complete keep-alive request; connection stays open.
            ka = socket.create_connection((HOST, port))
            ka.sendall(_begin(1, keep_conn=True) + _params(1) + _stdin(1, b"hello"))
            await asyncio.sleep(0.3)  # let it be processed and go idle

            # Connection B: request that stalls (no body), blocking a worker.
            stalled = socket.create_connection((HOST, port))
            stalled.sendall(_begin(2, keep_conn=False) + _params(2))
            # Wait until a worker is actually blocked reading the body.
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)

            # Shutdown must complete without hanging.
            server.stop()
            await asyncio.wait_for(run_task, timeout=12.0)

            ka.close()
            stalled.close()
        finally:
            if not run_task.done():
                run_task.cancel()


if __name__ == "__main__":
    unittest.main()
