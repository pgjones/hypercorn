from __future__ import annotations

import os
import socket
import ssl
import sys
from pathlib import Path
from unittest.mock import Mock, NonCallableMock

import pytest
from _pytest.monkeypatch import MonkeyPatch

import hypercorn.config
from hypercorn.config import Config

access_log_format = "bob"
h11_max_incomplete_size = 4


def _check_standard_config(config: Config) -> None:
    assert config.access_log_format == access_log_format
    assert config.h11_max_incomplete_size == h11_max_incomplete_size
    assert config.bind == ["127.0.0.1:5555"]


def test_config_from_pyfile() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)


@pytest.mark.parametrize(
    "name",
    ["bind", "insecure_bind", "quic_bind", "alpn_protocols", "alt_svc_headers", "server_names"],
)
def test_config_list_defaults_are_independent(name: str) -> None:
    first = Config()
    second = Config()
    original = getattr(second, name).copy()
    getattr(first, name).append("example.com")
    assert getattr(second, name) == original
    assert getattr(Config(), name) == original


def test_config_from_object() -> None:
    sys.path.append(os.path.join(os.path.dirname(__file__)))

    config = Config.from_object("assets.config")
    _check_standard_config(config)


def test_config_from_object_accepts_config_instance() -> None:
    """A Config instance must round-trip through from_object.

    Regression test for https://github.com/pgjones/hypercorn/issues/244.
    The Config class exposes write-only properties (e.g. the deprecated
    ``cert_reqs``); ``from_object`` iterates ``dir(instance)`` and must not
    blow up on properties that have no getter.
    """
    source = Config()
    source.bind = ["0.0.0.0:8080"]
    source.access_log_format = access_log_format
    source.h11_max_incomplete_size = h11_max_incomplete_size

    config = Config.from_object(source)
    assert config.bind == ["0.0.0.0:8080"]
    assert config.access_log_format == access_log_format
    assert config.h11_max_incomplete_size == h11_max_incomplete_size


def test_ssl_config_from_pyfile() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)
    assert config.ssl_enabled


def test_config_from_toml() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config.toml")
    config = Config.from_toml(path)
    _check_standard_config(config)


def test_create_ssl_context() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    context = config.create_ssl_context()

    # NOTE: In earlier versions of python context.options is equal to <Options.OP_NO_COMPRESSION: 0>
    #       hence the ANDing context.options with the specified ssl options results in
    #       "<Options.OP_NO_COMPRESSION: 0>", which as a Boolean value, is False.
    #
    #       To overcome this, instead of checking that the result in True, we will check that it is
    #        equal to "context.options".
    assert (
        context.options
        & (
            ssl.OP_NO_SSLv2
            | ssl.OP_NO_SSLv3
            | ssl.OP_NO_TLSv1
            | ssl.OP_NO_TLSv1_1
            | ssl.OP_NO_COMPRESSION
        )
        == context.options
    )


@pytest.mark.parametrize(
    "bind, expected_family, expected_binding",
    [
        ("127.0.0.1:5000", socket.AF_INET, ("127.0.0.1", 5000)),
        ("127.0.0.1", socket.AF_INET, ("127.0.0.1", 8000)),
        ("[::]:5000", socket.AF_INET6, ("::", 5000)),
        ("[::]", socket.AF_INET6, ("::", 8000)),
    ],
)
def test_create_sockets_ip(
    bind: str,
    expected_family: socket.AddressFamily,
    expected_binding: tuple[str, int],
    monkeypatch: MonkeyPatch,
) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    config = Config()
    config.bind = [bind]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(expected_family, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # type: ignore
    sock.bind.assert_called_with(expected_binding)  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_unix(monkeypatch: MonkeyPatch) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    monkeypatch.setattr(os, "chown", Mock())
    config = Config()
    config.bind = ["unix:/tmp/hypercorn.sock"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # type: ignore
    sock.bind.assert_called_with("/tmp/hypercorn.sock")  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_fd(monkeypatch: MonkeyPatch) -> None:
    mock_sock_class = Mock(
        return_value=NonCallableMock(
            **{"getsockopt.return_value": socket.SOCK_STREAM}  # type: ignore
        )
    )
    monkeypatch.setattr(socket, "socket", mock_sock_class)
    config = Config()
    config.bind = ["fd://2"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_sock_class.assert_called_with(fileno=2)
    sock.getsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_TYPE)  # type: ignore
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_multiple(monkeypatch: MonkeyPatch) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    monkeypatch.setattr(os, "chown", Mock())
    config = Config()
    config.bind = ["127.0.0.1", "unix:/tmp/hypercorn.sock"]
    sockets = config.create_sockets()
    assert len(sockets.insecure_sockets) == 2


@pytest.mark.parametrize("separate_groups", [False, True])
def test_create_sockets_closes_all_binds_on_failure(
    monkeypatch: MonkeyPatch, separate_groups: bool
) -> None:
    first, second = Mock(), Mock()
    second.bind.side_effect = OSError("address in use")
    monkeypatch.setattr(socket, "socket", Mock(side_effect=[first, second]))
    config = Config()
    if separate_groups:
        config.certfile = config.keyfile = "test"
        config.insecure_bind = ["127.0.0.1:8001"]
    else:
        config.bind = ["127.0.0.1:8000", "127.0.0.1:8001"]
    with pytest.raises(OSError, match="address in use"):
        config.create_sockets()
    first.close.assert_called_once_with()
    second.close.assert_called_once_with()


def test_create_sockets_preserves_inherited_fd_on_later_failure() -> None:
    with socket.socket() as inherited, socket.create_server(("127.0.0.1", 0)) as occupied:
        config = Config()
        config.bind = [f"fd://{inherited.fileno()}", f"127.0.0.1:{occupied.getsockname()[1]}"]
        with pytest.raises(OSError):
            config.create_sockets()
        assert inherited.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="requires unix sockets")
def test_create_sockets_removes_unix_path_on_later_failure(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    # A relative bind keeps the path under the platform's sun_path limit.
    monkeypatch.chdir(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as occupied:
        config = Config()
        config.bind = ["unix:hypercorn.sock", f"127.0.0.1:{occupied.getsockname()[1]}"]
        with pytest.raises(OSError):
            config.create_sockets()
    assert not (tmp_path / "hypercorn.sock").exists()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="requires unix sockets")
def test_create_sockets_keeps_existing_file_when_unix_bind_fails(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "hypercorn.sock"
    existing.write_text("not a socket")
    config = Config()
    config.bind = ["unix:hypercorn.sock"]
    with pytest.raises(OSError):
        config.create_sockets()
    assert existing.read_text() == "not a socket"


def test_unix_bind_failure_restores_umask(monkeypatch: MonkeyPatch) -> None:
    sock = Mock()
    sock.bind.side_effect = OSError("bind failed")
    monkeypatch.setattr(socket, "socket", Mock(return_value=sock))
    umask = Mock(return_value=0o022)
    monkeypatch.setattr(os, "umask", umask)
    config = Config()
    config.bind = ["unix:/missing/hypercorn.sock"]
    config.umask = 0o077
    with pytest.raises(OSError, match="bind failed"):
        config.create_sockets()
    assert [call.args[0] for call in umask.call_args_list] == [0o077, 0o022]
    sock.close.assert_called_once_with()


def test_response_headers(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(hypercorn.config, "time", lambda: 1_512_229_395)
    config = Config()
    assert config.response_headers("test") == [
        (b"date", b"Sat, 02 Dec 2017 15:43:15 GMT"),
        (b"server", b"hypercorn-test"),
    ]
    config.include_server_header = False
    assert config.response_headers("test") == [(b"date", b"Sat, 02 Dec 2017 15:43:15 GMT")]
