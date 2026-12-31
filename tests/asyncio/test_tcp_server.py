from __future__ import annotations

import asyncio
import logging

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.tcp_server import TCPServer
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from .helpers import MemoryReader, MemoryWriter
from ..helpers import echo_framework


@pytest.mark.asyncio
async def test_completes_on_closed() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    server = TCPServer(
        ASGIWrapper(echo_framework),
        event_loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        MemoryWriter(),  # type: ignore
    )
    server.reader.close()  # type: ignore
    await server.run()
    # Key is that this line is reached, rather than the above line
    # hanging.


@pytest.mark.asyncio
async def test_complets_on_half_close() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    server = TCPServer(
        ASGIWrapper(echo_framework),
        event_loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        MemoryWriter(),  # type: ignore
    )
    task = event_loop.create_task(server.run())
    await server.reader.send(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")  # type: ignore
    server.reader.close()  # type: ignore
    await task
    data = await server.writer.receive()  # type: ignore
    assert (
        data
        == b"HTTP/1.1 200 \r\ncontent-length: 348\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n"  # noqa: E501
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["read", "keep-alive", "shutdown", "peer-close"])
async def test_connection_timeout_logging(reason: str, caplog: pytest.LogCaptureFixture) -> None:
    config = Config()
    config.errorlog = logging.getLogger("hypercorn.timeout-test")
    caplog.set_level(logging.DEBUG, logger="hypercorn.timeout-test")
    config.read_timeout = 1 if reason == "read" else None
    config.keep_alive_timeout = 1 if reason == "keep-alive" else 60
    reader = MemoryReader()
    writer = MemoryWriter()
    context = WorkerContext(None)
    server = TCPServer(
        ASGIWrapper(echo_framework),
        asyncio.get_running_loop(),
        config,
        context,
        {},
        reader,  # type: ignore
        writer,  # type: ignore
    )
    if reason == "shutdown":
        await context.terminated.set()
    elif reason == "peer-close":
        reader.close()

    task = asyncio.create_task(server.run())
    try:
        assert await asyncio.wait_for(writer.receive(), timeout=5) == b""
    finally:
        reader.close()
        await asyncio.wait_for(task, timeout=5)

    assert writer.is_closed
    messages = [
        record.getMessage() for record in caplog.records if record.name == "hypercorn.timeout-test"
    ]
    expected = (
        [f"Closing connection due to {reason} timeout"] if reason in {"read", "keep-alive"} else []
    )
    assert messages == expected
