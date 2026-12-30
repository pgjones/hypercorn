from __future__ import annotations

import asyncio
from functools import partial
from urllib.parse import urlsplit

import pytest
import trio
import trio.testing

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.run import worker_serve as asyncio_serve
from hypercorn.config import Config
from hypercorn.trio.run import worker_serve as trio_serve
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope

PARTIAL_REQUEST = b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 2\r\n\r\na"


async def _app(
    shutdown: asyncio.Event | trio.Event,
    scope: Scope,
    receive: ASGIReceiveCallable,
    send: ASGISendCallable,
) -> None:
    """Trigger shutdown with one byte of the request body still outstanding."""
    if scope["type"] == "lifespan":
        assert (await receive())["type"] == "lifespan.startup"
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await send({"type": "lifespan.shutdown.complete"})
        return

    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return
        body += message["body"]
        if not message["more_body"]:
            break
        shutdown.set()
    assert body == b"ab"
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b"", "more_body": False})


@pytest.mark.asyncio
async def test_asyncio_shutdown_during_upload() -> None:
    """Closing the listener must leave an active client's transport available."""
    config = Config()
    config.bind = ["127.0.0.1:0"]
    sockets = config.create_sockets()
    listener = sockets.insecure_sockets[0]
    listener.listen(config.backlog)
    shutdown = asyncio.Event()
    app = ASGIWrapper(partial(_app, shutdown))

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(
            asyncio_serve(app, config, sockets=sockets, shutdown_trigger=shutdown.wait)
        )
        reader, writer = await asyncio.open_connection(*listener.getsockname())
        writer.write(PARTIAL_REQUEST)
        await shutdown.wait()
        while listener.fileno() != -1:
            await asyncio.sleep(0)
        writer.write(b"b")
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
    assert response.startswith(b"HTTP/1.1 204 ")
    assert response.endswith(b"\r\n\r\n")


@pytest.mark.trio
async def test_trio_shutdown_during_upload() -> None:
    """An immediate lifespan shutdown must not cancel a request within its grace period."""
    config = Config()
    config.bind = ["127.0.0.1:0"]
    shutdown = trio.Event()
    app = ASGIWrapper(partial(_app, shutdown))

    with trio.fail_after(5):
        async with trio.open_nursery() as nursery:
            binds = await nursery.start(
                partial(trio_serve, app, config, shutdown_trigger=shutdown.wait)
            )
            port = urlsplit(binds[0]).port
            assert port is not None
            async with await trio.open_tcp_stream("127.0.0.1", port) as stream:
                await stream.send_all(PARTIAL_REQUEST)
                await shutdown.wait()
                await trio.testing.wait_all_tasks_blocked()
                await stream.send_all(b"b")
                response = b"".join([part async for part in stream])
    assert response.startswith(b"HTTP/1.1 204 ")
    assert response.endswith(b"\r\n\r\n")
