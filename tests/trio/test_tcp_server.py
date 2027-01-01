from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
from hypercorn.typing import ASGIReceiveEvent, ASGISendEvent, Scope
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
async def test_early_response_while_app_runs(nursery: trio._core._run.Nursery) -> None:
    app_can_finish = trio.Event()

    async def app(
        scope: Scope,
        receive: Callable[[], Awaitable[ASGIReceiveEvent]],
        send: Callable[[ASGISendEvent], Awaitable[None]],
    ) -> None:
        if scope["type"] != "http":
            return
        await receive()
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]}
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        if scope["path"] == "/busy":
            await app_can_finish.wait()

    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    server = TCPServer(ASGIWrapper(app), Config(), WorkerContext(None), {}, server_stream)
    nursery.start_soon(server.run)

    async def _read_response() -> bytes:
        data = b""
        while not data.endswith(b"ok"):
            chunk = await client_stream.receive_some(1024)
            if chunk == b"":
                break
            data += chunk
        return data

    await client_stream.send_all(
        b"POST /busy HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 2\r\n\r\na"
    )
    first = await _read_response()
    assert first.startswith(b"HTTP/1.1 200 ")
    assert first.endswith(b"ok")

    await client_stream.send_all(b"bGET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await trio.sleep(0.01)
    app_can_finish.set()

    second = await _read_response()
    assert second.startswith(b"HTTP/1.1 200 ")
    assert second.endswith(b"ok")

    await client_stream.aclose()
