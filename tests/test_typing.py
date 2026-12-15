from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from types import UnionType
from typing import Any, TYPE_CHECKING, get_args, get_origin

from hypercorn.typing import ASGIFramework, ASGIReceiveCallable, ASGISendCallable, Scope

if TYPE_CHECKING:
    # Regression fixture for #353: checked by mypy/pyright in CI.
    # A generic ASGI app, as typed by asgiref and frameworks such as
    # Starlette/FastAPI (scope and messages are MutableMapping[str, Any]),
    # must be assignable to ASGIFramework (and hence accepted by serve()).
    async def generic_app(
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        pass

    # An app typed with Hypercorn's own precise scope/event types must
    # remain assignable as well.
    async def precise_app(
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
    ) -> None:
        pass

    generic_framework: ASGIFramework = generic_app
    precise_framework: ASGIFramework = precise_app


def _callable_variants() -> list[tuple[Any, ...]]:
    """Parameter tuples of each Callable variant in ASGIFramework."""
    if get_origin(ASGIFramework) is UnionType:
        variants = get_args(ASGIFramework)
    else:
        variants = (ASGIFramework,)
    parameters = []
    for variant in variants:
        args = get_args(variant)
        assert args, f"ASGIFramework variant {variant!r} is not a Callable alias"
        parameters.append(tuple(args[0]))
    return parameters


def test_asgi_framework_accepts_generic_asgi_app() -> None:
    generic_scope = MutableMapping[str, Any]
    generic_receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
    generic_send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
    assert (generic_scope, generic_receive, generic_send) in _callable_variants()


def test_asgi_framework_still_accepts_precise_asgi_app() -> None:
    assert (Scope, ASGIReceiveCallable, ASGISendCallable) in _callable_variants()


def test_generic_app_is_callable_at_runtime() -> None:
    async def app(
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})

    framework: ASGIFramework = app
    assert callable(framework)
