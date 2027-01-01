from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.task_group import _handle
from hypercorn.typing import ASGIReceiveEvent, ASGISendEvent, HTTPScope, Scope


@pytest.mark.trio
async def test_cancelled_app_ignores_send_error_on_close(http_scope: HTTPScope) -> None:
    started = trio.Event()

    async def _hang_app(
        scope: Scope,
        receive: Callable[[], Awaitable[ASGIReceiveEvent]],
        send: Callable[[ASGISendEvent], Awaitable[None]],
    ) -> None:
        started.set()
        await trio.sleep_forever()

    async def _failing_send(message: ASGISendEvent | None) -> None:
        raise AssertionError("cannot call write() after reset()")

    def _noop(*args: object) -> None:
        return None

    with trio.CancelScope() as cancel_scope:
        async with trio.open_nursery() as nursery:
            nursery.start_soon(
                _handle,
                ASGIWrapper(_hang_app),
                Config(),
                http_scope,
                AsyncMock(),
                _failing_send,
                _noop,
                _noop,
            )
            await started.wait()
            cancel_scope.cancel()
    assert cancel_scope.cancelled_caught


@pytest.mark.trio
async def test_cancelled_exception_group_ignores_send_error_on_close(
    http_scope: HTTPScope,
) -> None:
    async def _cancelled_group_app(
        scope: Scope,
        receive: Callable[[], Awaitable[ASGIReceiveEvent]],
        send: Callable[[ASGISendEvent], Awaitable[None]],
    ) -> None:
        raise BaseExceptionGroup("cancelled", [trio.Cancelled._create()])

    async def _failing_send(message: ASGISendEvent | None) -> None:
        raise AssertionError("cannot call write() after reset()")

    def _noop(*args: object) -> None:
        return None

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await _handle(
            ASGIWrapper(_cancelled_group_app),
            Config(),
            http_scope,
            AsyncMock(),
            _failing_send,
            _noop,
            _noop,
        )
    assert exc_info.value.subgroup(trio.Cancelled) is not None


@pytest.mark.trio
async def test_non_cancelled_app_propagates_send_error_on_close(http_scope: HTTPScope) -> None:
    async def _ok_app(
        scope: Scope,
        receive: Callable[[], Awaitable[ASGIReceiveEvent]],
        send: Callable[[ASGISendEvent], Awaitable[None]],
    ) -> None:
        return None

    async def _failing_send(message: ASGISendEvent | None) -> None:
        raise RuntimeError("send failed")

    def _noop(*args: object) -> None:
        return None

    with pytest.raises(RuntimeError, match="send failed"):
        await _handle(
            ASGIWrapper(_ok_app),
            Config(),
            http_scope,
            AsyncMock(),
            _failing_send,
            _noop,
            _noop,
        )
