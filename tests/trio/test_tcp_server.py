from __future__ import annotations

from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope
from ..helpers import echo_framework, MockSocket


@pytest.mark.trio
async def test_complets_on_half_close(nursery: trio._core._run.Nursery) -> None:
    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    server = TCPServer(
        ASGIWrapper(echo_framework), Config(), WorkerContext(None), {}, server_stream
    )
    nursery.start_soon(server.run)
    await client_stream.send_all(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await client_stream.send_eof()
    data = await client_stream.receive_some(1024)
    assert (
        data
        == b"HTTP/1.1 200 \r\ncontent-length: 348\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n"  # noqa: E501
    )


@pytest.mark.trio
@pytest.mark.parametrize("timeout, complete", [(None, False), (10, False), (10, True)])
async def test_response_deadline_after_eof(
    nursery: trio.Nursery,
    autojump_clock: trio.testing.MockClock,
    timeout: float | None,
    complete: bool,
) -> None:
    """Progress renews the timeout, and only an unfinished response can expire."""
    finished = False

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        nonlocal finished
        await trio.sleep(20)  # Waiting for headers does not count towards response inactivity.
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await trio.sleep(6)
        await send({"type": "http.response.body", "body": b"next", "more_body": True})
        await trio.sleep(6)
        await send({"type": "http.response.body", "body": b"last", "more_body": not complete})
        await trio.sleep(20)
        finished = True

    config = Config()
    config.h11_half_close_timeout = timeout
    client, stream = trio.testing.memory_stream_pair()
    stream = cast("trio.SSLStream[trio.SocketStream]", stream)
    stream.socket = MockSocket()
    server = TCPServer(ASGIWrapper(app), config, WorkerContext(None), {}, stream)
    nursery.start_soon(server.run)
    await client.send_all(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await client.send_eof()
    with trio.fail_after(60):
        response = b"".join([data async for data in client])
    expected = b"5\r\nfirst\r\n4\r\nnext\r\n4\r\nlast\r\n" + (b"0\r\n\r\n" if complete else b"")
    assert response.endswith(expected)
    assert finished == (timeout is None or complete)


@pytest.mark.trio
async def test_read_error_with_full_queue(
    nursery: trio.Nursery, autojump_clock: trio.testing.MockClock
) -> None:
    """A timeout while delivering http.disconnect must stay within the connection."""
    config = Config()
    config.h11_half_close_timeout = 10
    config.max_app_queue_size = 1
    client, stream = trio.testing.memory_stream_pair()

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await trio.sleep_forever()

    async def disconnect() -> None:
        await client.send_all(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
        assert await client.receive_some(1024)
        await stream.receive_stream.aclose()

    server_stream = cast("trio.SSLStream[trio.SocketStream]", stream)
    server_stream.socket = MockSocket()
    server = TCPServer(ASGIWrapper(app), config, WorkerContext(None), {}, server_stream)
    nursery.start_soon(disconnect)
    try:
        with trio.fail_after(20):
            await server.run()
    except trio.Cancelled:
        pytest.fail("The response timeout cancelled the caller")
