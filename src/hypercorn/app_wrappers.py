from __future__ import annotations

import sys
from collections.abc import Callable
from functools import partial
from io import BytesIO
from types import TracebackType

from .typing import (
    ASGIFramework,
    ASGIReceiveCallable,
    ASGISendCallable,
    HTTPScope,
    Scope,
    WSGIFramework,
)


class InvalidPathError(Exception):
    pass


class ASGIWrapper:
    def __init__(self, app: ASGIFramework) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
        sync_spawn: Callable,
        call_soon: Callable,
    ) -> None:
        await self.app(scope, receive, send)


class WSGIWrapper:
    def __init__(
        self,
        app: WSGIFramework,
        *,
        drop_underscore_headers: bool,
        max_body_size: int,
    ) -> None:
        self.app = app
        self.drop_underscore_headers = drop_underscore_headers
        self.max_body_size = max_body_size

    async def __call__(
        self,
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
        sync_spawn: Callable,
        call_soon: Callable,
    ) -> None:
        if scope["type"] == "http":
            await self.handle_http(scope, receive, send, sync_spawn, call_soon)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close"})  # type: ignore
        elif scope["type"] == "lifespan":
            return
        else:
            raise Exception(f"Unknown scope type, {scope['type']}")

    async def handle_http(
        self,
        scope: HTTPScope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
        sync_spawn: Callable,
        call_soon: Callable,
    ) -> None:
        body = bytearray()
        while True:
            message = await receive()
            body.extend(message.get("body", b""))  # type: ignore
            if len(body) > self.max_body_size:
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            if not message.get("more_body"):
                break

        try:
            environ = _build_environ(scope, bytes(body), self.drop_underscore_headers)
        except InvalidPathError:
            await send({"type": "http.response.start", "status": 404, "headers": []})
        else:
            await sync_spawn(self.run_app, environ, partial(call_soon, send))
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    def run_app(self, environ: dict, send: Callable) -> None:
        headers: list[tuple[bytes, bytes]] = []
        response_started = False
        headers_sent = False
        status_code: int | None = None

        def start_response(
            status: str,
            response_headers: list[tuple[str, str]],
            exc_info: tuple[type[BaseException], BaseException, TracebackType] | None = None,
        ) -> None:
            nonlocal headers, response_started, status_code

            if response_started and exc_info is None:
                raise RuntimeError(
                    "start_response cannot be called again without the exc_info parameter"
                )
            elif exc_info is not None:
                try:
                    if headers_sent:
                        # The headers have already been sent and we can no longer change
                        # the status_code and headers. reraise this exception in accordance
                        # with the WSGI specification.
                        raise exc_info[1].with_traceback(exc_info[2])
                finally:
                    exc_info = None  # Delete reference to exc_info to avoid circular references

            raw, _ = status.split(" ", 1)
            status_code = int(raw)
            headers = [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in response_headers
            ]
            response_started = True

        response_body = self.app(environ, start_response)

        try:
            for output in response_body:
                # Per the WSGI specification in PEP-3333, the start_response callable
                # must not actually transmit the response headers. Instead, it must
                # store them for the server to transmit only after the first iteration
                # of the application return value that yields a non-empty bytestring.
                #
                # We therefore delay sending the http.response.start event until after
                # we receive a non-empty byte string from the application return value.
                if output and not headers_sent:
                    if not response_started:
                        raise RuntimeError("WSGI app did not call start_response")

                    # Send the http.response.start event with the status and headers, flagging
                    # that this was completed so they aren't sent twice.
                    send({"type": "http.response.start", "status": status_code, "headers": headers})
                    headers_sent = True

                send({"type": "http.response.body", "body": output, "more_body": True})

            # If we still haven't sent the headers by this point, then we received no
            # non-empty byte strings from the application return value. This can happen when
            # handling certain HTTP methods that don't include a response body like HEAD.
            # In those cases we still need to send the http.response.start event with the
            # status code and headers, but we need to ensure they haven't been sent previously.
            if not headers_sent:
                if not response_started:
                    raise RuntimeError("WSGI app did not call start_response")

                send({"type": "http.response.start", "status": status_code, "headers": headers})
        finally:
            if hasattr(response_body, "close"):
                response_body.close()


def _build_environ(scope: HTTPScope, body: bytes, drop_underscore_headers: bool) -> dict:
    server = scope.get("server") or ("localhost", 80)
    path = scope["path"]
    script_name = scope.get("root_path", "")
    if path.startswith(script_name):
        path = path[len(script_name) :]
        path = path if path != "" else "/"
    else:
        raise InvalidPathError()

    environ = {
        "REQUEST_METHOD": scope["method"],
        "SCRIPT_NAME": script_name.encode("utf8").decode("latin1"),
        "PATH_INFO": path.encode("utf8").decode("latin1"),
        "QUERY_STRING": scope["query_string"].decode("ascii"),
        "SERVER_NAME": server[0],
        # PEP 3333 requires SERVER_PORT to be a string, like the other
        # CGI variables, not the integer port from the ASGI scope.
        "SERVER_PORT": str(server[1]),
        "SERVER_PROTOCOL": "HTTP/%s" % scope["http_version"],
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": scope.get("scheme", "http"),
        "wsgi.input": BytesIO(body),
        "wsgi.errors": sys.stdout,
        "wsgi.multithread": True,
        "wsgi.multiprocess": True,
        "wsgi.run_once": False,
    }

    if scope.get("client") is not None:
        environ["REMOTE_ADDR"] = scope["client"][0]

    for raw_name, raw_value in scope.get("headers", []):
        name = raw_name.decode("latin1")
        if "_" in name and drop_underscore_headers:
            continue
        elif name == "content-length":
            corrected_name = "CONTENT_LENGTH"
        elif name == "content-type":
            corrected_name = "CONTENT_TYPE"
        else:
            corrected_name = "HTTP_%s" % name.upper().replace("-", "_")
        # HTTPbis say only ASCII chars are allowed in headers, but we latin1 just in case
        value = raw_value.decode("latin1")
        if corrected_name in environ:
            value = environ[corrected_name] + "," + value  # type: ignore
        environ[corrected_name] = value
    return environ
