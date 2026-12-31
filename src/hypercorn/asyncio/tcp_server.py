from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import nullcontext
from ssl import SSLError
from typing import Any

from .task_group import TaskGroup
from .worker_context import AsyncioSingleTask, WorkerContext
from ..config import Config
from ..events import Closed, Event, RawData, ResponseDeadline, Updated
from ..protocol import ProtocolWrapper
from ..typing import AppWrapper, ConnectionState, LifespanState
from ..utils import parse_socket_addr

MAX_RECV = 2**16


class TCPServer:
    def __init__(
        self,
        app: AppWrapper,
        loop: asyncio.AbstractEventLoop,
        config: Config,
        context: WorkerContext,
        state: LifespanState,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.app = app
        self.config = config
        self.context = context
        self.lifespan_state = state
        self.loop = loop
        self.protocol: ProtocolWrapper
        self.reader = reader
        self.writer = writer
        self.send_lock = asyncio.Lock()
        self.idle_task = AsyncioSingleTask()

    def __await__(self) -> Generator[Any]:
        return self.run().__await__()

    async def run(self) -> None:
        socket = self.writer.get_extra_info("socket")
        try:
            client = parse_socket_addr(socket.family, socket.getpeername())
            server = parse_socket_addr(socket.family, socket.getsockname())
            ssl_object = self.writer.get_extra_info("ssl_object")
            if ssl_object is not None:
                ssl = True
                alpn_protocol = ssl_object.selected_alpn_protocol()
            else:
                ssl = False
                alpn_protocol = "http/1.1"

            timeout = (
                asyncio.timeout(None)
                if self.config.h11_half_close_timeout is not None
                else nullcontext()
            )
            async with timeout as self._response_timeout, TaskGroup(self.loop) as task_group:
                self._task_group = task_group
                self.protocol = ProtocolWrapper(
                    self.app,
                    self.config,
                    self.context,
                    task_group,
                    ConnectionState(self.lifespan_state),
                    ssl,
                    client,
                    server,
                    self.protocol_send,
                    alpn_protocol,
                )
                await self.protocol.initiate()
                await self.idle_task.restart(task_group, self._idle_timeout)
                await self._read_data()
                await self.idle_task.stop()
        except OSError:
            pass
        except BaseExceptionGroup as error:
            _, other_errors = error.split(asyncio.CancelledError)
            if other_errors is not None:
                await self.config.log.exception(
                    "An error has occurred within Hypercorn. Please report this bug"
                )
        except Exception:
            await self.config.log.exception(
                "An error has occurred within Hypercorn. Please report this bug"
            )
        finally:
            await self._close()

    async def protocol_send(self, event: Event) -> None:
        match event:
            case Closed():
                await self._close()
            case RawData():
                if not self.writer.is_closing():
                    async with self.send_lock:
                        try:
                            self.writer.write(event.data)
                            await self.writer.drain()
                        except (ConnectionError, RuntimeError):
                            await self.protocol.handle(Closed())
            case ResponseDeadline() if self._response_timeout is not None:
                if not self._response_timeout.expired():
                    self._response_timeout.reschedule(event.deadline)
            case Updated():
                if event.idle:
                    await self.idle_task.restart(self._task_group, self._idle_timeout)
                else:
                    await self.idle_task.stop()

    async def _read_data(self) -> None:
        while True:
            try:
                data = await asyncio.wait_for(self.reader.read(MAX_RECV), self.config.read_timeout)
            except (ConnectionError, OSError, TimeoutError, SSLError):
                await self.protocol.handle(Closed())
                break
            else:
                await self.protocol.handle(RawData(data))
                if data == b"":
                    break

    async def _close(self) -> None:
        try:
            self.writer.write_eof()
        except (NotImplementedError, OSError, RuntimeError):
            pass  # Likely SSL connection

        try:
            self.writer.close()
            await self.writer.wait_closed()
        except (
            OSError,
            RuntimeError,
            asyncio.CancelledError,
            SSLError,
        ):
            pass  # Already closed
        finally:
            await self.idle_task.stop()

    async def _initiate_server_close(self) -> None:
        await self.protocol.handle(Closed())
        self.writer.close()

    async def _idle_timeout(self) -> None:
        try:
            await asyncio.wait_for(self.context.terminated.wait(), self.config.keep_alive_timeout)
        except TimeoutError:
            pass
        await asyncio.shield(self._initiate_server_close())
