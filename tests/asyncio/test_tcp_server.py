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
async def test_early_response_while_app_runs() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    app_can_finish = asyncio.Event()

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] != "http":
            return
        await receive()
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]}
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        if scope["path"] == "/busy":
            await app_can_finish.wait()

    reader = MemoryReader()
    writer = MemoryWriter()
    server = TCPServer(
        ASGIWrapper(app),
        event_loop,
        Config(),
        WorkerContext(None),
        {},
        reader,  # type: ignore
        writer,  # type: ignore
    )
    task = event_loop.create_task(server.run())

    async def _read_response() -> bytes:
        data = b""
        while not data.endswith(b"ok"):
            chunk = await writer.receive()
            if chunk == b"" and writer.is_closed:
                break
            data += chunk
        return data

    await reader.send(b"POST /busy HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 2\r\n\r\na")
    first = await _read_response()
    assert first.startswith(b"HTTP/1.1 200 ")
    assert first.endswith(b"ok")

    await reader.send(b"bGET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await asyncio.sleep(0.01)
    app_can_finish.set()

    second = await _read_response()
    assert second.startswith(b"HTTP/1.1 200 ")
    assert second.endswith(b"ok")

    reader.close()
    await task
