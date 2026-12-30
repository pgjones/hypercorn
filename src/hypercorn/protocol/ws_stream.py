from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from enum import auto, Enum
from io import BytesIO, StringIO
from time import time
from typing import cast
from urllib.parse import unquote

from wsproto.connection import Connection, ConnectionState, ConnectionType
from wsproto.events import (
    BytesMessage,
    CloseConnection,
    Event as WSProtoEvent,
    Message,
    Ping,
    TextMessage,
)
from wsproto.extensions import Extension, PerMessageDeflate
from wsproto.frame_protocol import CloseReason
from wsproto.handshake import server_extensions_handshake, WEBSOCKET_VERSION
from wsproto.utilities import generate_accept_token, LocalProtocolError

from .events import Body, Data, EndBody, EndData, Event, Request, Response, StreamClosed
from ..config import Config
from ..typing import (
    AppWrapper,
    ASGIReceiveEvent,
    ASGISendEvent,
    TaskGroup,
    WebsocketAcceptEvent,
    WebsocketCloseEvent,
    WebsocketReceiveEvent,
    WebsocketResponseBodyEvent,
    WebsocketResponseStartEvent,
    WebsocketScope,
    WebsocketSendEvent,
    WorkerContext,
)
from ..utils import (
    build_and_validate_headers,
    ClientDisconnectedError,
    split_list_header,
    suppress_body,
    UnexpectedEventError,
    UnexpectedMessageError,
    valid_server_name,
)


class AppState(Enum):
    OPEN = auto()
    HANDSHAKE = auto()
    CONNECTED = auto()
    RESPONSE = auto()
    CLOSED = auto()


class FrameTooLargeError(Exception):
    pass


class Handshake:
    def __init__(
        self,
        headers: list[tuple[bytes, bytes]],
        http_version: str,
        *,
        enable_per_message_deflate: bool,
    ) -> None:
        self.accepted = False
        self.http_version = http_version
        self.connection_tokens: list[bytes] = []
        self.enable_per_message_deflate = enable_per_message_deflate
        self.extensions: list[str] = []
        self.key: bytes | None = None
        self.subprotocols: list[str] = []
        self.upgrade: bytes | None = None
        self.version: bytes | None = None
        for name, value in headers:
            name = name.lower()
            if name == b"connection":
                self.connection_tokens.extend(split_list_header(value))
            elif name == b"sec-websocket-extensions":
                self.extensions.extend(
                    extension.decode("latin-1") for extension in split_list_header(value)
                )
            elif name == b"sec-websocket-key":
                self.key = value
            elif name == b"sec-websocket-protocol":
                self.subprotocols.extend(
                    extension.decode("latin-1") for extension in split_list_header(value)
                )
            elif name == b"sec-websocket-version":
                self.version = value
            elif name == b"upgrade":
                self.upgrade = value

    def is_valid(self) -> bool:
        if self.http_version < "1.1":
            return False
        elif self.http_version == "1.1":
            if self.key is None:
                return False
            if not any(token.lower() == b"upgrade" for token in self.connection_tokens):
                return False
            if self.upgrade.lower() != b"websocket":
                return False

        if self.version != WEBSOCKET_VERSION:
            return False
        return True

    def accept(
        self,
        subprotocol: str | None,
        additional_headers: Iterable[tuple[bytes, bytes]],
    ) -> tuple[int, list[tuple[bytes, bytes]], Connection]:
        headers = []
        if subprotocol is not None:
            if subprotocol not in self.subprotocols:
                raise Exception("Invalid Subprotocol")
            else:
                headers.append((b"sec-websocket-protocol", subprotocol.encode()))

        extensions: list[Extension] = []
        if self.enable_per_message_deflate:
            extensions.append(PerMessageDeflate())
        accepts = None
        if len(self.extensions) > 0:
            accepts = server_extensions_handshake(self.extensions, extensions)

        if accepts:
            headers.append((b"sec-websocket-extensions", accepts))

        if self.key is not None:
            headers.append((b"sec-websocket-accept", generate_accept_token(self.key)))

        status_code = 200
        if self.http_version == "1.1":
            headers.extend([(b"upgrade", b"WebSocket"), (b"connection", b"Upgrade")])
            status_code = 101

        for name, value in additional_headers:
            if b"sec-websocket-protocol" == name or name.startswith(b":"):
                raise Exception(f"Invalid additional header, {name.decode()}")

            headers.append((name, value))

        self.accepted = True
        return status_code, headers, Connection(ConnectionType.SERVER, extensions)


class WebsocketBuffer:
    def __init__(self, max_length: int) -> None:
        self.value: BytesIO | StringIO | None = None
        self.length = 0
        self.max_length = max_length

    def extend(self, event: Message) -> None:
        if self.value is None:
            if isinstance(event, TextMessage):
                self.value = StringIO()
            else:
                self.value = BytesIO()
        self.length += self.value.write(event.data)
        if self.length > self.max_length:
            raise FrameTooLargeError()

    def clear(self) -> None:
        self.value = None
        self.length = 0

    def to_message(self) -> WebsocketReceiveEvent:
        return {
            "type": "websocket.receive",
            "bytes": self.value.getvalue() if isinstance(self.value, BytesIO) else None,
            "text": self.value.getvalue() if isinstance(self.value, StringIO) else None,
        }


class WSStream:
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
        self.app_state = AppState.OPEN
        self.buffer = WebsocketBuffer(config.websocket_max_message_size)
        self.client = client
        self.closed = False
        self.config = config
        self.context = context
        self.task_group = task_group
        self.response: WebsocketResponseStartEvent
        self.scope: WebsocketScope
        self.send = send
        # RFC 8441 for HTTP/2 says use http or https, ASGI says ws or wss
        self.scheme = "wss" if ssl else "ws"
        self.server = server
        self.start_time: float
        self.stream_id = stream_id

        self.connection: Connection | None = None
        self.handshake: Handshake

    @property
    def idle(self) -> bool:
        return self.app_state == AppState.CLOSED

    async def handle(self, event: Event) -> None:
        match event, self.app_state:
            case Body() | Data(), AppState.CONNECTED:
                self.connection.receive_data(event.data)
                await self._handle_events()
            case Body() | Data(), AppState.CLOSED:
                if (
                    self.connection is not None
                    and self.connection.state == ConnectionState.LOCAL_CLOSING
                ):
                    self.connection.receive_data(event.data)
                    await self._handle_events()
            case Body() | Data(), AppState.HANDSHAKE:
                self.app_state = AppState.CLOSED
                await self._send_error_response(400)
            case Request(), AppState.OPEN:
                self.start_time = time()
                self.handshake = Handshake(
                    event.headers,
                    event.http_version,
                    enable_per_message_deflate=self.config.websocket_enable_per_message_deflate,
                )
                path, _, query_string = event.raw_path.partition(b"?")
                self.scope = {
                    "type": "websocket",
                    "asgi": {"spec_version": "2.5", "version": "3.0"},
                    "scheme": self.scheme,
                    "http_version": event.http_version,
                    "path": unquote(path.decode("latin-1")),
                    "raw_path": path,
                    "query_string": query_string,
                    "root_path": self.config.root_path,
                    "headers": event.headers,
                    "client": self.client,
                    "server": self.server,
                    "state": event.state.copy(),  # type: ignore[typeddict-item]
                    "subprotocols": self.handshake.subprotocols,
                    "extensions": {"websocket.http.response": {}},
                }

                if not valid_server_name(self.config, event.headers):
                    self.app_state = AppState.CLOSED
                    await self._send_error_response(404)
                    await self.send(StreamClosed(stream_id=self.stream_id))
                elif not self.handshake.is_valid():
                    self.app_state = AppState.CLOSED
                    await self._send_error_response(400)
                    await self.send(StreamClosed(stream_id=self.stream_id))
                else:
                    self.app_state = AppState.HANDSHAKE
                    self.app_put = await self.task_group.spawn_app(
                        self.app, self.config, self.scope, self.app_send
                    )
                    await self.app_put({"type": "websocket.connect"})
            case StreamClosed(), AppState.OPEN | AppState.CLOSED:
                self.app_state = AppState.CLOSED
                self.closed = True
            case StreamClosed(), AppState.CONNECTED | AppState.HANDSHAKE | AppState.RESPONSE:
                self.app_state = AppState.CLOSED
                self.closed = True
                if self.connection is None or self.connection.state != ConnectionState.CLOSED:
                    await self.app_put(
                        {
                            "type": "websocket.disconnect",
                            "code": CloseReason.ABNORMAL_CLOSURE.value,
                            "reason": None,
                        }
                    )
                await self.config.log.access(self.scope, None, time() - self.start_time)
            case _, _:
                original_state = self.app_state
                self.app_state = AppState.CLOSED
                raise UnexpectedEventError(str(original_state), str(type(event)))

    async def app_send(self, message: ASGISendEvent | None) -> None:
        match message, self.app_state, self.closed:
            case {"type": "websocket.accept"}, AppState.HANDSHAKE, False:
                message = cast(WebsocketAcceptEvent, message)
                self.app_state = AppState.CONNECTED
                await self._accept(message)
            case {"type": "websocket.close"}, AppState.HANDSHAKE, False:
                self.app_state = AppState.CLOSED
                await self._send_error_response(403)
                await self.app_put({"type": "websocket.disconnect", "code": 1005, "reason": None})
            case {"type": "websocket.close"}, AppState.CONNECTED, False:
                message = cast(WebsocketCloseEvent, message)
                self.app_state = AppState.CLOSED
                code = int(message.get("code", CloseReason.NORMAL_CLOSURE))
                reason = message.get("reason")
                await self._send_wsproto_event(CloseConnection(code=code, reason=reason))
                await self.send(EndData(stream_id=self.stream_id))
                await self.app_put({"type": "websocket.disconnect", "code": code, "reason": reason})
            case {"type": "websocket.http.response.body"}, AppState.RESPONSE, False:
                message = cast(WebsocketResponseBodyEvent, message)
                if (
                    not suppress_body("GET", int(self.response["status"]))
                    and message.get("body", b"") != b""
                ):
                    await self.send(
                        Body(
                            stream_id=self.stream_id,
                            data=bytes(message.get("body", b"")),
                        )
                    )
                if not message.get("more_body", False) and not self.closed:
                    self.app_state = AppState.CLOSED
                    await self._send_closed()
                    await self.app_put(
                        {"type": "websocket.disconnect", "code": 1005, "reason": None}
                    )
            case {"type": "websocket.http.response.start"}, AppState.HANDSHAKE, False:
                message = cast(WebsocketResponseStartEvent, message)
                self.app_state = AppState.RESPONSE
                self.response = message
                headers = build_and_validate_headers(self.response.get("headers", []))
                await self.send(
                    Response(
                        stream_id=self.stream_id,
                        headers=headers,
                        status_code=int(self.response["status"]),
                    )
                )
            case {"type": "websocket.send"}, AppState.CONNECTED, False:
                message = cast(WebsocketSendEvent, message)
                if message.get("bytes") is not None:
                    event = BytesMessage(data=bytes(message["bytes"]))
                elif not isinstance(message["text"], str):
                    raise TypeError(f"{message['text']} should be a str")
                else:
                    event = TextMessage(data=message["text"])
                await self._send_wsproto_event(event)
            case None, AppState.HANDSHAKE, False:
                self.app_state = AppState.CLOSED
                await self._send_error_response(500)
                await self.send(StreamClosed(stream_id=self.stream_id))
            case None, AppState.CONNECTED, False:
                self.app_state = AppState.CLOSED
                await self._send_wsproto_event(CloseConnection(code=CloseReason.INTERNAL_ERROR))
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

    async def _handle_events(self) -> None:
        for event in self.connection.events():
            match event:
                case CloseConnection():
                    notify_app = self.app_state != AppState.CLOSED
                    self.app_state = AppState.CLOSED
                    self.closed = True
                    if self.connection.state == ConnectionState.REMOTE_CLOSING:
                        await self._send_wsproto_event(event.response())
                    elif self.connection.state == ConnectionState.OPEN:  # wsproto ParseFailed
                        await self._send_wsproto_event(CloseConnection(code=event.code))
                    if notify_app:
                        await self.app_put(
                            {
                                "type": "websocket.disconnect",
                                "code": event.code,
                                "reason": event.reason,
                            }
                        )
                    await self.send(StreamClosed(stream_id=self.stream_id))
                case Message() if self.app_state == AppState.CONNECTED:
                    try:
                        self.buffer.extend(event)
                    except FrameTooLargeError:
                        self.buffer.clear()
                        await self._send_wsproto_event(
                            CloseConnection(code=CloseReason.MESSAGE_TOO_BIG)
                        )
                        await self.send(StreamClosed(stream_id=self.stream_id))
                        break
                    if event.message_finished:
                        await self.app_put(self.buffer.to_message())
                        self.buffer.clear()
                case Ping() if self.app_state == AppState.CONNECTED:
                    await self._send_wsproto_event(event.response())

    async def _send_error_response(self, status_code: int) -> None:
        self.response = {
            "type": "websocket.http.response.start",
            "status": status_code,
            "headers": [],
        }
        await self.send(
            Response(
                stream_id=self.stream_id,
                status_code=status_code,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
            )
        )
        await self._send_closed()

    async def _send_closed(self) -> None:
        await self.send(EndBody(stream_id=self.stream_id))
        await self.config.log.access(self.scope, self.response, time() - self.start_time)

    async def _send_wsproto_event(self, event: WSProtoEvent) -> None:
        try:
            data = self.connection.send(event)
        except LocalProtocolError:
            pass
        else:
            await self.send(Data(stream_id=self.stream_id, data=data))

    async def _accept(self, message: WebsocketAcceptEvent) -> None:
        status_code, headers, self.connection = self.handshake.accept(
            message.get("subprotocol"), message.get("headers", [])
        )
        await self.send(
            Response(stream_id=self.stream_id, status_code=status_code, headers=headers)
        )
        await self.config.log.access(
            self.scope, {"status": status_code, "headers": []}, time() - self.start_time
        )
        if self.config.websocket_ping_interval is not None:
            self.task_group.spawn(self._send_pings)

    async def _send_pings(self) -> None:
        while not self.closed:
            await self._send_wsproto_event(Ping())
            await self.context.sleep(self.config.websocket_ping_interval)
