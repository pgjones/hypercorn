from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, Mock

import pytest
from h2.connection import H2Connection
from h2.errors import ErrorCodes
from h2.events import ConnectionTerminated, RemoteSettingsChanged, StreamReset
from h2.settings import SettingCodes

from hypercorn.asyncio.worker_context import EventWrapper, WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, RawData
from hypercorn.protocol.events import Body, EndBody, Response, StreamClosed
from hypercorn.protocol.h2 import (
    BUFFER_HIGH_WATER,
    BUFFER_LOW_WATER,
    BufferCompleteError,
    H2Protocol,
    StreamBuffer,
)
from hypercorn.typing import ConnectionState


@pytest.mark.asyncio
async def test_stream_buffer_push_and_pop() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream_buffer = StreamBuffer(EventWrapper)

    async def _push_over_limit() -> bool:
        await stream_buffer.push(b"a" * (BUFFER_HIGH_WATER + 1))
        return True

    task = event_loop.create_task(_push_over_limit())
    await asyncio.sleep(0)  # Allow the push to run
    assert not task.done()  # Blocked as over high water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 4)
    await asyncio.sleep(0)
    assert not task.done()  # Blocked as over low water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 2)
    assert (await task) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("first_pop", [0, BUFFER_HIGH_WATER // 4, BUFFER_LOW_WATER - 1])
async def test_stream_buffer_push_blocks_until_below_low_water(first_pop: int) -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    task = asyncio.create_task(stream_buffer.push(b"a" * (BUFFER_HIGH_WATER + 1)))
    await asyncio.sleep(0)
    assert not task.done()  # Over high water

    await stream_buffer.pop(first_pop)
    await stream_buffer.pop(len(stream_buffer.buffer) - BUFFER_LOW_WATER)
    await asyncio.sleep(0)
    assert not task.done()  # Exactly at low water

    await stream_buffer.pop(1)
    await task  # Below low water


@pytest.mark.asyncio
async def test_stream_buffer_push_blocked_after_previous_drain() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)
    await stream_buffer.pop(10)  # Drained below low water with no producer waiting

    task = asyncio.create_task(stream_buffer.push(b"a" * (4 * BUFFER_HIGH_WATER)))
    await asyncio.sleep(0)
    assert not task.done()  # A stale resume signal must not bypass the high water mark
    await stream_buffer.pop(4 * BUFFER_HIGH_WATER)
    await task


@pytest.mark.asyncio
async def test_stream_buffer_drain() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)

    async def _drain() -> bool:
        await stream_buffer.drain()
        return True

    task = event_loop.create_task(_drain())
    assert not task.done()  # Blocked
    await stream_buffer.pop(20)
    assert (await task) is True


@pytest.mark.asyncio
async def test_stream_buffer_closed() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.close()
    await stream_buffer._is_empty.wait()
    await stream_buffer._paused.wait()
    assert True
    with pytest.raises(BufferCompleteError):
        await stream_buffer.push(b"a")


@pytest.mark.asyncio
async def test_stream_buffer_complete() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)
    assert not stream_buffer.complete
    stream_buffer.set_complete()
    assert not stream_buffer.complete
    await stream_buffer.pop(20)
    assert stream_buffer.complete


@pytest.mark.asyncio
async def test_protocol_handle_protocol_error() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    await protocol.handle(RawData(data=b"broken nonsense\r\n\r\n"))
    protocol.send.assert_awaited()  # type: ignore
    assert call(Closed()) in protocol.send.call_args_list  # type: ignore


@pytest.mark.asyncio
async def test_protocol_handle_ordinary_connect() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    client = H2Connection()
    client.initiate_connection()
    headers = [
        (":method", "CONNECT"),
        (":authority", "hypercorn"),
    ]
    client.send_headers(1, headers, end_stream=True)
    await protocol.handle(RawData(data=client.data_to_send()))
    protocol.send.assert_awaited()  # type: ignore
    events = client.receive_data(protocol.send.call_args_list[1].args[0].data)  # type: ignore
    assert isinstance(events[1], StreamReset)


@pytest.mark.asyncio
async def test_protocol_keep_alive_max_requests() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    protocol.config.keep_alive_max_requests = 1
    client = H2Connection()
    client.initiate_connection()
    headers = [
        (":method", "GET"),
        (":path", "/reqinfo"),
        (":authority", "hypercorn"),
        (":scheme", "https"),
    ]
    for stream_id in (1, 3):
        client.send_headers(stream_id, headers, end_stream=True)
    await protocol.handle(RawData(data=client.data_to_send()))
    protocol.send.assert_awaited()  # type: ignore
    events = client.receive_data(protocol.send.call_args_list[2].args[0].data)  # type: ignore
    assert isinstance(events[-1], RemoteSettingsChanged)
    await protocol.stream_send(StreamClosed(stream_id=1))
    await protocol.stream_send(StreamClosed(stream_id=3))
    assert protocol.send.call_args_list[-1] == call(Closed())  # type: ignore


@pytest.mark.asyncio
async def test_protocol_early_response() -> None:
    async with asyncio.TaskGroup() as task_group:
        protocol = H2Protocol(
            Mock(),
            Config(),
            WorkerContext(None),
            AsyncMock(),
            ConnectionState({}),
            False,
            None,
            None,
            AsyncMock(),
        )
        send_task = task_group.create_task(protocol.send_task())
        client = H2Connection()
        client.initiate_connection()
        stream_id = client.get_next_available_stream_id()
        headers = [
            (":method", "POST"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
            ("content-length", "5"),
        ]
        client.send_headers(stream_id, headers)
        await protocol.handle(RawData(data=client.data_to_send()))
        await protocol.stream_send(
            Response(stream_id=stream_id, status_code=400, headers=[(b"content-length", b"0")])
        )
        await protocol.stream_send(EndBody(stream_id=stream_id))
        await protocol.stream_send(StreamClosed(stream_id=stream_id))
        client.send_data(stream_id, b"Hello", end_stream=True)
        protocol.send.assert_awaited()  # type: ignore
        await protocol.handle(RawData(data=client.data_to_send()))
        protocol.send.assert_awaited()  # type: ignore
        send_task.cancel()


@pytest.mark.asyncio
async def test_protocol_stream_reset_wakes_pending_send_with_zero_window() -> None:
    async with asyncio.TaskGroup() as task_group:
        protocol = H2Protocol(
            Mock(),
            Config(),
            WorkerContext(None),
            AsyncMock(),
            ConnectionState({}),
            False,
            None,
            None,
            AsyncMock(),
        )
        send_task = task_group.create_task(protocol.send_task())
        client = H2Connection()
        client.initiate_connection()
        client.update_settings({2: 0, 4: 0})  # disable push, INITIAL_WINDOW_SIZE=0
        stream_id = client.get_next_available_stream_id()
        client.send_headers(
            stream_id,
            [
                (":method", "GET"),
                (":path", "/"),
                (":authority", "hypercorn"),
                (":scheme", "https"),
            ],
            end_stream=True,
        )
        await protocol.handle(RawData(data=client.data_to_send()))
        await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))

        push_task = asyncio.create_task(
            protocol.stream_send(Body(stream_id=stream_id, data=b"a" * (BUFFER_HIGH_WATER + 1)))
        )
        await asyncio.sleep(0)
        assert not push_task.done()
        assert stream_id in protocol.stream_buffers

        client.reset_stream(stream_id, 8)
        await protocol.handle(RawData(data=client.data_to_send()))
        await asyncio.wait_for(push_task, timeout=1)
        assert stream_id not in protocol.stream_buffers
        send_task.cancel()


@pytest.mark.asyncio
async def test_protocol_close_wakes_pending_send_and_frees_buffer() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    client = H2Connection()
    client.initiate_connection()
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    assert not drain_task.done()

    await protocol.handle(Closed())
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers


@pytest.mark.asyncio
async def test_protocol_close_frees_buffer_after_stream_already_popped() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    client = H2Connection()
    client.initiate_connection()
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    await protocol._close_stream(stream_id)
    assert stream_id not in protocol.streams
    assert stream_id in protocol.stream_buffers

    await protocol.handle(Closed())
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers


@pytest.mark.asyncio
async def test_protocol_stream_reset_wakes_pending_drain() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    client = H2Connection()
    client.initiate_connection()
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    assert not drain_task.done()

    client.reset_stream(stream_id, 8)
    await protocol.handle(RawData(data=client.data_to_send()))
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers


@pytest.mark.asyncio
async def test_protocol_max_concurrent_streams_refuses_excess_stream() -> None:
    sent: list[bytes] = []

    async def send(event: object) -> None:
        if isinstance(event, RawData):
            sent.append(event.data)

    config = Config()
    config.h2_max_concurrent_streams = 2
    worker_task_group = Mock()
    worker_task_group.spawn_app = AsyncMock()
    protocol = H2Protocol(
        Mock(),
        config,
        WorkerContext(None),
        worker_task_group,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    async with asyncio.TaskGroup() as task_group:
        send_task = task_group.create_task(protocol.send_task())
        client = H2Connection()
        await protocol.initiate()
        client.initiate_connection()

        # Verify the server still advertises the configured limit while keeping
        # the client unaware (as when requests race ahead of server SETTINGS).
        server_settings = b"".join(sent)
        sent.clear()
        inspector = H2Connection()
        inspector.initiate_connection()
        server_events = inspector.receive_data(server_settings)
        settings_event = next(
            event for event in server_events if isinstance(event, RemoteSettingsChanged)
        )
        assert settings_event.changed_settings[SettingCodes.MAX_CONCURRENT_STREAMS].new_value == 2

        # Send 3 concurrent requests in one batch exceeding the limit of 2.
        headers = [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ]
        s1 = client.get_next_available_stream_id()
        client.send_headers(s1, headers, end_stream=True)
        s3 = client.get_next_available_stream_id()
        client.send_headers(s3, headers, end_stream=True)
        s5 = client.get_next_available_stream_id()
        client.send_headers(s5, headers, end_stream=True)

        await protocol.handle(RawData(data=client.data_to_send()))
        response_events = client.receive_data(server_settings + b"".join(sent))
        sent.clear()

        assert not protocol.closed
        assert set(protocol.streams.keys()) == {s1, s3}
        assert not any(isinstance(event, ConnectionTerminated) for event in response_events)
        resets = [event for event in response_events if isinstance(event, StreamReset)]
        assert len(resets) == 1
        assert resets[0].stream_id == s5
        assert resets[0].error_code == ErrorCodes.REFUSED_STREAM

        # After one active stream completes, a new stream is accepted.
        await protocol.stream_send(
            Response(stream_id=s1, status_code=200, headers=[(b"content-length", b"0")])
        )
        await protocol.stream_send(EndBody(stream_id=s1))
        await protocol.stream_send(StreamClosed(stream_id=s1))
        await asyncio.sleep(0)
        client.receive_data(b"".join(sent))
        sent.clear()
        s7 = client.get_next_available_stream_id()
        client.send_headers(s7, headers, end_stream=True)
        await protocol.handle(RawData(data=client.data_to_send()))
        assert set(protocol.streams.keys()) == {s3, s7}

        await protocol.handle(Closed())
        send_task.cancel()


@pytest.mark.asyncio
async def test_protocol_max_concurrent_streams_with_raced_client_reset() -> None:
    sent: list[bytes] = []

    async def send(event: object) -> None:
        if isinstance(event, RawData):
            sent.append(event.data)

    config = Config()
    config.h2_max_concurrent_streams = 1
    worker_task_group = Mock()
    worker_task_group.spawn_app = AsyncMock()
    protocol = H2Protocol(
        Mock(),
        config,
        WorkerContext(None),
        worker_task_group,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    async with asyncio.TaskGroup() as task_group:
        send_task = task_group.create_task(protocol.send_task())
        client = H2Connection()
        await protocol.initiate()
        client.initiate_connection()
        sent.clear()

        headers = [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ]
        s1 = client.get_next_available_stream_id()
        client.send_headers(s1, headers, end_stream=True)
        s3 = client.get_next_available_stream_id()
        client.send_headers(s3, headers, end_stream=True)
        client.reset_stream(s3, ErrorCodes.CANCEL)

        await protocol.handle(RawData(data=client.data_to_send()))
        assert not protocol.closed
        assert set(protocol.streams.keys()) == {s1}

        await protocol.handle(Closed())
        send_task.cancel()
