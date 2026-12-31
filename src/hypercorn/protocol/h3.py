from __future__ import annotations

from collections.abc import Awaitable, Callable

from aioquic.h3.connection import ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived, StopReceived
from aioquic.h3.exceptions import InvalidConnectionStateError, InvalidStreamStateError
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import QuicEvent

from .events import (
    Body,
    Data,
    EndBody,
    EndData,
    Event as StreamEvent,
    InformationalResponse,
    Request,
    Response,
    StreamClosed,
    Trailers,
)
from .http_stream import HTTPStream
from .ws_stream import WSStream
from ..config import Config
from ..typing import AppWrapper, ConnectionState, TaskGroup, WorkerContext
from ..utils import filter_pseudo_headers


class H3Protocol:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        state: ConnectionState,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        quic: QuicConnection,
        send: Callable[[], Awaitable[None]],
    ) -> None:
        self.app = app
        self.client = client
        self.config = config
        self.context = context
        self.connection = H3Connection(quic)
        self.send = send
        self.server = server
        self.streams: dict[int, HTTPStream | WSStream] = {}
        self.task_group = task_group
        self.state = state

    async def handle(self, quic_event: QuicEvent) -> None:
        for event in self.connection.handle_event(quic_event):
            match event:
                case DataReceived():
                    if event.stream_id in self.streams:  # Not present if response already sent
                        await self.streams[event.stream_id].handle(
                            Body(stream_id=event.stream_id, data=event.data)
                        )
                    if event.stream_ended:
                        await self._end_body(event.stream_id)
                case HeadersReceived():
                    # Request trailers are not supported by ASGI, so are ignored
                    if not event.is_trailers and not self.context.terminated.is_set():
                        await self._create_stream(event)
                    if event.stream_ended:
                        await self._end_body(event.stream_id)
                case StopReceived():
                    await self._close_stream(event.stream_id)
                    await self.send()

    async def stream_send(self, event: StreamEvent) -> None:
        try:
            match event:
                case Body() | Data():
                    self.connection.send_data(event.stream_id, event.data, False)
                    await self.send()
                case EndBody() | EndData():
                    self.connection.send_data(event.stream_id, b"", True)
                    await self.send()
                case InformationalResponse() | Response():
                    self.connection.send_headers(
                        event.stream_id,
                        [(b":status", b"%d" % event.status_code)]
                        + event.headers
                        + self.config.response_headers("h3"),
                    )
                    await self.send()
                case StreamClosed():
                    await self._close_stream(event.stream_id)
                    idle = len(self.streams) == 0 or all(
                        stream.idle for stream in self.streams.values()
                    )
                    if idle and self.context.terminated.is_set():
                        self.connection.send_goaway()
                    await self.send()
                case Trailers():
                    self.connection.send_headers(event.stream_id, event.headers)
                    await self.send()
        except (InvalidConnectionStateError, InvalidStreamStateError):
            # Stream or connection has closed ahead of the last emitted
            # event, not a problem.
            return

    async def _end_body(self, stream_id: int) -> None:
        if stream_id in self.streams:  # Not present if response already sent
            await self.streams[stream_id].handle(EndBody(stream_id=stream_id))

    async def _create_stream(self, request: HeadersReceived) -> None:
        raw_path: bytes | None = None
        protocol: bytes | None = None
        for name, value in request.headers:
            if name == b":method":
                method = value.upper()
            elif name == b":path":
                raw_path = value
            elif name == b":protocol":
                protocol = value

        if method == b"CONNECT" and (raw_path is None or protocol != b"websocket"):
            # Must be ordinary connect or non-websocket
            self.connection.send_headers(
                request.stream_id,
                [
                    (b":status", b"501"),
                    (b"content-length", b"0"),
                    *self.config.response_headers("h3"),
                ],
                end_stream=True,
            )
            await self.send()
            return
        elif raw_path is None:
            # Malformed request, aioquic does not require a path
            self.connection.terminate_request(
                request.stream_id, error_code=ErrorCode.H3_MESSAGE_ERROR
            )
            await self.send()
            return
        elif method == b"CONNECT":
            self.streams[request.stream_id] = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                True,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
            )
        else:
            self.streams[request.stream_id] = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                True,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
            )

        await self.streams[request.stream_id].handle(
            Request(
                stream_id=request.stream_id,
                headers=filter_pseudo_headers(request.headers),
                http_version="3",
                method=method.decode("latin-1"),
                raw_path=raw_path,
                state=self.state,
            )
        )
        await self.context.mark_request()

    async def close(self) -> None:
        for stream_id in list(self.streams):
            await self._close_stream(stream_id)
        await self.send()

    async def _close_stream(self, stream_id: int) -> None:
        stream = self.streams.pop(stream_id, None)
        self.connection.terminate_request(stream_id)
        if stream is not None:
            await stream.handle(StreamClosed(stream_id=stream_id))
