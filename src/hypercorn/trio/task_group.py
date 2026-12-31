from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Any

import trio

from ..config import Config
from ..typing import AppWrapper, ASGIReceiveEvent, ASGISendEvent, Scope
from ..utils import ClientDisconnectedError


class _AppQueue:
    """Keep the final disconnect separate from the bounded application input."""

    def __init__(self, max_size: int) -> None:
        self._disconnect: ASGIReceiveEvent | None = None
        self._send, self._receive = trio.open_memory_channel[ASGIReceiveEvent](max_size)

    def close(self, disconnect: ASGIReceiveEvent | None = None) -> None:
        """Release blocked writers when the stream closes or the app exits early."""
        if self._disconnect is None:
            self._disconnect = disconnect
            self._send.close()

    async def receive(self) -> ASGIReceiveEvent:
        try:
            return await self._receive.receive()
        except trio.EndOfChannel:
            if self._disconnect is None:
                raise
        # An app polling for disconnect must still allow cancellation.
        await trio.sleep(0)
        return self._disconnect.copy()

    async def put(self, message: ASGIReceiveEvent) -> None:
        if message["type"] in ("http.disconnect", "websocket.disconnect"):
            self.close(message)
            return
        try:
            await self._send.send(message)
        except trio.ClosedResourceError:
            # The app finished while the producer was waiting for space.
            pass


async def _handle(
    app: AppWrapper,
    config: Config,
    scope: Scope,
    app_queue: _AppQueue,
    send: Callable[[ASGISendEvent | None], Awaitable[None]],
    sync_spawn: Callable,
    call_soon: Callable,
) -> None:
    try:
        await app(scope, app_queue.receive, send, sync_spawn, call_soon)
    except trio.Cancelled:
        raise
    except ClientDisconnectedError:
        pass
    except BaseExceptionGroup as error:
        _, other_errors = error.split(trio.Cancelled)
        if other_errors is not None:
            await config.log.exception("An error has occurred within the ASGI Framework")
        else:
            raise
    except Exception:
        await config.log.exception("An error has occurred within the ASGI Framework")
    finally:
        app_queue.close()
        await send(None)


class TaskGroup:
    def __init__(self) -> None:
        self._nursery: trio.Nursery | None = None
        self._nursery_manager: AbstractAsyncContextManager[trio.Nursery] | None = None

    async def spawn_app(
        self,
        app: AppWrapper,
        config: Config,
        scope: Scope,
        send: Callable[[ASGISendEvent | None], Awaitable[None]],
    ) -> Callable[[ASGIReceiveEvent], Awaitable[None]]:
        app_queue = _AppQueue(config.max_app_queue_size)
        self._nursery.start_soon(
            _handle,
            app,
            config,
            scope,
            app_queue,
            send,
            trio.to_thread.run_sync,
            trio.from_thread.run,
        )
        return app_queue.put

    def spawn(self, func: Callable, *args: Any) -> None:
        self._nursery.start_soon(func, *args)

    async def __aenter__(self) -> TaskGroup:
        self._nursery_manager = trio.open_nursery()
        self._nursery = await self._nursery_manager.__aenter__()
        return self

    async def __aexit__(self, exc_type: type, exc_value: BaseException, tb: TracebackType) -> None:
        await self._nursery_manager.__aexit__(exc_type, exc_value, tb)
        self._nursery_manager = None
        self._nursery = None
