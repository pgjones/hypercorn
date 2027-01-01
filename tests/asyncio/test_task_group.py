from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import _handle, TaskGroup
from hypercorn.config import Config
from hypercorn.typing import HTTPScope, Scope


@pytest.mark.asyncio
async def test_spawn_app(http_scope: HTTPScope) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    async def _echo_app(scope: Scope, receive: Callable, send: Callable) -> None:
        while True:
            message = await receive()
            if message is None:
                return
            await send(message)

    app_queue: asyncio.Queue = asyncio.Queue()
    async with TaskGroup(event_loop) as task_group:
        put = await task_group.spawn_app(
            ASGIWrapper(_echo_app), Config(), http_scope, app_queue.put
        )
        await put({"type": "http.disconnect"})
        assert (await app_queue.get()) == {"type": "http.disconnect"}
        await put(None)


@pytest.mark.asyncio
async def test_spawn_app_error(http_scope: HTTPScope) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    async def _error_app(scope: Scope, receive: Callable, send: Callable) -> None:
        raise Exception()

    app_queue: asyncio.Queue = asyncio.Queue()
    async with TaskGroup(event_loop) as task_group:
        await task_group.spawn_app(ASGIWrapper(_error_app), Config(), http_scope, app_queue.put)
    assert (await app_queue.get()) is None


@pytest.mark.asyncio
async def test_cancelled_app_ignores_send_error_on_close(http_scope: HTTPScope) -> None:
    started = asyncio.Event()

    async def _hang_app(scope: Scope, receive: Callable, send: Callable) -> None:
        started.set()
        await asyncio.Event().wait()

    async def _failing_send(message: object) -> None:
        raise AssertionError("cannot call write() after reset()")

    task = asyncio.create_task(
        _handle(
            ASGIWrapper(_hang_app),
            Config(),
            http_scope,
            AsyncMock(),
            _failing_send,
            lambda fn, *args: None,
            lambda fn, *args: None,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancelled_exception_group_ignores_send_error_on_close(
    http_scope: HTTPScope,
) -> None:
    async def _cancelled_group_app(scope: Scope, receive: Callable, send: Callable) -> None:
        raise BaseExceptionGroup("cancelled", [asyncio.CancelledError()])

    async def _failing_send(message: object) -> None:
        raise AssertionError("cannot call write() after reset()")

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await _handle(
            ASGIWrapper(_cancelled_group_app),
            Config(),
            http_scope,
            AsyncMock(),
            _failing_send,
            lambda fn, *args: None,
            lambda fn, *args: None,
        )
    assert exc_info.value.subgroup(asyncio.CancelledError) is not None


@pytest.mark.asyncio
async def test_non_cancelled_app_propagates_send_error_on_close(http_scope: HTTPScope) -> None:
    async def _ok_app(scope: Scope, receive: Callable, send: Callable) -> None:
        return None

    async def _failing_send(message: object) -> None:
        raise RuntimeError("send failed")

    with pytest.raises(RuntimeError, match="send failed"):
        await _handle(
            ASGIWrapper(_ok_app),
            Config(),
            http_scope,
            AsyncMock(),
            _failing_send,
            lambda fn, *args: None,
            lambda fn, *args: None,
        )
