import asyncio
import codecs
import signal
import socket
import os
import logging
from typing import Any
from collections.abc import Callable

from .sansio import FCGI_LISTENSOCK_FILENO
from .asgi_adapter import ASGIAdapter
from .wsgi_adapter import WSGIAdapter

logger = logging.getLogger(__name__)

# Module-level constants so tests (and embedders) can monkey-patch timeouts.
# Grace window to flush OVERLOADED responses after a lifespan startup failure.
STARTUP_FAILED_GRACE = 0.5
# Bound for awaiting cancellation of the lifespan task itself.
LIFESPAN_CANCEL_TIMEOUT = 2.0
# Bound for server.wait_closed() after transports have been force-closed.
WAIT_CLOSED_TIMEOUT = 2.0
DEFAULT_STARTUP_TIMEOUT = 55.0
DEFAULT_SHUTDOWN_TIMEOUT = 55.0


class FastCGIASGIProtocol(asyncio.Protocol):
    """ASGI specific protocol implementation."""

    def __init__(self, app: Callable, server: "Server"):
        self.app = app
        self.server = server
        self.adapter = None
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        self.server.protocols.add(self)
        self.adapter = ASGIAdapter(
            self.app,
            self.transport.write,
            on_close=self.transport.close,
            force_script_name=self.server.force_script_name,
            lifespan_state=self.server.lifespan_state,
            shutdown_timeout=self.server.kwargs.get("shutdown_timeout", DEFAULT_SHUTDOWN_TIMEOUT),
            server=self.server,
            encoding=self.server.encoding,
        )

    def data_received(self, data):
        if self.adapter:
            self.adapter.handle_data(data)

    def eof_received(self):
        if self.adapter:
            self.adapter.close_all()
            self.adapter = None
        return False

    def connection_lost(self, exc):
        self.server.protocols.discard(self)
        if self.adapter:
            self.adapter.close_all()
            self.adapter = None


class FastCGIWSGIProtocol(asyncio.Protocol):
    """WSGI specific protocol implementation."""

    def __init__(self, app: Callable, executor: Any, server: "Server"):
        self.app = app
        self.executor = executor
        self.server = server
        self.adapter = None
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        self.server.protocols.add(self)
        loop = asyncio.get_running_loop()

        # Connection-specific thread-safe send function
        def thread_safe_send(d):
            loop.call_soon_threadsafe(self.transport.write, d)

        # Create a new adapter instance per connection
        self.adapter = WSGIAdapter(
            self.app,
            thread_safe_send,
            lambda target, args: loop.run_in_executor(self.executor, target, *args),
            loop.call_soon_threadsafe,
            on_close=self.transport.close,
            force_script_name=self.server.force_script_name,
            encoding=self.server.encoding,
        )

    def data_received(self, data):
        if self.adapter:
            self.adapter.handle_data(data)

    def eof_received(self):
        if self.adapter:
            self.adapter.close_all()
            self.adapter = None
        return False

    def connection_lost(self, exc):
        self.server.protocols.discard(self)
        if self.adapter:
            self.adapter.close_all()
            self.adapter = None


class Server:
    """
    Asynchronous FastCGI server for ASGI and WSGI applications.

    Args:
        app: The ASGI or WSGI application callable.
        is_asgi: Boolean indicating if the app is an ASGI application. Default is True.
        **kwargs: Additional configuration options:
            force_script_name (str): Override the SCRIPT_NAME (WSGI) or root_path (ASGI).
            startup_timeout (float): ASGI lifespan startup timeout in seconds (default: 55.0).
            shutdown_timeout (float): Graceful shutdown timeout in seconds (default: 55.0).
            max_workers (int): Maximum threads for WSGI execution (default: None).
            encoding (str): Character encoding for FastCGI protocol parameters and headers (default: "latin-1").
    """

    def __init__(self, app: Callable, is_asgi: bool = True, **kwargs):
        self.app = app
        self.is_asgi = is_asgi
        self.force_script_name = kwargs.get("force_script_name")
        self.encoding = kwargs.get("encoding", "latin-1")
        codecs.lookup(self.encoding)
        self.kwargs = kwargs
        self.startup_complete = not is_asgi
        self._startup_failed = False
        self._stop_event = None
        self._lifespan_task = None
        self._lifespan_queue = None
        self._startup_event = asyncio.Event()
        self._shutdown_event = asyncio.Event()
        self.protocols = set()
        self.lifespan_state = {}

    async def run(self, bind_address: str | tuple[str, int] | None = None):
        """
        Start the FastCGI server and wait for the stop event.

        Args:
            bind_address:
                - None: Use the socket inherited from file descriptor 0 (FastCGI default).
                - str: Bind to a UNIX domain socket path.
                - tuple (host, port): Bind to a TCP socket.
        """
        self.loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()

        executor = None
        server = None
        sock = None
        handler_registered = False
        try:
            # 1. Start Lifespan for ASGI
            if self.is_asgi:
                self._lifespan_queue = asyncio.Queue()
                self._lifespan_task = asyncio.create_task(self._run_lifespan())
                await self._lifespan_queue.put({"type": "lifespan.startup"})
                try:
                    timeout = self.kwargs.get("startup_timeout", DEFAULT_STARTUP_TIMEOUT)
                    await asyncio.wait_for(self._startup_event.wait(), timeout=timeout)
                except TimeoutError:
                    logger.error("ASGI Lifespan startup timed out")
                    self._startup_failed = True
                if self._startup_failed:
                    logger.error("ASGI lifespan startup failed; will respond with OVERLOADED and shutdown")
                else:
                    self.startup_complete = True

            # 2. Setup Signals
            # SIGINT (Ctrl+C) is handled by asyncio itself (raising CancelledError),
            # so we only explicitly handle SIGTERM for graceful shutdown.
            try:
                self.loop.add_signal_handler(signal.SIGTERM, self.stop)
                handler_registered = True
            except NotImplementedError:
                logger.warning("SIGTERM handler not supported on this platform")
            except (ValueError, RuntimeError) as e:
                logger.warning(f"Failed to register SIGTERM handler: {e}")

            # 3. Setup Socket and Server
            if not self.is_asgi:
                from concurrent.futures import ThreadPoolExecutor

                executor = ThreadPoolExecutor(
                    max_workers=self.kwargs.get("max_workers"),
                    thread_name_prefix="wsgi-worker",
                )

            def protocol_factory():
                if self.is_asgi:
                    return FastCGIASGIProtocol(self.app, self)
                else:
                    return FastCGIWSGIProtocol(self.app, executor, self)

            if bind_address is None:
                # Use socket.fromfd to probe the family without closing the original fd=0.
                try:
                    probe_sock = socket.fromfd(FCGI_LISTENSOCK_FILENO, socket.AF_INET, socket.SOCK_STREAM)
                    try:
                        # 39 is SO_DOMAIN on Linux.
                        family = probe_sock.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_DOMAIN", 39))
                    except (AttributeError, OSError):
                        family = socket.AF_INET
                    probe_sock.close()
                except Exception:
                    family = socket.AF_INET

                if family == socket.AF_UNIX:
                    sock = socket.fromfd(FCGI_LISTENSOCK_FILENO, socket.AF_UNIX, socket.SOCK_STREAM)
                    import sys

                    try:
                        if sys.version_info >= (3, 13):
                            server = await self.loop.create_unix_server(
                                protocol_factory, sock=sock, cleanup_socket=False
                            )
                        else:
                            server = await self.loop.create_unix_server(protocol_factory, sock=sock)
                        sock = None
                    except BaseException:
                        if sock is not None:
                            try:
                                sock.close()
                            except Exception:
                                pass
                            sock = None
                        raise
                else:
                    sock = socket.fromfd(FCGI_LISTENSOCK_FILENO, family, socket.SOCK_STREAM)
                    try:
                        server = await self.loop.create_server(protocol_factory, sock=sock)
                        sock = None
                    except BaseException:
                        if sock is not None:
                            try:
                                sock.close()
                            except Exception:
                                pass
                            sock = None
                        raise
            elif isinstance(bind_address, str):
                if os.path.exists(bind_address):
                    import stat

                    try:
                        st = os.stat(bind_address)
                        if stat.S_ISSOCK(st.st_mode):
                            os.unlink(bind_address)
                    except OSError:
                        pass
                server = await self.loop.create_unix_server(protocol_factory, path=bind_address)
            else:
                server = await self.loop.create_server(protocol_factory, host=bind_address[0], port=bind_address[1])

            if self.is_asgi and self._startup_failed:
                # Already-received requests will have been answered with
                # OVERLOADED (via dynamic startup_complete check); give a
                # brief window for that to flush, then stop accepting.
                # 0.5s is chosen over 0.2s because a 0.2s window proved too
                # tight in practice (e.g., a connection at 0.15s leaves only
                # ~0.05s before shutdown, which races with loop scheduling
                # and can drop the OVERLOADED response). 0.5s is still
                # negligible vs. the default 55s startup timeout and keeps
                # shutdown prompt while making the grace window robust.
                self.loop.call_later(STARTUP_FAILED_GRACE, self.stop)
            await self._stop_event.wait()
        finally:
            # Close dup fd if still owned (bind failure before transfer).
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

            # 4. Graceful Shutdown (only if server was successfully created)
            if server is not None:
                # Stop accepting new connections.
                server.close()

                # Signal all active protocols to abort their in-flight requests,
                # releasing any workers/tasks blocked on request input.
                for proto in list(self.protocols):
                    if proto.adapter:
                        proto.adapter.close_all()

                shutdown_timeout = self.kwargs.get("shutdown_timeout", DEFAULT_SHUTDOWN_TIMEOUT)
                if self.is_asgi:
                    try:
                        await self._lifespan_queue.put({"type": "lifespan.shutdown"})
                    except Exception:
                        pass

                    # Fire lifespan.shutdown and request disconnects concurrently
                    # and wait up to shutdown_timeout for both. Use asyncio.wait
                    # to distinguish which part timed out for proper logging.
                    try:
                        lifespan_wait_task = asyncio.create_task(self._shutdown_event.wait())
                        request_wait_tasks: list[asyncio.Task] = []
                        for proto in list(self.protocols):
                            if proto.adapter and hasattr(proto.adapter, "wait_all"):
                                request_wait_tasks.append(asyncio.create_task(proto.adapter.wait_all()))

                        all_wait_tasks: list[asyncio.Task] = [lifespan_wait_task] + request_wait_tasks
                        if all_wait_tasks:
                            done, pending = await asyncio.wait(all_wait_tasks, timeout=shutdown_timeout)

                            if lifespan_wait_task in pending:
                                logger.error("ASGI Lifespan shutdown timed out")
                                lifespan_wait_task.cancel()
                                try:
                                    await lifespan_wait_task
                                except (asyncio.CancelledError, Exception):
                                    pass
                            # Propagate cancellation to pending request waits
                            # without awaiting shielded tasks propagation.
                            pending_requests = [t for t in request_wait_tasks if t in pending]
                            if pending_requests:
                                logger.error("ASGI tasks cleanup timed out")
                                # Force-cancel remaining tasks and their timers and
                                # proceed immediately to close transports. Do not
                                # wait for cancellation to propagate, as shielded
                                # tasks are expected to be short-lived; persisting
                                # beyond this point is an application bug.
                                for proto in list(self.protocols):
                                    if proto.adapter and hasattr(proto.adapter, "cancel_all_tasks"):
                                        try:
                                            proto.adapter.cancel_all_tasks()
                                        except Exception:
                                            pass
                                for t in pending_requests:
                                    t.cancel()
                                # Consume cancellation without propagating shielded-task hang
                                await asyncio.gather(*pending_requests, return_exceptions=True)
                    except asyncio.CancelledError:
                        pass

                    if self._lifespan_task:
                        self._lifespan_task.cancel()
                        try:
                            await asyncio.wait_for(self._lifespan_task, timeout=LIFESPAN_CANCEL_TIMEOUT)
                        except TimeoutError:
                            logger.error("ASGI lifespan cancel timed out")
                        except asyncio.CancelledError:
                            pass
                        except Exception:
                            pass
                elif executor:
                    try:
                        await asyncio.wait_for(asyncio.to_thread(executor.shutdown), timeout=shutdown_timeout)
                    except TimeoutError:
                        logger.error("WSGI thread pool shutdown timed out")
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception("Error during WSGI executor shutdown")

                # Close any remaining transports so that wait_closed() cannot block
                # on a client that keeps its socket open. Since Python 3.12,
                # Server.wait_closed() waits for all active connections to end.
                for proto in list(self.protocols):
                    if proto.transport is not None and not proto.transport.is_closing():
                        try:
                            proto.transport.close()
                        except Exception:
                            pass

                try:
                    await asyncio.wait_for(server.wait_closed(), timeout=WAIT_CLOSED_TIMEOUT)
                except TimeoutError:
                    logger.error("Server wait_closed timed out")
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            else:
                # Server was never created (bind failure): still clean up
                # lifespan and executor so they don't leak.
                if self.is_asgi and self._lifespan_task:
                    self._lifespan_task.cancel()
                    try:
                        await asyncio.wait_for(self._lifespan_task, timeout=LIFESPAN_CANCEL_TIMEOUT)
                    except TimeoutError:
                        logger.error("ASGI lifespan cancel timed out")
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass
                elif executor:
                    try:
                        executor.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass

            # Remove signal handler if registered.
            if handler_registered:
                try:
                    self.loop.remove_signal_handler(signal.SIGTERM)
                except Exception:
                    pass

    async def _run_lifespan(self):
        scope = {
            "type": "lifespan",
            "asgi": {"version": "3.0", "spec_version": "2.0"},
            "state": self.lifespan_state,
        }

        async def receive():
            try:
                return await self._lifespan_queue.get()
            except asyncio.CancelledError:
                return {"type": "lifespan.shutdown"}

        async def send(message):
            if message["type"] == "lifespan.startup.complete":
                self._startup_event.set()
            elif message["type"] == "lifespan.shutdown.complete":
                self._shutdown_event.set()
            elif message["type"] == "lifespan.startup.failed":
                self._startup_failed = True
                logger.error(f"ASGI lifespan startup failed: {message.get('message', '')}")
                self._startup_event.set()
                self._shutdown_event.set()
            elif message["type"] == "lifespan.shutdown.failed":
                self._startup_event.set()
                self._shutdown_event.set()

        try:
            await self.app(scope, receive, send)
        except Exception:
            logger.exception("ASGI lifespan failed")
            self._startup_failed = True
        finally:
            self._startup_event.set()
            self._shutdown_event.set()

    def stop(self):
        if self._stop_event:
            self._stop_event.set()


async def run_asgi_server(app: Callable, bind_address=None, **kwargs):
    """
    Run an ASGI application as a FastCGI server.

    Args:
        app: The ASGI application callable.
        bind_address: Address to bind the server to (TCP tuple, UNIX path, or None for fd=0).
        **kwargs: Additional configuration (startup_timeout, shutdown_timeout, force_script_name, encoding).
    """
    server = Server(app, is_asgi=True, **kwargs)
    await server.run(bind_address)


async def run_wsgi_server(app: Callable, bind_address=None, **kwargs):
    """
    Run a WSGI application as a FastCGI server.

    Args:
        app: The WSGI application callable.
        bind_address: Address to bind the server to (TCP tuple, UNIX path, or None for fd=0).
        **kwargs: Additional configuration (max_workers, shutdown_timeout, force_script_name, encoding).
    """
    server = Server(app, is_asgi=False, **kwargs)
    await server.run(bind_address)
