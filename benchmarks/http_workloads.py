"""Run verified HTTP/1.1 workloads against a local Hypercorn process."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import socket
import sys
from collections import defaultdict
from contextlib import ExitStack
from functools import partial
from time import perf_counter
from typing import NamedTuple

from hypercorn.config import Config, Sockets
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope

CHUNK_BYTES = 64 * 1024
CHUNKS = 16
MAX_HEADER_BYTES = 64 * 1024
PROBE_INTERVAL_SECONDS = 0.005
TIMEOUT_SECONDS = 30
BLOCK = bytes(range(256)) * (CHUNK_BYTES // 256)
DATA = BLOCK * CHUNKS
DOCUMENT = json.dumps({"values": list(range(512))}).encode()
MIX = ("get", "post", "head", "get", "download", "get", "post", "upload")
Summary = dict[str, float]
Connection = tuple[socket.socket, bytearray]


class Request(NamedTuple):
    """A fixed HTTP request and the expected response payload and declared length."""

    wire: bytes
    body: bytes
    length: int


def request(method: str, path: str, body: bytes, reply: bytes) -> Request:
    """Prepare request bytes and independent response expectations before timing."""
    headers = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n"
    return Request(headers.encode() + body, b"" if method == "HEAD" else reply, len(reply))


REQUESTS = {
    "get": request("GET", "/small", b"", b"0123456789abcdef"),
    "head": request("HEAD", "/data", b"", DATA),
    "post": request("POST", "/sum", DOCUMENT, json.dumps({"sum": sum(range(512))}).encode()),
    "download": request("GET", "/data", b"", DATA),
    "upload": request("PUT", "/data", DATA, hashlib.sha256(DATA).digest()),
}


async def application(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
    """Stream fixed-size data, hash uploads and parse a small JSON request."""
    if scope["type"] == "lifespan":
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    if scope["type"] != "http":
        raise ValueError("HTTP only")
    method = scope["method"]
    digest = hashlib.sha256() if method == "PUT" else None
    parts = []
    while True:
        event = await receive()
        if event["type"] == "http.disconnect":
            return
        if event["type"] != "http.request":
            raise ValueError("Unexpected event")
        if digest is not None:
            digest.update(event["body"])
        elif method == "POST":
            parts.append(event["body"])
        if not event["more_body"]:
            break

    if digest is not None:
        reply = digest.digest()
    elif method == "POST":
        values = json.loads(b"".join(parts))["values"]
        reply = json.dumps({"sum": sum(values)}).encode()
    elif scope["path"] == "/data":
        reply = DATA
    else:
        reply = b"0123456789abcdef"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-length", str(len(reply)).encode())],
        }
    )
    if method == "HEAD":
        reply = b""
    elif scope["path"] == "/data" and method == "GET":
        for _ in range(CHUNKS - 1):
            await send({"type": "http.response.body", "body": BLOCK, "more_body": True})
        reply = BLOCK
    await send({"type": "http.response.body", "body": reply, "more_body": False})


async def exchange(connection: Connection, case: Request) -> float:
    """Measure through the last response byte and validate the entire message."""
    sock, buffer = connection
    loop = asyncio.get_running_loop()
    view = memoryview(buffer)
    start = perf_counter()
    await loop.sock_sendall(sock, case.wire)
    received = 0
    header_end = -1
    while header_end < 0:
        if received == MAX_HEADER_BYTES:
            raise ValueError("Oversized response headers")
        size = await loop.sock_recv_into(sock, view[received:MAX_HEADER_BYTES])
        if not size:
            raise ValueError("Incomplete response headers")
        received += size
        header_end = buffer.find(b"\r\n\r\n", 0, received)
    body_start = header_end + 4
    headers = buffer[:body_start].lower()
    length = f"\r\ncontent-length: {case.length}\r\n".encode()
    if (
        not headers.startswith(b"http/1.1 200 ")
        or length not in headers
        or b"\r\nconnection: close\r\n" in headers
    ):
        raise ValueError(f"Expected a reusable 200 response, received {headers!r}")
    end = body_start + len(case.body)
    while received < end:
        size = await loop.sock_recv_into(sock, view[received:end])
        if not size:
            raise ValueError("Incomplete response body")
        received += size
    elapsed = (perf_counter() - start) * 1000
    if received != end or not buffer.startswith(case.body, body_start, end):
        raise ValueError("Incorrect response bytes")
    return elapsed


def summarize(samples: list[float], elapsed: float) -> Summary:
    """Use nearest-rank latency percentiles over one phase."""
    samples.sort()
    count = len(samples)
    stats: Summary = {"requests": count, "requests_per_s": count / elapsed}
    for p in (50, 95, 99, 100):
        stats[f"p{p}_ms"] = samples[math.ceil(count * p / 100) - 1]
    return stats


async def measure_phase(
    clients: list[Connection], cycle: tuple[str, ...], seconds: float
) -> Summary:
    """Collect one independent sample on the existing connections."""
    groups: dict[str, list[float]] = defaultdict(list)
    checks: list[float] = []
    connections = len(clients) - 1

    async def drive(index: int) -> None:
        """Finish whole cycles, staggering which operation each client starts with."""
        operations = cycle[index % len(cycle) :] + cycle[: index % len(cycle)]
        while True:
            for kind in operations:
                groups[kind].append(await exchange(clients[index], REQUESTS[kind]))
            if perf_counter() >= end:
                return

    async def probe() -> None:
        """Measure a low-rate independent small request under load."""
        while True:
            checks.append(await exchange(clients[-1], REQUESTS["get"]))
            if perf_counter() + PROBE_INTERVAL_SECONDS >= end:
                return
            await asyncio.sleep(PROBE_INTERVAL_SECONDS)

    start = perf_counter()
    end = start + seconds
    async with asyncio.TaskGroup() as group:
        group.create_task(probe())
        for index in range(connections):
            group.create_task(drive(index))
    elapsed = perf_counter() - start
    summary = summarize([ms for times in groups.values() for ms in times], elapsed)
    groups["check"] = checks
    for name, times in groups.items():
        for key, value in summarize(times, elapsed).items():
            summary[f"{name}_{key}"] = value
    summary["elapsed_s"] = elapsed
    return summary


async def measure(
    port: int, connections: int, warmup: float, duration: float, workload: str
) -> dict[str, Summary]:
    """Reuse the same sockets, keeping warmup and measured samples separate."""
    cycle = MIX if workload == "mixed" else (workload,)
    # Avoid growing and copying a StreamReader buffer for every large response.
    capacity = MAX_HEADER_BYTES + max(len(REQUESTS[name].body) for name in cycle)
    with ExitStack() as stack:
        clients = []
        for _ in range(connections + 1):
            sock = stack.enter_context(socket.socket())
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
            clients.append((sock, bytearray(capacity)))

        return {
            "warmup": await measure_phase(clients, cycle, warmup),
            "measurement": await measure_phase(clients, cycle, duration),
        }


class LocalConfig(Config):
    """Report the ephemeral port assigned to the actual listening socket."""

    def create_sockets(self) -> Sockets:
        sockets = super().create_sockets()
        self.port = sockets.insecure_sockets[0].getsockname()[1]
        return sockets


def serve(backend: str) -> None:
    """Keep the server running until the controller closes the pipe."""
    config = LocalConfig()
    config.bind = ["127.0.0.1:0"]
    config.keep_alive_max_requests = sys.maxsize
    config.loglevel = "ERROR"

    async def shutdown() -> None:
        """Signal readiness after bind and wait for the parent to finish."""
        info = {"port": config.port, "python": sys.version.split()[0], "gil": sys._is_gil_enabled()}
        sys.stdout.write(json.dumps(info) + "\n")
        sys.stdout.flush()
        if backend == "asyncio":
            await asyncio.to_thread(sys.stdin.read)
        else:
            import trio

            await trio.to_thread.run_sync(sys.stdin.read)

    if backend == "asyncio":
        from hypercorn.asyncio import serve as serve_asyncio

        asyncio.run(serve_asyncio(application, config, shutdown_trigger=shutdown))
    else:
        import trio

        from hypercorn.trio import serve as serve_trio

        trio.run(partial(serve_trio, application, config, shutdown_trigger=shutdown))


async def run(args: argparse.Namespace) -> None:
    """Use a separate server process so client work cannot block its event loop."""
    process = await asyncio.create_subprocess_exec(
        args.server_python,
        __file__,
        "--serve",
        "--backend",
        args.backend,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None and process.stdin is not None
    try:
        ready = await asyncio.wait_for(process.stdout.readline(), TIMEOUT_SECONDS)
        if not ready:
            raise RuntimeError("Server exited before accepting connections")
        info = json.loads(ready)
        port = info.pop("port")
        for index in range(args.rounds):
            async with asyncio.timeout(args.warmup + args.seconds + TIMEOUT_SECONDS):
                result = await measure(
                    port, args.connections, args.warmup, args.seconds, args.workload
                )
            sys.stdout.write(
                json.dumps(
                    {
                        **info,
                        "round": index + 1,
                        "backend": args.backend,
                        "workload": args.workload,
                        "connections": args.connections,
                        **result,
                    }
                )
                + "\n"
            )
            sys.stdout.flush()
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), TIMEOUT_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    if process.returncode:
        raise RuntimeError(f"Server exited with {process.returncode}")


def main() -> None:
    """Select one load profile and event loop."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["asyncio", "trio"], default="asyncio")
    parser.add_argument("--workload", choices=(*REQUESTS, "mixed"), default="mixed")
    parser.add_argument("--connections", type=int, default=16)
    parser.add_argument("--warmup", type=float, default=1)
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--server-python", default=sys.executable, help="server interpreter")
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (
        args.connections < 1
        or args.rounds < 1
        or not all(math.isfinite(value) and value > 0 for value in (args.warmup, args.seconds))
    ):
        parser.error("counts and durations must be positive and finite")
    if args.serve:
        serve(args.backend)
    else:
        asyncio.run(run(args))


if __name__ == "__main__":
    main()
