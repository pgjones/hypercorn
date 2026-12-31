from __future__ import annotations

import asyncio

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.tcp_server import TCPServer
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope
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
@pytest.mark.parametrize("reset", [False, True])
async def test_stalled_response_after_disconnect(reset: bool) -> None:
    """An app waiting between chunks can finish cleanup without another send or receive."""
    stopped = asyncio.Event()

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            await send({"type": "http.response.body", "body": b"first", "more_body": True})
            await asyncio.Future()
        finally:
            stopped.set()

    config = Config()
    config.h11_half_close_timeout = 0.01
    reader, writer = asyncio.StreamReader(), MemoryWriter()
    server = TCPServer(
        ASGIWrapper(app),
        asyncio.get_running_loop(),
        config,
        WorkerContext(None),
        {},
        reader,
        writer,  # type: ignore
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(server.run())
        reader.feed_data(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
        await writer.receive()
        assert await writer.receive() == b"5\r\nfirst\r\n"
        if reset:
            reader.set_exception(ConnectionResetError())
        else:
            reader.feed_eof()
        await stopped.wait()
