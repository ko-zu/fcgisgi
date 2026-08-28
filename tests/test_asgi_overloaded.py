import unittest
import asyncio
import socket
import struct
from fcgisgi import Server
from fcgisgi.sansio import (
    FCGI_VERSION_1,
    FCGI_BEGIN_REQUEST,
    FCGI_PARAMS,
    FCGI_HEADER_FORMAT,
    FCGI_BEGIN_REQUEST_BODY_FORMAT,
    FCGI_END_REQUEST_BODY_FORMAT,
)


class TestStartupFailedOverloaded(unittest.IsolatedAsyncioTestCase):
    async def test_overloaded_then_shutdown(self):
        """On lifespan startup failure, already-received requests get OVERLOADED
        and the server stops accepting new ones."""

        async def failing_app(scope, receive, send):
            if scope["type"] == "lifespan":
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.failed", "message": "init failed"})
                while True:
                    msg = await receive()
                    if msg["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return

        # Find free port
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        await asyncio.sleep(0.05)

        server = Server(failing_app, startup_timeout=1.0, shutdown_timeout=1.0)
        task = asyncio.create_task(server.run(("127.0.0.1", port)))
        # Wait for startup failure to be detected
        for _ in range(20):
            if server._startup_failed:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(server._startup_failed)
        self.assertFalse(server.startup_complete)

        # Send a request within the grace window; should get OVERLOADED (2)
        cli = socket.create_connection(("127.0.0.1", port))
        begin = struct.pack(FCGI_BEGIN_REQUEST_BODY_FORMAT, 1, 0)
        cli.sendall(struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_BEGIN_REQUEST, 1, len(begin), 0) + begin)
        cli.sendall(struct.pack(FCGI_HEADER_FORMAT, FCGI_VERSION_1, FCGI_PARAMS, 1, 0, 0))
        # Give loop a chance to process
        await asyncio.sleep(0.1)
        cli.settimeout(2)
        data = cli.recv(4096)
        cli.close()
        self.assertGreaterEqual(len(data), 16)
        ver, typ, rid, clen, plen = struct.unpack(FCGI_HEADER_FORMAT, data[:8])
        self.assertEqual(typ, 3)  # END_REQUEST
        content = data[8 : 8 + 8]
        _, proto_status = struct.unpack(FCGI_END_REQUEST_BODY_FORMAT, content)
        self.assertEqual(proto_status, 2)  # OVERLOADED

        # Server should auto-shutdown shortly after (call_later 0.5)
        await asyncio.wait_for(task, timeout=2.0)
        # New connections should be refused
        with self.assertRaises((ConnectionRefusedError, OSError)):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()


if __name__ == "__main__":
    unittest.main()
