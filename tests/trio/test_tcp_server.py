from __future__ import annotations

import logging
from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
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
@pytest.mark.parametrize("reason", ["read", "keep-alive", "shutdown", "peer-close"])
async def test_connection_timeout_logging(
    reason: str, caplog: pytest.LogCaptureFixture, nursery: trio.Nursery
) -> None:
    config = Config()
    config.errorlog = logging.getLogger("hypercorn.timeout-test")
    caplog.set_level(logging.DEBUG, logger="hypercorn.timeout-test")
    config.read_timeout = 1 if reason == "read" else None
    config.keep_alive_timeout = 1 if reason == "keep-alive" else 60
    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    context = WorkerContext(None)
    server = TCPServer(ASGIWrapper(echo_framework), config, context, {}, server_stream)
    if reason == "shutdown":
        await context.terminated.set()
    elif reason == "peer-close":
        await client_stream.send_eof()

    nursery.start_soon(server.run)
    with trio.fail_after(5):
        assert await client_stream.receive_some(1024) == b""

    messages = [
        record.getMessage() for record in caplog.records if record.name == "hypercorn.timeout-test"
    ]
    expected = (
        [f"Closing connection due to {reason} timeout"] if reason in {"read", "keep-alive"} else []
    )
    assert messages == expected
