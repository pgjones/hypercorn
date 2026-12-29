from __future__ import annotations

from collections.abc import Callable, Iterable
from copy import deepcopy
from typing import Literal

from ..typing import ASGIFramework, Scope
from ..utils import split_list_header


class ProxyFixMiddleware:
    def __init__(
        self,
        app: ASGIFramework,
        mode: Literal["legacy", "modern"] = "legacy",
        *,
        for_hops: int = 0,
        host_hops: int = 0,
        proto_hops: int = 0,
        trusted_hops: int = 1,
    ) -> None:
        self.app = app
        self.mode = mode
        self.for_hops = for_hops
        self.host_hops = host_hops
        self.proto_hops = proto_hops
        self.trusted_hops = trusted_hops

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        # Keep the `or` instead of `in {'http' …}` to allow type narrowing
        if scope["type"] == "http" or scope["type"] == "websocket":
            scope = deepcopy(scope)
            headers = scope["headers"]
            client: str | None = None
            scheme: str | None = None
            host: str | None = None

            if (
                self.mode == "modern"
                and (value := _get_trusted_value(b"forwarded", headers, self.trusted_hops))
                is not None
            ):
                for part in value.split(";"):
                    if part.lstrip().startswith("for="):
                        client = part[4:].strip()
                    elif part.lstrip().startswith("host="):
                        host = part[5:].strip()
                    elif part.lstrip().startswith("proto="):
                        scheme = part[6:].strip()

            else:
                client = _get_trusted_value(b"x-forwarded-for", headers, self.for_hops)
                host = _get_trusted_value(b"x-forwarded-host", headers, self.host_hops)
                scheme = _get_trusted_value(b"x-forwarded-proto", headers, self.proto_hops)

            if client is not None:
                scope["client"] = (client, 0)

            if scheme is not None:
                scope["scheme"] = scheme

            if host is not None:
                headers = [
                    (name, header_value)
                    for name, header_value in headers
                    if name.lower() != b"host"
                ]
                headers.append((b"host", host.encode()))
                scope["headers"] = headers

        await self.app(scope, receive, send)


def _get_trusted_value(
    name: bytes, headers: Iterable[tuple[bytes, bytes]], trusted_hops: int
) -> str | None:
    if trusted_hops == 0:
        return None

    values: list[str] = []
    for header_name, header_value in headers:
        if header_name.lower() == name:
            values.extend((value.decode("latin1") for value in split_list_header(header_value)))

    if len(values) >= trusted_hops:
        return values[-trusted_hops]

    return None
