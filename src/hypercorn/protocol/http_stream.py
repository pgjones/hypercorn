from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import auto, Enum
from time import time
from typing import cast
from urllib.parse import unquote

from .events import (
    Body,
    EndBody,
    Event,
    InformationalResponse,
    Request,
    Response,
    StreamClosed,
    Trailers,
)
from ..config import Config
from ..typing import (
    AppWrapper,
    ASGIReceiveEvent,
    ASGISendEvent,
    HTTPEarlyHintEvent,
    HTTPResponseBodyEvent,
    HTTPResponseStartEvent,
    HTTPResponseTrailersEvent,
    HTTPScope,
    HTTPServerPushEvent,
    TaskGroup,
    WorkerContext,
)
from ..utils import (
    build_and_validate_headers,
    ClientDisconnectedError,
    suppress_body,
    UnexpectedEventError,
    UnexpectedMessageError,
    UnsupportedMessageError,
    valid_server_name,
)

TRAILERS_VERSIONS = {"2", "3"}
PUSH_VERSIONS = {"2"}
EARLY_HINTS_VERSIONS = {"2", "3"}


class AppState(Enum):
    OPEN = auto()
    REQUEST = auto()
    RESPONSE = auto()
    TRAILERS = auto()
    CLOSED = auto()


class HTTPStream:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        ssl: bool,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        send: Callable[[Event], Awaitable[None]],
        stream_id: int,
    ) -> None:
        self.app = app
        self.app_put: Callable[[ASGIReceiveEvent], Awaitable[None]] | None = None
        self._response_complete = False
        self.app_state = AppState.OPEN
        self.client = client
        self.closed = False
        self.config = config
        self.context = context
        self.response: HTTPResponseStartEvent
        self.scope: HTTPScope
        self.send = send
        self.scheme = "https" if ssl else "http"
        self.server = server
        self.start_time: float
        self.stream_id = stream_id
        self.task_group = task_group

    @property
    def idle(self) -> bool:
        return False

    async def handle(self, event: Event) -> None:
        match event, self.app_state:
            case Body(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                await self.app_put(
                    {"type": "http.request", "body": bytes(event.data), "more_body": True}
                )
            case Body(), AppState.CLOSED:
                pass  # Ignore as app has finished
            case EndBody(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                await self.app_put({"type": "http.request", "body": b"", "more_body": False})
            case EndBody(), AppState.CLOSED:
                pass  # Ignore as app has finished
            case Request(), AppState.OPEN:
                self.start_time = time()
                path, _, query_string = event.raw_path.partition(b"?")
                self.scope = {
                    "type": "http",
                    "http_version": event.http_version,
                    "asgi": {"spec_version": "2.5", "version": "3.0"},
                    "method": event.method,
                    "scheme": self.scheme,
                    "path": unquote(path.decode("latin-1")),
                    "raw_path": path,
                    "query_string": query_string,
                    "root_path": self.config.root_path,
                    "headers": event.headers,
                    "client": self.client,
                    "server": self.server,
                    "state": event.state.copy(),  # type: ignore[typeddict-item]
                    "extensions": {},
                }

                if event.http_version in TRAILERS_VERSIONS:
                    self.scope["extensions"]["http.response.trailers"] = {}

                if event.http_version in PUSH_VERSIONS:
                    self.scope["extensions"]["http.response.push"] = {}

                if event.http_version in EARLY_HINTS_VERSIONS:
                    self.scope["extensions"]["http.response.early_hint"] = {}

                if valid_server_name(self.config, event.headers):
                    self.app_state = AppState.REQUEST
                    self.app_put = await self.task_group.spawn_app(
                        self.app, self.config, self.scope, self.app_send
                    )
                    # An eager task may finish its response before spawn_app returns.
                    if self._response_complete:
                        await self.app_put({"type": "http.disconnect"})
                else:
                    self.app_state = AppState.CLOSED
                    await self._send_error_response(404)
                    await self.send(StreamClosed(stream_id=self.stream_id))
            case StreamClosed(), AppState.OPEN | AppState.CLOSED:
                self.app_state = AppState.CLOSED
                self.closed = True
            case StreamClosed(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                self.app_state = AppState.CLOSED
                self.closed = True
                await self.app_put({"type": "http.disconnect"})
                await self.config.log.access(self.scope, None, time() - self.start_time)
            case _, _:
                original_state = self.app_state
                self.app_state = AppState.CLOSED
                raise UnexpectedEventError(str(original_state), str(type(event)))

    async def app_send(self, message: ASGISendEvent | None) -> None:
        match message, self.app_state, self.closed:
            case {"type": "http.response.body"}, AppState.RESPONSE, False:
                message = cast(HTTPResponseBodyEvent, message)
                if (
                    not suppress_body(self.scope["method"], int(self.response["status"]))
                    and message.get("body", b"") != b""
                ):
                    await self.send(
                        Body(
                            stream_id=self.stream_id,
                            data=bytes(message.get("body", b"")),
                        )
                    )
                if not message.get("more_body", False):
                    if self.response.get("trailers", False):
                        self.app_state = AppState.TRAILERS
                    else:
                        self.app_state = AppState.CLOSED
                        await self._send_closed()
            case {"type": "http.response.early_hint"}, AppState.REQUEST, False:
                message = cast(HTTPEarlyHintEvent, message)
                if self.scope["http_version"] in EARLY_HINTS_VERSIONS:
                    headers = [(b"link", bytes(link).strip()) for link in message["links"]]
                    await self.send(
                        InformationalResponse(
                            stream_id=self.stream_id,
                            headers=headers,
                            status_code=103,
                        )
                    )
                else:
                    raise UnsupportedMessageError(message["type"], self.scope["http_version"])
            case {"type": "http.response.push"}, AppState.REQUEST | AppState.RESPONSE, False:
                message = cast(HTTPServerPushEvent, message)
                if self.scope["http_version"] in PUSH_VERSIONS:
                    if not isinstance(message["path"], str):
                        raise TypeError(f"{message['path']} must be str")
                    headers = [(b":scheme", self.scope["scheme"].encode())]
                    for name, value in self.scope["headers"]:
                        if name == b"host":
                            headers.append((b":authority", value))
                    headers.extend(build_and_validate_headers(message["headers"]))
                    await self.send(
                        Request(
                            stream_id=self.stream_id,
                            headers=headers,
                            http_version=self.scope["http_version"],
                            method="GET",
                            raw_path=message["path"].encode(),
                            state=self.scope["state"],
                        )
                    )
                else:
                    raise UnsupportedMessageError(message["type"], self.scope["http_version"])
            case {"type": "http.response.start"}, AppState.REQUEST, False:
                message = cast(HTTPResponseStartEvent, message)
                self.response = message
                headers = build_and_validate_headers(self.response.get("headers", []))
                self.app_state = AppState.RESPONSE
                await self.send(
                    Response(
                        stream_id=self.stream_id,
                        headers=headers,
                        status_code=int(self.response["status"]),
                    )
                )
            case {"type": "http.response.trailers"}, AppState.REQUEST, False:
                message = cast(HTTPResponseTrailersEvent, message)
                if self.scope["http_version"] in TRAILERS_VERSIONS:
                    for name, value in self.scope["headers"]:
                        if name == b"te" and value.lower() == b"trailers":
                            headers = build_and_validate_headers(message["headers"])
                            self.response = {
                                "type": "http.response.start",
                                "status": 200,
                                "headers": headers,
                            }
                            await self.send(
                                Response(
                                    stream_id=self.stream_id,
                                    headers=headers,
                                    status_code=200,
                                )
                            )
                            self.app_state = AppState.TRAILERS
                            break

                    if not message.get("more_trailers", False):
                        self.app_state = AppState.CLOSED
                        await self._send_closed()
                else:
                    raise UnsupportedMessageError(message["type"], self.scope["http_version"])
            case {"type": "http.response.trailers"}, AppState.TRAILERS, False:
                message = cast(HTTPResponseTrailersEvent, message)
                if self.scope["http_version"] in TRAILERS_VERSIONS:
                    for name, value in self.scope["headers"]:
                        if name == b"te" and value.lower() == b"trailers":
                            headers = build_and_validate_headers(message["headers"])
                            await self.send(Trailers(stream_id=self.stream_id, headers=headers))
                            break

                    if not message.get("more_trailers", False):
                        self.app_state = AppState.CLOSED
                        await self._send_closed()
                else:
                    raise UnsupportedMessageError(message["type"], self.scope["http_version"])
            case None, AppState.REQUEST, False:
                self.app_state = AppState.CLOSED
                await self._send_error_response(500)
                await self.send(StreamClosed(stream_id=self.stream_id))
            case None, _, _:
                self.app_state = AppState.CLOSED
                await self.send(StreamClosed(stream_id=self.stream_id))
            case _, _, True:
                raise ClientDisconnectedError()
            case _, _, _:
                original_state = self.app_state
                self.app_state = AppState.CLOSED
                raise UnexpectedMessageError(original_state, message["type"])

    async def _send_error_response(self, status_code: int) -> None:
        self.response = {"type": "http.response.start", "status": status_code, "headers": []}
        await self.send(
            Response(
                stream_id=self.stream_id,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=status_code,
            )
        )
        await self._send_closed()

    async def _send_closed(self) -> None:
        await self.send(EndBody(stream_id=self.stream_id))
        await self.config.log.access(self.scope, self.response, time() - self.start_time)
        # The app can be waiting for disconnect before it returns and closes the stream.
        self._response_complete = True
        if self.app_put is not None:
            await self.app_put({"type": "http.disconnect"})
