from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup as AsyncioTaskGroup
from hypercorn.asyncio.worker_context import WorkerContext as AsyncioWorkerContext
from hypercorn.config import Config
from hypercorn.events import RawData
from hypercorn.protocol.h11 import H11Protocol
from hypercorn.trio.task_group import TaskGroup as TrioTaskGroup
from hypercorn.trio.worker_context import WorkerContext as TrioWorkerContext
from hypercorn.typing import (
    ASGIFramework,
    ASGIReceiveCallable,
    ASGIReceiveEvent,
    ASGISendCallable,
    ConnectionState,
    Scope,
    TaskGroup,
    WorkerContext,
)


def _protocol(
    app: ASGIFramework, config: Config, context: WorkerContext, task_group: TaskGroup
) -> H11Protocol:
    """Run a real HTTP/1.1 stream with an in-memory transport."""
    return H11Protocol(
        ASGIWrapper(app),
        config,
        context,
        task_group,
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )


async def _early_response(context: WorkerContext, task_group: TaskGroup) -> None:
    """Reuse the connection, then finish a response while the body producer is blocked."""
    config = Config()
    config.max_app_queue_size = 1
    received: list[ASGIReceiveEvent] = []

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        """Send before reading the queued request, then drain it."""
        await ready.wait()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        received.extend([await receive(), await receive()])
        await finished.set()

    protocol = _protocol(app, config, context, task_group)
    ready = context.event_class()
    finished = context.event_class()
    await protocol.handle(RawData(data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n"))
    await ready.set()
    await finished.wait()

    await ready.clear()
    await finished.clear()
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 2\r\n\r\na")
    )
    await ready.set()
    await protocol.handle(RawData(data=b"b"))
    await finished.wait()

    assert received == [
        {"type": "http.request", "body": b"", "more_body": False},
        {"type": "http.disconnect"},
        {"type": "http.request", "body": b"a", "more_body": True},
        {"type": "http.disconnect"},
    ]


@pytest.mark.asyncio
async def test_asyncio_early_response_with_full_queue() -> None:
    """A full asyncio queue must not block the response that closes the stream."""
    async with AsyncioTaskGroup(asyncio.get_running_loop()) as group:
        await asyncio.wait_for(_early_response(AsyncioWorkerContext(None), group), 3)


@pytest.mark.trio
async def test_trio_early_response_with_full_queue() -> None:
    """A full Trio channel must not block the response that closes the stream."""
    with trio.fail_after(3):
        async with TrioTaskGroup() as group:
            await _early_response(TrioWorkerContext(None), group)


async def _receive_after_response(
    context: WorkerContext, task_group: TaskGroup, *, eager: bool = False
) -> None:
    """A completed response must unblock receive while the connection stays open."""
    received: list[ASGIReceiveEvent] = []
    finished = context.event_class()

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        """Wait for disconnect after sending the last body message."""
        if not eager:
            received.append(await receive())
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        received.append(await receive())
        await finished.set()

    protocol = _protocol(app, Config(), context, task_group)
    await protocol.handle(RawData(data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n"))
    await finished.wait()
    if eager:
        assert received == [{"type": "http.disconnect"}]
    else:
        assert received == [
            {"type": "http.request", "body": b"", "more_body": False},
            {"type": "http.disconnect"},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [False, True])
async def test_asyncio_receive_after_response(eager: bool) -> None:
    """The app can wait for disconnect even when it responds during task creation."""
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    if eager:
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with AsyncioTaskGroup(loop) as group:
            await asyncio.wait_for(
                _receive_after_response(AsyncioWorkerContext(None), group, eager=eager), 3
            )
    finally:
        loop.set_task_factory(factory)


@pytest.mark.trio
async def test_trio_receive_after_response() -> None:
    """The Trio app can wait for disconnect after its final send returns."""
    with trio.fail_after(3):
        async with TrioTaskGroup() as group:
            await _receive_after_response(TrioWorkerContext(None), group)
