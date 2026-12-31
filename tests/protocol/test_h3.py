from __future__ import annotations

import ssl
from pathlib import Path
from unittest.mock import AsyncMock, call, Mock

import pytest
from aioquic.h3.connection import ErrorCode, H3_ALPN, H3Connection
from aioquic.h3.events import H3Event, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import QuicEvent, StreamReset

from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.protocol.events import Response
from hypercorn.protocol.h3 import H3Protocol
from hypercorn.typing import ConnectionState

ASSETS = Path(__file__).parent.parent / "assets"
CLIENT_ADDRESS = ("127.0.0.1", 50000)
SERVER_ADDRESS = ("127.0.0.1", 4433)
CONNECT_HEADERS = [(b":method", b"CONNECT"), (b":authority", b"hypercorn")]
POST_HEADERS = [
    (b":method", b"POST"),
    (b":scheme", b"https"),
    (b":authority", b"hypercorn"),
    (b":path", b"/"),
]


class Connection:
    """A client connected in memory to a H3Protocol."""

    def __init__(self) -> None:
        self.now = 0.0
        self.client_quic = QuicConnection(
            configuration=QuicConfiguration(
                alpn_protocols=H3_ALPN, is_client=True, verify_mode=ssl.CERT_NONE
            )
        )
        self.client_quic.connect(SERVER_ADDRESS, now=self.now)
        server_config = QuicConfiguration(alpn_protocols=H3_ALPN, is_client=False)
        server_config.load_cert_chain(ASSETS / "cert.pem", ASSETS / "key.pem")
        self.server_quic = QuicConnection(
            configuration=server_config,
            original_destination_connection_id=self.client_quic.original_destination_connection_id,
        )
        for _ in range(3):
            self._transfer()

        self.app_put = AsyncMock()
        self.task_group = Mock(spawn_app=AsyncMock(return_value=self.app_put))
        self.client = H3Connection(self.client_quic)
        self.server = H3Protocol(
            Mock(),
            Config(),
            WorkerContext(None),
            self.task_group,
            ConnectionState({}),
            CLIENT_ADDRESS,
            SERVER_ADDRESS,
            self.server_quic,
            AsyncMock(),
        )

    def _transfer(self) -> None:
        self.now += 0.1
        for data, _ in self.client_quic.datagrams_to_send(now=self.now):
            self.server_quic.receive_datagram(data, CLIENT_ADDRESS, now=self.now)
        for data, _ in self.server_quic.datagrams_to_send(now=self.now):
            self.client_quic.receive_datagram(data, SERVER_ADDRESS, now=self.now)

    async def exchange(self) -> tuple[list[QuicEvent], list[H3Event]]:
        self._transfer()
        while (event := self.server_quic.next_event()) is not None:
            await self.server.handle(event)
        self._transfer()
        quic_events: list[QuicEvent] = []
        h3_events: list[H3Event] = []
        while (event := self.client_quic.next_event()) is not None:
            quic_events.append(event)
            h3_events.extend(self.client.handle_event(event))
        return quic_events, h3_events


@pytest.mark.asyncio
async def test_request_trailers() -> None:
    connection = Connection()
    connection.client.send_headers(0, POST_HEADERS)
    connection.client.send_data(0, b"body", end_stream=False)
    connection.client.send_headers(0, [(b"x-trailer", b"value")], end_stream=True)
    await connection.exchange()

    connection.task_group.spawn_app.assert_awaited_once()
    assert connection.app_put.call_args_list == [
        call({"type": "http.request", "body": b"body", "more_body": True}),
        call({"type": "http.request", "body": b"", "more_body": False}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, b"body"])
async def test_ordinary_connect(body: bytes | None) -> None:
    connection = Connection()
    connection.client.send_headers(0, CONNECT_HEADERS, end_stream=body is None)
    if body is not None:
        connection.client.send_data(0, body, end_stream=True)
    _, events = await connection.exchange()

    assert [
        dict(event.headers)[b":status"] for event in events if isinstance(event, HeadersReceived)
    ] == [b"501"]
    connection.task_group.spawn_app.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_server_name() -> None:
    connection = Connection()
    connection.server.config.server_names = ["other"]
    connection.client.send_headers(0, POST_HEADERS)
    connection.client.send_data(0, b"body", end_stream=True)
    await connection.exchange()

    assert connection.server.streams == {}
    connection.task_group.spawn_app.assert_not_called()


@pytest.mark.asyncio
async def test_missing_path() -> None:
    connection = Connection()
    connection.client.send_headers(
        0, [(b":method", b"GET"), (b":authority", b"hypercorn")], end_stream=True
    )
    events, _ = await connection.exchange()

    assert [event.error_code for event in events if isinstance(event, StreamReset)] == [
        ErrorCode.H3_MESSAGE_ERROR
    ]
    connection.task_group.spawn_app.assert_not_called()


@pytest.mark.asyncio
async def test_send_after_connection_close() -> None:
    connection = Connection()
    connection.client.send_headers(0, POST_HEADERS, end_stream=True)
    await connection.exchange()
    connection.server_quic.close()
    # The application is yet to be told, and so may still respond
    await connection.server.stream_send(Response(stream_id=0, headers=[], status_code=200))
