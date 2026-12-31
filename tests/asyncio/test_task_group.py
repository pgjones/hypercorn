from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.config import Config
from hypercorn.typing import HTTPRequestEvent, HTTPScope, Scope


@pytest.mark.asyncio
async def test_spawn_app(http_scope: HTTPScope) -> None:
    """A full queue preserves request order and drains before repeated disconnects."""
    loop = asyncio.get_running_loop()
    config = Config()
    config.max_app_queue_size = 1
    first: HTTPRequestEvent = {"type": "http.request", "body": b"a", "more_body": True}
    last: HTTPRequestEvent = {"type": "http.request", "body": b"b", "more_body": False}

    async def _echo_app(scope: Scope, receive: Callable, send: Callable) -> None:
        """The first disconnect is ready immediately, then a waiting peer gets a turn."""
        await send(await receive())
        await send(await receive())
        loop.call_soon(app_queue.put_nowait, "peer")
        await send(await receive())
        await send(await receive())

    app_queue: asyncio.Queue = asyncio.Queue()
    async with asyncio.timeout(1), TaskGroup(loop) as task_group:
        put = await task_group.spawn_app(ASGIWrapper(_echo_app), config, http_scope, app_queue.put)
        await put(first)
        await put(last)
        await put({"type": "http.disconnect"})
        assert await app_queue.get() == first
        assert await app_queue.get() == last
        assert await app_queue.get() == {"type": "http.disconnect"}
        assert await app_queue.get() == "peer"
        assert await app_queue.get() == {"type": "http.disconnect"}


@pytest.mark.asyncio
async def test_spawn_app_error(http_scope: HTTPScope) -> None:
    """An app exiting without a response releases a blocked request writer."""
    config = Config()
    config.max_app_queue_size = 1
    ready = asyncio.Event()

    async def _error_app(scope: Scope, receive: Callable, send: Callable) -> None:
        await ready.wait()
        raise Exception()

    app_queue: asyncio.Queue = asyncio.Queue()
    async with asyncio.timeout(1), TaskGroup(asyncio.get_running_loop()) as task_group:
        put = await task_group.spawn_app(ASGIWrapper(_error_app), config, http_scope, app_queue.put)
        await put({"type": "http.request", "body": b"a", "more_body": True})
        ready.set()
        await put({"type": "http.request", "body": b"b", "more_body": False})
    assert (await app_queue.get()) is None
