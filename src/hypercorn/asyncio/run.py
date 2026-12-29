from __future__ import annotations

import asyncio
import platform
import signal
import ssl
from collections.abc import Awaitable, Callable
from functools import partial
from multiprocessing.synchronize import Event as EventType
from os import getpid
from random import randint
from socket import socket
from sys import version_info
from typing import Any

from .lifespan import Lifespan
from .statsd import StatsdLogger
from .tcp_server import TCPServer
from .udp_server import UDPServer
from .worker_context import WorkerContext
from ..config import Config, Sockets
from ..typing import AppWrapper, LifespanState
from ..utils import (
    binds_for_sockets,
    check_multiprocess_shutdown_event,
    load_application,
    raise_shutdown,
    repr_socket_addr,
    ShutdownError,
)


def _share_socket(sock: socket) -> socket:
    # Windows requires the socket be explicitly shared across
    # multiple workers (processes).
    from socket import fromshare  # type: ignore

    sock_data = sock.share(getpid())  # type: ignore
    return fromshare(sock_data)


async def worker_serve(
    app: AppWrapper,
    config: Config,
    *,
    sockets: Sockets | None = None,
    shutdown_trigger: Callable[..., Awaitable] | None = None,
) -> None:
    config.set_statsd_logger_class(StatsdLogger)

    loop = asyncio.get_event_loop()

    if shutdown_trigger is None:
        signal_event = asyncio.Event()

        def _signal_handler(*_: Any) -> None:  # noqa: N803
            signal_event.set()

        for signal_name in {"SIGINT", "SIGTERM", "SIGBREAK"}:
            if hasattr(signal, signal_name):
                try:
                    loop.add_signal_handler(getattr(signal, signal_name), _signal_handler)
                except NotImplementedError:
                    # Add signal handler may not be implemented on Windows
                    signal.signal(getattr(signal, signal_name), _signal_handler)

        shutdown_trigger = signal_event.wait

    lifespan_state: LifespanState = {}
    lifespan = Lifespan(app, config, loop, lifespan_state)
    max_requests = None
    if config.max_requests is not None:
        max_requests = config.max_requests + randint(0, config.max_requests_jitter)
    context = WorkerContext(max_requests)

    async with asyncio.TaskGroup() as lifespan_task_group:
        lifespan_task = lifespan_task_group.create_task(lifespan.handle_lifespan())
        await lifespan.wait_for_startup()

        try:
            async with asyncio.timeout(None) as server_timeout:
                async with asyncio.TaskGroup() as server_task_group:
                    servers, transports = await _create_servers(
                        app=app,
                        config=config,
                        context=context,
                        lifespan_state=lifespan_state,
                        loop=loop,
                        sockets=sockets,
                        task_group=server_task_group,
                    )

                    try:
                        async with asyncio.TaskGroup() as task_group:
                            task_group.create_task(raise_shutdown(shutdown_trigger))
                            task_group.create_task(raise_shutdown(context.terminate.wait))
                    except BaseExceptionGroup as error:
                        _, other_errors = error.split((ShutdownError, KeyboardInterrupt))
                        if other_errors is not None:
                            raise other_errors
                    except (ShutdownError, KeyboardInterrupt):
                        pass
                    finally:
                        await context.terminated.set()

                        for server in servers:
                            server.close()
                            try:
                                server.close_clients()
                            except AttributeError:
                                pass  # uvloop doesn't support close_clients yet

                        for transport in transports:
                            transport.close()

                        server_timeout.reschedule(loop.time() + config.graceful_timeout)

        except TimeoutError:
            pass
        finally:
            await lifespan.wait_for_shutdown()
            lifespan_task.cancel()
            await lifespan_task


async def _create_servers(
    *,
    app: AppWrapper,
    config: Config,
    context: WorkerContext,
    lifespan_state: LifespanState,
    loop: asyncio.AbstractEventLoop,
    sockets: Sockets | None,
    task_group: asyncio.TaskGroup,
) -> tuple[list[asyncio.Server], list[asyncio.DatagramTransport]]:
    if sockets is None:
        sockets = config.create_sockets()

    ssl_handshake_timeout = None
    if config.ssl_enabled:
        ssl_context = config.create_ssl_context()
        ssl_handshake_timeout = config.ssl_handshake_timeout

    def _server_callback(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task_group.create_task(
            TCPServer(app, loop, config, context, lifespan_state, reader, writer).run()
        )

    servers = []
    for sock, bind in zip(
        sockets.secure_sockets,
        binds_for_sockets(config.bind, sockets.secure_sockets),
        strict=True,
    ):
        if config.workers > 1 and platform.system() == "Windows":
            sock = _share_socket(sock)

        servers.append(
            await asyncio.start_server(
                _server_callback,
                backlog=config.backlog,
                ssl=ssl_context,
                sock=sock,
                ssl_handshake_timeout=ssl_handshake_timeout,
            )
        )
        addr = repr_socket_addr(sock.family, sock.getsockname(), bind)
        await config.log.info(f"Running on https://{addr} (CTRL + C to quit)")

    insecure_binds = config.insecure_bind if config.ssl_enabled else config.bind
    for sock, bind in zip(
        sockets.insecure_sockets,
        binds_for_sockets(insecure_binds, sockets.insecure_sockets),
        strict=True,
    ):
        if config.workers > 1 and platform.system() == "Windows":
            sock = _share_socket(sock)

        servers.append(
            await asyncio.start_server(_server_callback, backlog=config.backlog, sock=sock)
        )
        addr = repr_socket_addr(sock.family, sock.getsockname(), bind)
        await config.log.info(f"Running on http://{addr} (CTRL + C to quit)")

    transports: list[asyncio.DatagramTransport] = []
    for sock, bind in zip(
        sockets.quic_sockets,
        binds_for_sockets(config.quic_bind, sockets.quic_sockets),
        strict=True,
    ):
        if config.workers > 1 and platform.system() == "Windows":
            sock = _share_socket(sock)

        transport, protocol = await loop.create_datagram_endpoint(
            lambda: UDPServer(app, loop, config, context, lifespan_state), sock=sock
        )
        transports.append(transport)
        task_group.create_task(protocol.run())
        addr = repr_socket_addr(sock.family, sock.getsockname(), bind)
        await config.log.info(f"Running on https://{addr}  (QUIC) (CTRL + C to quit)")

    return servers, transports


def asyncio_worker(
    config: Config, sockets: Sockets | None = None, shutdown_event: EventType | None = None
) -> None:
    app = load_application(
        config.application_path, config.wsgi_drop_underscore_headers, config.wsgi_max_body_size
    )

    shutdown_trigger = None
    if shutdown_event is not None:
        shutdown_trigger = partial(check_multiprocess_shutdown_event, shutdown_event, asyncio.sleep)

    if config.workers > 1 and platform.system() == "Windows":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore

    _run(
        partial(worker_serve, app, config, sockets=sockets),
        debug=config.debug,
        shutdown_trigger=shutdown_trigger,
    )


def uvloop_worker(
    config: Config, sockets: Sockets | None = None, shutdown_event: EventType | None = None
) -> None:
    try:
        import uvloop
    except ImportError as error:
        raise Exception("uvloop is not installed") from error

    app = load_application(
        config.application_path, config.wsgi_drop_underscore_headers, config.wsgi_max_body_size
    )

    shutdown_trigger = None
    if shutdown_event is not None:
        shutdown_trigger = partial(check_multiprocess_shutdown_event, shutdown_event, asyncio.sleep)

    eager_tasks = True
    if version_info < (3, 14):
        eager_tasks = False

    _run(
        partial(worker_serve, app, config, sockets=sockets),
        debug=config.debug,
        eager_tasks=eager_tasks,
        shutdown_trigger=shutdown_trigger,
        loop_factory=uvloop.new_event_loop,
    )


def _run(
    main: Callable,
    *,
    debug: bool = False,
    eager_tasks: bool = True,
    shutdown_trigger: Callable[..., Awaitable[None]] | None = None,
    loop_factory: Callable[[], asyncio.AbstractEventLoop] | None = None,
) -> None:
    with asyncio.Runner(debug=debug, loop_factory=loop_factory) as runner:
        runner.get_loop().set_exception_handler(_exception_handler)
        if eager_tasks:
            # With Python 3.16 use eager_tasks argument to Runner
            runner.get_loop().set_task_factory(asyncio.eager_task_factory)
        runner.run(main(shutdown_trigger=shutdown_trigger))


def _exception_handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    exception = context.get("exception")
    if isinstance(exception, ssl.SSLError):
        pass  # Handshake failure
    else:
        loop.default_exception_handler(context)
