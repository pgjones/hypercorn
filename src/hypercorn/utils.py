from __future__ import annotations

import inspect
import ipaddress
import os
import re
import socket
import sys
from collections.abc import Awaitable, Callable, Iterable
from enum import Enum
from importlib import import_module
from multiprocessing.synchronize import Event as EventType
from pathlib import Path
from typing import Any, cast, Literal

from .app_wrappers import ASGIWrapper, WSGIWrapper
from .config import Config
from .typing import AppWrapper, ASGIFramework, Framework, WSGIFramework


class ShutdownError(Exception):
    pass


class NoAppError(Exception):
    pass


class ClientDisconnectedError(OSError):
    pass


class LifespanTimeoutError(Exception):
    def __init__(self, stage: str) -> None:
        super().__init__(
            f"Timeout whilst awaiting {stage}. Your application may not support the ASGI Lifespan "
            f"protocol correctly, alternatively the {stage}_timeout configuration is incorrect."
        )


class LifespanFailureError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(f"Lifespan failure in {stage}. '{message}'")


class UnexpectedEventError(Exception):
    def __init__(self, state: str, event_type: str) -> None:
        super().__init__(f"Unexpected event type, {event_type} given the state {state}")


class UnexpectedMessageError(Exception):
    def __init__(self, state: Enum, message_type: str) -> None:
        super().__init__(f"Unexpected message type, {message_type} given the state {state}")


class UnsupportedMessageError(Exception):
    def __init__(self, message_type: str, http_version: str) -> None:
        super().__init__(
            f"Unsupported message type, {message_type} given the http_version {http_version}"
        )


class FrameTooLargeError(Exception):
    pass


def suppress_body(method: str, status_code: int) -> bool:
    return method == "HEAD" or 100 <= status_code < 200 or status_code in {204, 304}


def build_and_validate_headers(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    # Validates that the header name and value are bytes
    validated_headers: list[tuple[bytes, bytes]] = []
    for name, value in headers:
        if name[0] == b":"[0]:
            raise ValueError("Pseudo headers are not valid")
        validated_headers.append((bytes(name).strip(), bytes(value).strip()))
    return validated_headers


def filter_pseudo_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    filtered_headers: list[tuple[bytes, bytes]] = [(b"host", b"")]  # Placeholder
    authority = None
    host = b""
    for name, value in headers:
        if name == b":authority":  # h2 & h3 libraries validate this is present
            authority = value
        elif name == b"host":
            host = value
        elif name[0] != b":"[0]:
            filtered_headers.append((name, value))
    filtered_headers[0] = (b"host", authority if authority is not None else host)
    return filtered_headers


def load_application(
    path: str, wsgi_drop_underscore_headers: bool, wsgi_max_body_size: int
) -> AppWrapper:
    mode: Literal["asgi", "wsgi"] | None = None
    if ":" not in path:
        module_name, app_name = path, "app"
    elif path.count(":") == 2:
        mode, module_name, app_name = path.split(":", 2)  # type: ignore
        if mode not in {"asgi", "wsgi"}:
            raise ValueError("Invalid mode, must be 'asgi', or 'wsgi'")
    else:
        module_name, app_name = path.split(":", 1)

    module_path = Path(module_name).resolve()
    sys.path.insert(0, str(module_path.parent))
    if module_path.is_file():
        import_name = module_path.with_suffix("").name
    else:
        import_name = module_path.name
    try:
        module = import_module(import_name)
    except ModuleNotFoundError as error:
        if error.name == import_name:
            raise NoAppError(f"Cannot load application from '{path}', module not found.")
        else:
            raise
    try:
        app = eval(app_name, vars(module))
    except NameError:
        raise NoAppError(f"Cannot load application from '{path}', application not found.")
    else:
        return wrap_app(
            app,
            mode=mode,
            wsgi_drop_underscore_headers=wsgi_drop_underscore_headers,
            wsgi_max_body_size=wsgi_max_body_size,
        )


def wrap_app(
    app: Framework,
    *,
    mode: Literal["asgi", "wsgi"] | None,
    wsgi_drop_underscore_headers: bool,
    wsgi_max_body_size: int,
) -> AppWrapper:
    if mode is None:
        mode = "asgi" if is_asgi(app) else "wsgi"
    if mode == "asgi":
        return ASGIWrapper(cast(ASGIFramework, app))
    else:
        return WSGIWrapper(
            cast(WSGIFramework, app),
            drop_underscore_headers=wsgi_drop_underscore_headers,
            max_body_size=wsgi_max_body_size,
        )


def files_to_watch() -> dict[Path, float]:
    last_updates: dict[Path, float] = {}
    for module in list(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if filename is None:
            continue
        path = Path(filename)
        try:
            last_updates[Path(filename)] = path.stat().st_mtime
        except (FileNotFoundError, NotADirectoryError):
            pass
    return last_updates


def check_for_updates(files: dict[Path, float]) -> bool:
    for path, last_mtime in files.items():
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            return True
        else:
            if mtime > last_mtime:
                return True
            else:
                files[path] = mtime
    return False


async def raise_shutdown(shutdown_event: Callable[..., Awaitable]) -> None:
    await shutdown_event()
    raise ShutdownError()


async def check_multiprocess_shutdown_event(
    shutdown_event: EventType, sleep: Callable[[float], Awaitable[Any]]
) -> None:
    while True:
        if shutdown_event.is_set():
            return
        await sleep(0.1)


def write_pid_file(pid_path: str) -> None:
    with open(pid_path, "w") as file_:
        file_.write(f"{os.getpid()}")


def parse_socket_addr(family: int, address: tuple) -> tuple[str, int] | None:
    if family == socket.AF_INET:
        return address
    elif family == socket.AF_INET6:
        return (address[0], address[1])
    else:
        return None


def repr_socket_addr(family: int, address: tuple, bind: str | None = None) -> str:
    # Prefer a hostname from the configured bind (e.g. "example.com:8443")
    # over the resolved IP in the socket address, so that a logged
    # "Running on https://..." URL matches the certificate's hostname
    # rather than failing verification against the raw IP. The port
    # always comes from the socket itself, so an ephemeral (0) bind
    # port is reported correctly. IP binds (including the 0.0.0.0 and
    # :: wildcards), unix sockets, fd:// binds, and anything that is
    # not a plain hostname fall back to the socket address.
    if bind is not None and family in {socket.AF_INET, socket.AF_INET6}:
        host = _bind_hostname(bind)
        if host is not None:
            return f"{host}:{address[1]}"
    if family == socket.AF_INET:
        return f"{address[0]}:{address[1]}"
    elif family == socket.AF_INET6:
        return f"[{address[0]}]:{address[1]}"
    elif family == socket.AF_UNIX:
        return f"unix:{address}"
    else:
        return f"{address}"


def _bind_hostname(bind: str) -> str | None:
    if bind.startswith(("unix:", "fd://")):
        return None
    if bind.startswith("["):
        # Bracketed IPv6 literal, e.g. "[::1]:8000"; never a hostname.
        return None
    elif bind.count(":") == 1:
        host = bind.rsplit(":", 1)[0]
    elif ":" in bind:
        # Bare IPv6 literal without a port; never a hostname.
        return None
    else:
        host = bind
    host = host.strip()
    if not host or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", host) is None:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    else:
        return None


def binds_for_sockets(binds: list[str], sockets: list) -> list[str | None]:
    # Sockets are created in bind order, so pair them positionally, but
    # only when the counts match. Externally supplied sockets whose
    # count differs from the configured binds cannot be paired safely,
    # so report no bind for them and fall back to the socket address.
    if len(binds) == len(sockets):
        return list(binds)
    return [None] * len(sockets)


def valid_server_name(config: Config, headers: list[tuple[bytes, bytes]]) -> bool:
    if len(config.server_names) == 0:
        return True

    host = ""
    for name, value in headers:
        if name.lower() == b"host":
            host = value.decode("latin-1")
            break
    return host in config.server_names


def is_asgi(app: Any) -> bool:
    if inspect.iscoroutinefunction(app):
        return True
    elif hasattr(app, "__call__"):
        return inspect.iscoroutinefunction(app.__call__)
    return False


def split_list_header(header: bytes) -> list[bytes]:
    parts = []
    current = bytearray()
    in_quotes = False

    for char in header:
        if char == ord('"'):
            in_quotes = not in_quotes
        elif char == ord(",") and not in_quotes:
            parts.append(current)
            current = bytearray()
        else:
            current.append(char)

    if in_quotes:
        return []

    parts.append(current)
    return [bytes(part).strip(b" \t") for part in parts]
