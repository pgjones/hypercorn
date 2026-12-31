from __future__ import annotations

from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.events import Updated
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope
from ..helpers import echo_framework, MockSocket


@pytest.mark.trio
async def test_completes_on_half_close(
    autojump_clock: trio.testing.MockClock, nursery: trio.Nursery
) -> None:
    """After a peer half-close, send the response and EOF without waiting for idle expiry."""
    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    server = TCPServer(
        ASGIWrapper(echo_framework), Config(), WorkerContext(None), {}, server_stream
    )
    nursery.start_soon(server.run)
    await client_stream.send_all(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await client_stream.send_eof()
    with trio.fail_after(1):
        response = b"".join([chunk async for chunk in client_stream])
    headers, _, body = response.partition(b"\r\n\r\n")
    assert headers == (
        b"HTTP/1.1 200 \r\ncontent-length: 348\r\n"
        b"date: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11"
    )
    assert len(body) == 348


@pytest.mark.trio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_keep_alive_during_request(
    shutdown: bool, autojump_clock: trio.testing.MockClock, nursery: trio.Nursery
) -> None:
    """Idle expiry and graceful shutdown let an active application finish."""
    release = trio.Event()

    async def respond(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        """Hold the response past the original idle deadline."""
        await receive()
        await release.wait()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    client, stream = trio.testing.memory_stream_pair()
    stream = cast("trio.SSLStream[trio.SocketStream]", stream)
    stream.socket = MockSocket()
    context = WorkerContext(None)
    config = Config()
    server = TCPServer(ASGIWrapper(respond), config, context, {}, stream)
    nursery.start_soon(server.run)
    request = b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n"
    await client.send_all(request)
    await trio.testing.wait_all_tasks_blocked()
    if shutdown:
        await context.terminated.set()
    autojump_clock.jump(config.keep_alive_timeout + 1)
    await trio.testing.wait_all_tasks_blocked()
    release.set()
    await trio.testing.wait_all_tasks_blocked()
    if not shutdown:
        autojump_clock.jump(config.keep_alive_timeout)
    with trio.fail_after(1):
        response = b"".join([chunk async for chunk in client])
    assert response.startswith(b"HTTP/1.1 204 ")


@pytest.mark.trio
async def test_keep_alive_expiry_race(
    autojump_clock: trio.testing.MockClock, nursery: trio.Nursery
) -> None:
    """An expired timer cannot close a newly active connection before its next deadline."""
    client, stream = trio.testing.memory_stream_pair()
    stream = cast("trio.SSLStream[trio.SocketStream]", stream)
    stream.socket = MockSocket()
    config = Config()
    server = TCPServer(ASGIWrapper(echo_framework), config, WorkerContext(None), {}, stream)
    nursery.start_soon(server.run)
    await trio.testing.wait_all_tasks_blocked()

    # The protocol observes traffic at expiry before the timer gets its next turn.
    autojump_clock.jump(config.keep_alive_timeout)
    await server.protocol_send(Updated(idle=False))
    await server.protocol_send(Updated(idle=True))
    await trio.testing.wait_all_tasks_blocked()
    await client.send_all(b"HEAD / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    assert (await client.receive_some(1024)).startswith(b"HTTP/1.1 200 ")
    await trio.testing.wait_all_tasks_blocked()
    autojump_clock.jump(config.keep_alive_timeout)
    await trio.testing.wait_all_tasks_blocked()
    with trio.fail_after(1):
        assert await client.receive_some(1024) == b""
