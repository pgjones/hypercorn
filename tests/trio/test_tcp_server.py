from __future__ import annotations

from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
from ..helpers import echo_framework, MockSocket


@pytest.mark.parametrize("timeout", [None, 0, 1])
@pytest.mark.trio
async def test_read_timeout(
    timeout: int | None, autojump_clock: trio.testing.MockClock, nursery: trio.Nursery
) -> None:
    """A partial header times out only when a positive read timeout is configured."""
    client, stream = trio.testing.memory_stream_pair()
    stream = cast("trio.SSLStream[trio.SocketStream]", stream)
    stream.socket = MockSocket()
    config = Config()
    config.read_timeout = timeout
    server = TCPServer(ASGIWrapper(echo_framework), config, WorkerContext(None), {}, stream)
    nursery.start_soon(server.run)
    await client.send_all(b"GET / HTTP/1.1\r\n")
    await trio.testing.wait_all_tasks_blocked()
    autojump_clock.jump(2)
    await trio.testing.wait_all_tasks_blocked()
    if timeout is not None and timeout > 0:
        with trio.fail_after(1):
            assert await client.receive_some(1024) == b""
    else:
        await client.send_all(b"Host: hypercorn\r\n\r\n")
        with trio.fail_after(1):
            assert (await client.receive_some(1024)).startswith(b"HTTP/1.1 200 ")
        await client.send_eof()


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
