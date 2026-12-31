from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from types import TracebackType
from typing import Any

from ..config import Config
from ..typing import AppWrapper, ASGIReceiveEvent, ASGISendEvent, Scope
from ..utils import ClientDisconnectedError


class _AppQueue:
    """Keep the final disconnect separate from the bounded application input."""

    def __init__(self, max_size: int) -> None:
        self._disconnect: ASGIReceiveEvent | None = None
        self._reported = False
        self._queue: asyncio.Queue[ASGIReceiveEvent] = asyncio.Queue(max_size)

    def close(self, disconnect: ASGIReceiveEvent | None = None) -> None:
        """Release blocked writers when the stream closes or the app exits early."""
        if self._disconnect is None:
            self._disconnect = disconnect
            self._queue.shutdown()

    async def receive(self) -> ASGIReceiveEvent:
        try:
            if self._queue.empty():
                return await self._queue.get()
            return self._queue.get_nowait()
        except asyncio.QueueShutDown:
            if self._disconnect is None:
                raise
        # A ready disconnect must be visible to non-blocking polls. Repeated
        # reads must still let another task cancel the application.
        if self._reported:
            await asyncio.sleep(0)
        self._reported = True
        return self._disconnect.copy()

    async def put(self, message: ASGIReceiveEvent) -> None:
        if message["type"] in ("http.disconnect", "websocket.disconnect"):
            self.close(message)
            return
        try:
            if self._queue.full():
                await self._queue.put(message)
            else:
                self._queue.put_nowait(message)
        except asyncio.QueueShutDown:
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
    except asyncio.CancelledError:
        raise
    except ClientDisconnectedError:
        pass
    except BaseExceptionGroup as error:
        _, other_errors = error.split(asyncio.CancelledError)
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
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._task_group = asyncio.TaskGroup()

    async def spawn_app(
        self,
        app: AppWrapper,
        config: Config,
        scope: Scope,
        send: Callable[[ASGISendEvent | None], Awaitable[None]],
    ) -> Callable[[ASGIReceiveEvent], Awaitable[None]]:
        app_queue = _AppQueue(config.max_app_queue_size)

        def _call_soon(func: Callable, *args: Any) -> Any:
            future = asyncio.run_coroutine_threadsafe(func(*args), self._loop)
            return future.result()

        self.spawn(
            _handle,
            app,
            config,
            scope,
            app_queue,
            send,
            partial(self._loop.run_in_executor, None),
            _call_soon,
        )
        return app_queue.put

    def spawn(self, func: Callable, *args: Any) -> None:
        self._task_group.create_task(func(*args))

    async def __aenter__(self) -> TaskGroup:
        await self._task_group.__aenter__()
        return self

    async def __aexit__(self, exc_type: type, exc_value: BaseException, tb: TracebackType) -> None:
        await self._task_group.__aexit__(exc_type, exc_value, tb)
