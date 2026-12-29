from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from types import TracebackType
from typing import Any

from ..config import Config
from ..typing import AppWrapper, ASGIReceiveCallable, ASGIReceiveEvent, ASGISendEvent, Scope
from ..utils import ClientDisconnectedError


async def _handle(
    app: AppWrapper,
    config: Config,
    scope: Scope,
    receive: ASGIReceiveCallable,
    send: Callable[[ASGISendEvent | None], Awaitable[None]],
    sync_spawn: Callable,
    call_soon: Callable,
) -> None:
    try:
        await app(scope, receive, send, sync_spawn, call_soon)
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
        app_queue: asyncio.Queue[ASGIReceiveEvent] = asyncio.Queue(config.max_app_queue_size)
        disconnected = False
        writable: asyncio.Event | None = None

        async def receive() -> ASGIReceiveEvent:
            """Drain queued request events before reporting a deferred disconnect."""
            if disconnected and app_queue.empty():
                return {"type": "http.disconnect"}
            message = await app_queue.get()
            if writable is not None:
                writable.set()
            return message

        async def put(message: ASGIReceiveEvent) -> None:
            """A final response must not wait for the sending app to free a slot."""
            nonlocal disconnected, writable
            if writable is None and not app_queue.full():
                app_queue.put_nowait(message)
                return

            # A body producer may still be waiting even if a slot just opened.
            if message["type"] == "http.disconnect":
                disconnected = True
                if writable is not None:
                    writable.set()
                if not app_queue.full():
                    app_queue.put_nowait(message)
                return

            while app_queue.full() and not disconnected:
                if writable is None:
                    writable = asyncio.Event()
                writable.clear()
                await writable.wait()
            if not disconnected:
                app_queue.put_nowait(message)

        def _call_soon(func: Callable, *args: Any) -> Any:
            future = asyncio.run_coroutine_threadsafe(func(*args), self._loop)
            return future.result()

        self.spawn(
            _handle,
            app,
            config,
            scope,
            receive,
            send,
            partial(self._loop.run_in_executor, None),
            _call_soon,
        )
        return put

    def spawn(self, func: Callable, *args: Any) -> None:
        self._task_group.create_task(func(*args))

    async def __aenter__(self) -> TaskGroup:
        await self._task_group.__aenter__()
        return self

    async def __aexit__(self, exc_type: type, exc_value: BaseException, tb: TracebackType) -> None:
        await self._task_group.__aexit__(exc_type, exc_value, tb)
