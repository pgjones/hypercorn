from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import pytest

from hypercorn.typing import Scope
from hypercorn.utils import (
    build_and_validate_headers,
    filter_pseudo_headers,
    is_asgi,
    split_list_header,
    suppress_body,
)


@pytest.mark.parametrize(
    "method, status, expected", [("HEAD", 200, True), ("GET", 200, False), ("GET", 101, True)]
)
def test_suppress_body(method: str, status: int, expected: bool) -> None:
    assert suppress_body(method, status) is expected


class ASGIClassInstance:
    def __init__(self) -> None:
        pass

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        pass


async def asgi_callable(scope: Scope, receive: Callable, send: Callable) -> None:
    pass


class WSGIClassInstance:
    def __init__(self) -> None:
        pass

    def __call__(self, environ: dict, start_response: Callable) -> Iterable[bytes]:
        pass


def wsgi_callable(environ: dict, start_response: Callable) -> Iterable[bytes]:
    pass


@pytest.mark.parametrize(
    "app, expected",
    [
        (WSGIClassInstance(), False),
        (ASGIClassInstance(), True),
        (wsgi_callable, False),
        (asgi_callable, True),
    ],
)
def test_is_asgi(app: Any, expected: bool) -> None:
    assert is_asgi(app) == expected


def test_build_and_validate_headers_validate() -> None:
    with pytest.raises(TypeError):
        build_and_validate_headers([("string", "string")])  # type: ignore


def test_build_and_validate_headers_pseudo() -> None:
    with pytest.raises(ValueError):
        build_and_validate_headers([(b":authority", b"quart")])


def test_filter_pseudo_headers() -> None:
    result = filter_pseudo_headers(
        [(b":authority", b"quart"), (b":path", b"/"), (b"user-agent", b"something")]
    )
    assert result == [(b"host", b"quart"), (b"user-agent", b"something")]


def test_filter_pseudo_headers_no_authority() -> None:
    result = filter_pseudo_headers(
        [(b"host", b"quart"), (b":path", b"/"), (b"user-agent", b"something")]
    )
    assert result == [(b"host", b"quart"), (b"user-agent", b"something")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (b"a,b,c", [b"a", b"b", b"c"]),
        (b"abc", [b"abc"]),
        (b"", [b""]),
        (b"  a , b\t", [b"a", b"b"]),
        (b"a,,b", [b"a", b"", b"b"]),
        (b",a,", [b"", b"a", b""]),
        (b'a, "b, c", d', [b"a", b"b, c", b"d"]),
        (b'"a,b","c,d"', [b"a,b", b"c,d"]),
        (b'a,"",b', [b"a", b"", b"b"]),
        (b'x="1,2",y', [b"x=1,2", b"y"]),
        (rb'a="x\",y", b', [b'a=x",y', b"b"]),
        (rb'"a\\,b",c', [rb"a\,b", b"c"]),
    ],
)
def test_split_list_header(text: bytes, expected: list[bytes]) -> None:
    assert split_list_header(text) == expected
