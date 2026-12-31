from __future__ import annotations

import asyncio

import pytest
import trio
from wsproto.connection import Connection, ConnectionType
from wsproto.events import TextMessage

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup as AsyncioTaskGroup
from hypercorn.asyncio.worker_context import WorkerContext as AsyncioWorkerContext
from hypercorn.config import Config
from hypercorn.events import Event, RawData
from hypercorn.protocol.h11 import H11Protocol
from hypercorn.trio.task_group import TaskGroup as TrioTaskGroup
from hypercorn.trio.worker_context import WorkerContext as TrioWorkerContext
from hypercorn.typing import (
    ASGIReceiveCallable,
    ASGIReceiveEvent,
    ASGISendCallable,
    ConnectionState,
    Scope,
    TaskGroup,
    WorkerContext,
)


async def _early_response(context: WorkerContext, group: TaskGroup, websocket: bool) -> None:
    """Finish sending with one unread message and another on the way."""
    config = Config()
    config.max_app_queue_size = 1
    accepted = context.event_class()
    ready = context.event_class()
    done = context.event_class()
    received: list[ASGIReceiveEvent] = []
    response = bytearray()

    async def write(event: Event) -> None:
        """Capture the response without introducing a socket wait."""
        if isinstance(event, RawData):
            response.extend(event.data)

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        """Only read the queued input after the final send returns."""
        if websocket:
            await receive()
            await send({"type": "websocket.accept", "headers": [], "subprotocol": None})
            await accepted.set()
        await ready.wait()
        if websocket:
            await send({"type": "websocket.close", "code": 1000, "reason": "done"})
        else:
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        received.append(await receive())
        received.append(await receive())
        await done.set()

    protocol = H11Protocol(
        ASGIWrapper(app), config, context, group, ConnectionState({}), False, None, None, write
    )
    if websocket:
        await protocol.handle(
            RawData(
                data=(
                    b"GET / HTTP/1.1\r\nHost: hypercorn\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n"
                    b"Upgrade: websocket\r\n\r\n"
                )
            )
        )
        await accepted.wait()
        client = Connection(ConnectionType.CLIENT)
        await protocol.handle(RawData(data=client.send(TextMessage(data="a"))))
        await ready.set()
        await protocol.handle(RawData(data=client.send(TextMessage(data="b"))))
        await done.wait()
        assert received == [
            {"type": "websocket.receive", "text": "a", "bytes": None},
            {"type": "websocket.disconnect", "code": 1000, "reason": "done"},
        ]
    else:
        await protocol.handle(
            RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 2\r\n\r\na")
        )
        await ready.set()
        await protocol.handle(RawData(data=b"b"))
        await done.wait()
        assert response.startswith(b"HTTP/1.1 204 ")
        assert response.endswith(b"\r\n\r\n")
        assert received == [
            {"type": "http.request", "body": b"a", "more_body": True},
            {"type": "http.disconnect"},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [False, True])
async def test_asyncio_early_response(websocket: bool) -> None:
    """A full queue must not block the final send or strand the input producer."""
    async with asyncio.timeout(3), AsyncioTaskGroup(asyncio.get_running_loop()) as group:
        await _early_response(AsyncioWorkerContext(None), group, websocket)


@pytest.mark.trio
@pytest.mark.parametrize("websocket", [False, True])
async def test_trio_early_response(websocket: bool) -> None:
    """A full channel must not block the final send or strand the input producer."""
    with trio.fail_after(3):
        async with TrioTaskGroup() as group:
            await _early_response(TrioWorkerContext(None), group, websocket)
