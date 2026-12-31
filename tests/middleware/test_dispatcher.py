from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import cast
from unittest.mock import AsyncMock, call

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.middleware.dispatcher import AsyncioDispatcherMiddleware, TrioDispatcherMiddleware
from hypercorn.protocol.events import EndBody, Request, Response, StreamClosed
from hypercorn.protocol.ws_stream import WSStream
from hypercorn.typing import ConnectionState, HTTPScope, Scope, WebsocketScope


async def no_lifespan_framework(scope: Scope, receive: Callable, send: Callable) -> None:
    raise Exception()


@pytest.mark.asyncio
async def test_dispatcher_middleware(http_scope: HTTPScope) -> None:
    class EchoFramework:
        def __init__(self, name: str) -> None:
            self.name = name

        async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
            scope = cast(HTTPScope, scope)
            response = f"{self.name}-{scope['path']}"
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", b"%d" % len(response))],
                }
            )
            await send({"type": "http.response.body", "body": response.encode()})

    app = AsyncioDispatcherMiddleware(
        {"/api/x": EchoFramework("apix"), "/api": EchoFramework("api")}
    )

    sent_events = []

    async def send(message: dict) -> None:
        sent_events.append(message)

    await app({**http_scope, **{"path": "/api/x/b"}}, None, send)  # type: ignore
    await app({**http_scope, **{"path": "/api/b"}}, None, send)  # type: ignore
    await app({**http_scope, **{"path": "/"}}, None, send)  # type: ignore
    assert sent_events == [
        {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"13")]},
        {"type": "http.response.body", "body": b"apix-/api/x/b"},
        {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"10")]},
        {"type": "http.response.body", "body": b"api-/api/b"},
        {"type": "http.response.start", "status": 404, "headers": [(b"content-length", b"0")]},
        {"type": "http.response.body"},
    ]


class ScopeFramework:
    def __init__(self, name: str) -> None:
        self.name = name

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        await send({"type": "lifespan.startup.complete"})


@pytest.mark.asyncio
async def test_asyncio_dispatcher_lifespan() -> None:
    app = AsyncioDispatcherMiddleware(
        {
            "/apix": ScopeFramework("apix"),
            "/api": ScopeFramework("api"),
            "/no": no_lifespan_framework,
        }
    )

    sent_events = []

    async def send(message: dict) -> None:
        sent_events.append(message)

    async def receive() -> dict:
        return {"type": "lifespan.shutdown"}

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)
    assert sent_events == [{"type": "lifespan.startup.complete"}]


@pytest.mark.trio
async def test_trio_dispatcher_lifespan() -> None:
    app = TrioDispatcherMiddleware(
        {
            "/apix": ScopeFramework("apix"),
            "/api": ScopeFramework("api"),
            "/no": no_lifespan_framework,
        }
    )

    sent_events = []

    async def send(message: dict) -> None:
        sent_events.append(message)

    async def receive() -> dict:
        return {"type": "lifespan.shutdown"}

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)
    assert sent_events == [{"type": "lifespan.startup.complete"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("denial_extension", [True, False])
async def test_unmatched_websocket_handshake(denial_extension: bool) -> None:
    config = Config()
    config._log = AsyncMock()
    send = AsyncMock()
    dispatcher = AsyncioDispatcherMiddleware({"/mounted": no_lifespan_framework})

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        if not denial_extension:
            scope = cast(WebsocketScope, scope).copy()
            scope["extensions"] = {}
        await dispatcher(scope, receive, send)

    async with TaskGroup(asyncio.get_running_loop()) as task_group:
        stream = WSStream(
            ASGIWrapper(app), config, WorkerContext(None), task_group, False, None, None, send, 1
        )
        await stream.handle(
            Request(
                stream_id=1,
                http_version="1.1",
                headers=[
                    (b"connection", b"upgrade"),
                    (b"sec-websocket-version", b"13"),
                    (b"upgrade", b"websocket"),
                    (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
                ],
                raw_path=b"/missing",
                method="GET",
                state=ConnectionState({}),
            )
        )
    status = 404 if denial_extension else 403
    headers = [(b"content-length", b"0")]
    if not denial_extension:
        headers.append((b"connection", b"close"))
    assert send.call_args_list == [
        call(Response(stream_id=1, status_code=status, headers=headers)),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    config._log.exception.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"extensions": {"other": {}}}])
async def test_unmatched_websocket_without_denial_extension(extra: dict) -> None:
    app = AsyncioDispatcherMiddleware({"/mounted": no_lifespan_framework})
    send = AsyncMock()
    await app({"type": "websocket", "path": "/missing", **extra}, None, send)  # type: ignore
    send.assert_awaited_once_with({"type": "websocket.close"})


@pytest.mark.asyncio
async def test_matched_websocket_forwarded() -> None:
    mounted = AsyncMock()
    app = AsyncioDispatcherMiddleware({"/mounted": mounted})
    scope = {"type": "websocket", "path": "/mounted/socket", "root_path": "/root"}
    receive, send = AsyncMock(), AsyncMock()
    await app(scope, receive, send)  # type: ignore
    mounted.assert_awaited_once_with({**scope, "root_path": "/root/mounted"}, receive, send)
    assert scope["root_path"] == "/root"
