from __future__ import annotations

from collections.abc import Awaitable, Callable
from itertools import chain
from typing import cast

import h11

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
)
from .http_stream import HTTPStream
from .ws_stream import WSStream
from ..config import Config
from ..events import Closed, Event, RawData, ResponseDeadline, Updated
from ..typing import AppWrapper, ConnectionState, H11SendableEvent, TaskGroup, WorkerContext
from ..utils import split_list_header, UnexpectedEventError

STREAM_ID = 1


class H2CProtocolRequiredError(Exception):
    def __init__(self, data: bytes, eof: bool, request: h11.Request) -> None:
        settings = b""
        headers = [(b":method", request.method), (b":path", request.target)]
        for name, value in request.headers:
            if name.lower() == b"http2-settings":
                settings = value
            elif name.lower() == b"host":
                headers.append((b":authority", value))
            headers.append((name, value))

        self.data = data
        self.eof = eof
        self.headers = headers
        self.settings = settings


class H2ProtocolAssumedError(Exception):
    def __init__(self, data: bytes, eof: bool) -> None:
        self.data = data
        self.eof = eof


class H11WSConnection:
    # This class matches the h11 interface, and either passes data
    # through without altering it (for Data, EndData) or sends h11
    # events (Response, Body, EndBody).
    our_state = h11.MUST_CLOSE  # Prevents recycling the connection
    they_are_waiting_for_100_continue = False
    their_state = h11.MUST_CLOSE
    trailing_data = (b"", False)

    def __init__(self, h11_connection: h11.Connection) -> None:
        self.buffer = bytearray(h11_connection.trailing_data[0])
        self.eof = h11_connection.trailing_data[1]
        self.h11_connection = h11_connection

    def receive_data(self, data: bytes) -> None:
        if data == b"":
            self.eof = True
        else:
            self.buffer.extend(data)

    def next_event(self) -> h11.ConnectionClosed | Data | type[h11.NEED_DATA]:
        if self.eof:
            return h11.ConnectionClosed()
        elif self.buffer:
            event = Data(stream_id=STREAM_ID, data=bytes(self.buffer))
            self.buffer = bytearray()
            return event
        else:
            return h11.NEED_DATA

    def send(self, event: H11SendableEvent) -> bytes:
        return self.h11_connection.send(event)

    def start_next_cycle(self) -> None:
        pass


class H11Protocol:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        connection_state: ConnectionState,
        ssl: bool,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        send: Callable[[Event], Awaitable[None]],
    ) -> None:
        self.app = app
        self.can_read = context.event_class()
        self.client = client
        self.config = config
        self.connection: h11.Connection | H11WSConnection = h11.Connection(
            h11.SERVER, max_incomplete_event_size=self.config.h11_max_incomplete_size
        )
        self.context = context
        self.keep_alive_requests = 0
        self.send = send
        self.server = server
        self.ssl = ssl
        self.stream: HTTPStream | WSStream | None = None
        self.task_group = task_group
        self.connection_state = connection_state

    async def initiate(self) -> None:
        pass

    async def handle(self, event: Event) -> None:
        match event:
            case RawData():
                self.connection.receive_data(event.data)
                await self._handle_events()
            case Closed():
                if isinstance(self.stream, HTTPStream):
                    await self._update_response_deadline()
                if self.stream is not None:
                    await self._close_stream()

    async def stream_send(self, event: StreamEvent) -> None:
        match event:
            case Body():
                await self._send_h11_event(h11.Data(data=event.data))
            case Data():
                await self.send(RawData(data=event.data))
            case EndBody():
                await self._send_h11_event(h11.EndOfMessage())
            case EndData():
                pass
            case InformationalResponse():
                pass  # Ignore for HTTP/1
            case Response():
                if event.status_code >= 200:
                    headers = list(chain(event.headers, self.config.response_headers("h11")))
                    if self.keep_alive_requests >= self.config.keep_alive_max_requests:
                        headers.append((b"connection", b"close"))
                    await self._send_h11_event(
                        h11.Response(
                            headers=headers,
                            status_code=event.status_code,
                        )
                    )
                else:
                    await self._send_h11_event(
                        h11.InformationalResponse(
                            headers=list(chain(event.headers, self.config.response_headers("h11"))),
                            status_code=event.status_code,
                        )
                    )
            case StreamClosed():
                await self._close_stream()
                await self._maybe_recycle()

    async def _handle_events(self) -> None:
        while True:
            if self.connection.they_are_waiting_for_100_continue:
                await self._send_h11_event(
                    h11.InformationalResponse(
                        status_code=100, headers=self.config.response_headers("h11")
                    )
                )

            try:
                event = self.connection.next_event()
            except h11.RemoteProtocolError as error:
                if self.connection.our_state in {h11.IDLE, h11.SEND_RESPONSE}:
                    await self._send_error_response(error.error_status_hint)
                await self.send(Closed())
                break
            else:
                match event, self.stream:
                    case h11.ConnectionClosed(), WSStream():
                        await self._close_stream()
                    case h11.ConnectionClosed(), HTTPStream():
                        await self._update_response_deadline()
                        break
                    case h11.ConnectionClosed() | h11.NEED_DATA(), _:
                        break
                    case h11.Data(), HTTPStream():
                        await self.stream.handle(Body(stream_id=STREAM_ID, data=event.data))
                    case h11.Data(), None:
                        pass
                    case Data(), WSStream():
                        await self.stream.handle(event)
                    case Data(), None:
                        pass
                    case h11.EndOfMessage(), HTTPStream() | WSStream():
                        await self.stream.handle(EndBody(stream_id=STREAM_ID))
                        await self._maybe_recycle()
                    case h11.EndOfMessage(), None:
                        await self._maybe_recycle()
                    case h11.PAUSED(), _:
                        await self.can_read.clear()
                        await self.can_read.wait()
                    case h11.Request(), None:
                        await self.send(Updated(idle=False))
                        await self._check_protocol(event)
                        await self._create_stream(event)
                    case _, _:
                        raise UnexpectedEventError(str(type(self.stream)), str(type(event)))

    async def _create_stream(self, request: h11.Request) -> None:
        upgrade_value = ""
        connection_tokens: set[bytes] = set()
        for name, value in request.headers:
            sanitised_name = name.decode("latin1").strip().lower()
            if sanitised_name == "upgrade":
                upgrade_value = value.decode("latin1").strip()
            elif sanitised_name == "connection":
                connection_tokens |= {token.lower() for token in split_list_header(value)}

        if (
            b"upgrade" in connection_tokens
            and upgrade_value.lower() == "websocket"
            and request.method.decode("latin1").upper() == "GET"
        ):
            self.stream = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                STREAM_ID,
            )
            self.connection = H11WSConnection(cast(h11.Connection, self.connection))
        else:
            self.stream = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                STREAM_ID,
            )

        if self.config.h11_pass_raw_headers:
            headers = request.headers.raw_items()
        else:
            headers = list(request.headers)

        await self.stream.handle(
            Request(
                stream_id=STREAM_ID,
                headers=headers,
                http_version=request.http_version.decode(),
                method=request.method.decode("ascii").upper(),
                raw_path=request.target,
                state=self.connection_state,
            )
        )
        self.keep_alive_requests += 1
        await self.context.mark_request()

    async def _update_response_deadline(self) -> None:
        """Allow the peer to keep reading after EOF while the response makes progress."""
        timeout = self.config.h11_half_close_timeout
        if timeout is not None:
            deadline = (
                self.context.time() + timeout
                if self.connection.our_state is h11.SEND_BODY
                else None
            )
            await self.send(ResponseDeadline(deadline))

    async def _send_h11_event(self, event: H11SendableEvent) -> None:
        try:
            data = self.connection.send(event)
        except h11.LocalProtocolError:
            if self.connection.their_state != h11.ERROR:
                raise
        else:
            await self.send(RawData(data=data))
            if (
                self.config.h11_half_close_timeout is not None
                and self.connection.their_state is h11.CLOSED
            ):
                await self._update_response_deadline()

    async def _send_error_response(self, status_code: int) -> None:
        await self._send_h11_event(
            h11.Response(
                status_code=status_code,
                headers=list(
                    chain(
                        [(b"content-length", b"0"), (b"connection", b"close")],
                        self.config.response_headers("h11"),
                    )
                ),
            )
        )
        await self._send_h11_event(h11.EndOfMessage())

    async def _maybe_recycle(self) -> None:
        if self.context.terminated.is_set():
            await self.can_read.set()
            await self.send(Closed())
        elif self.connection.our_state is h11.DONE and self.connection.their_state is h11.DONE:
            try:
                self.connection.start_next_cycle()
            except h11.LocalProtocolError:
                await self.send(Closed())
            else:
                self.response = None
                self.scope = None
                await self.can_read.set()
                await self.send(Updated(idle=True))
        elif (
            self.connection.our_state is h11.MUST_CLOSE
            and self.connection.their_state is h11.MUST_CLOSE
        ):
            await self.can_read.set()
            await self.send(Closed())

    async def _close_stream(self) -> None:
        if self.stream is not None:
            await self.stream.handle(StreamClosed(stream_id=STREAM_ID))
            self.stream = None

    async def _check_protocol(self, event: h11.Request) -> None:
        upgrade_value = ""
        has_body = False
        connection_tokens: set[bytes] = set()
        settings_headers = 0
        for name, value in event.headers:
            sanitised_name = name.decode("latin1").strip().lower()
            if sanitised_name == "upgrade":
                upgrade_value = value.decode("latin1").strip()
            elif sanitised_name in {"content-length", "transfer-encoding"}:
                has_body = True
            elif sanitised_name == "connection":
                connection_tokens |= {token.lower() for token in split_list_header(value)}
            elif sanitised_name == "http2-settings":
                settings_headers += 1

        # h2c Upgrade requests with a body are a pain as the body must
        # be fully received in HTTP/1.1 before the upgrade response
        # and HTTP/2 takes over, so Hypercorn ignores the upgrade and
        # responds in HTTP/1.1. Use a preflight OPTIONS request to
        # initiate the upgrade if really required (or just use h2).
        if (
            upgrade_value.lower() == "h2c"
            and not has_body
            and settings_headers == 1
            and {b"upgrade", b"http2-settings"} <= connection_tokens
        ):
            await self._send_h11_event(
                h11.InformationalResponse(
                    status_code=101,
                    headers=self.config.response_headers("h11")
                    + [(b"connection", b"upgrade"), (b"upgrade", b"h2c")],
                )
            )
            data, eof = self.connection.trailing_data
            raise H2CProtocolRequiredError(data, eof, event)
        elif event.method == b"PRI" and event.target == b"*" and event.http_version == b"2.0":
            data, eof = self.connection.trailing_data
            raise H2ProtocolAssumedError(b"PRI * HTTP/2.0\r\n\r\n" + data, eof)
