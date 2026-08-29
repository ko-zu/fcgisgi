import unittest
import asyncio
import signal
import socket
from fcgisgi import Server


class TestBindFailureLeak(unittest.IsolatedAsyncioTestCase):
    async def test_wsgi_bind_failure_does_not_leak(self):
        """Bind failure must release the SIGTERM handler and not hang."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen(1)

        def app(environ, start_response):
            start_response("200 OK", [])
            return [b"hi"]

        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        server = Server(app, is_asgi=False, max_workers=2)
        try:
            with self.assertRaises(OSError):
                await asyncio.wait_for(server.run(("127.0.0.1", port)), timeout=2.0)
            # run() registers the handler before binding and must remove it
            # on bind failure, otherwise SIGTERM handling leaks into the caller.
            self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        finally:
            s.close()
            await asyncio.sleep(0.1)

    async def test_asgi_bind_failure_cancels_lifespan(self):
        """ASGI lifespan task must be cancelled on bind failure."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen(1)

        async def asgi_app(scope, receive, send):
            if scope["type"] == "lifespan":
                while True:
                    msg = await receive()
                    if msg["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif msg["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return

        server = Server(asgi_app, is_asgi=True, startup_timeout=1.0, shutdown_timeout=1.0)
        try:
            with self.assertRaises(OSError):
                await asyncio.wait_for(server.run(("127.0.0.1", port)), timeout=3.0)
            await asyncio.sleep(0.2)
            self.assertIsNotNone(server._lifespan_task)
            self.assertTrue(server._lifespan_task.done())
        finally:
            s.close()
            await asyncio.sleep(0.1)

    async def test_signal_notimplemented_does_not_crash(self):
        """Windows: add_signal_handler NotImplementedError must be handled."""
        from unittest.mock import patch

        def app(environ, start_response):
            start_response("200 OK", [])
            return [b"hi"]

        server = Server(app, is_asgi=False, max_workers=1)

        def raising_add(self, sig, cb, *args):
            raise NotImplementedError("not supported")

        with patch.object(asyncio.AbstractEventLoop, "add_signal_handler", raising_add):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()

            task = asyncio.create_task(server.run(("127.0.0.1", port)))
            await asyncio.sleep(0.3)
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)


if __name__ == "__main__":
    unittest.main()
