from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aioquic.h3.exceptions import InvalidConnectionStateError, InvalidStreamStateError

from hypercorn.config import Config
from hypercorn.protocol.events import Body, EndBody, Response, StreamClosed, Trailers
from hypercorn.protocol.h3 import H3Protocol
from hypercorn.typing import ConnectionState


def _protocol() -> tuple[H3Protocol, MagicMock]:
    protocol = H3Protocol(
        AsyncMock(),
        Config(),
        MagicMock(),
        MagicMock(),
        ConnectionState({}),
        None,
        None,
        MagicMock(),
        AsyncMock(),
    )
    connection = MagicMock()
    protocol.connection = connection
    return protocol, connection


@pytest.mark.asyncio
async def test_stream_send_ignores_closed_or_reset_stream() -> None:
    protocol, connection = _protocol()
    await protocol.stream_send(EndBody(stream_id=0))
    await protocol.stream_send(Body(stream_id=0, data=b"x"))
    await protocol.stream_send(Response(stream_id=0, headers=[], status_code=200))
    await protocol.stream_send(Trailers(stream_id=0, headers=[]))
    connection.send_data.assert_not_called()
    connection.send_headers.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        InvalidStreamStateError("Cannot send on a stream which is not open"),
        InvalidConnectionStateError("Cannot send once the connection is closing"),
    ],
)
async def test_stream_send_ignores_aioquic_state_errors(error: Exception) -> None:
    protocol, connection = _protocol()
    stream = MagicMock()
    stream.handle = AsyncMock()
    protocol.streams[0] = stream
    connection.send_data.side_effect = error
    connection.send_headers.side_effect = error
    await protocol.stream_send(EndBody(stream_id=0))
    await protocol.stream_send(Response(stream_id=0, headers=[], status_code=200))
    await protocol.stream_send(StreamClosed(stream_id=0))
    assert 0 not in protocol.streams
    stream.handle.assert_awaited_once_with(StreamClosed(stream_id=0))


@pytest.mark.asyncio
async def test_stream_closed_still_flushes_when_send_goaway_raises() -> None:
    protocol, connection = _protocol()
    stream = MagicMock()
    stream.handle = AsyncMock()
    protocol.streams[0] = stream
    connection.send_goaway.side_effect = InvalidConnectionStateError(
        "Cannot send GOAWAY once the control stream was stopped"
    )
    await protocol.stream_send(StreamClosed(stream_id=0))
    assert 0 not in protocol.streams
    stream.handle.assert_awaited_once_with(StreamClosed(stream_id=0))
    protocol.send.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_stream_closed_on_unknown_stream_terminates_and_flushes() -> None:
    protocol, connection = _protocol()
    await protocol.stream_send(StreamClosed(stream_id=4))
    connection.terminate_request.assert_called_once_with(4)
    protocol.send.assert_awaited_once()  # type: ignore[attr-defined]
