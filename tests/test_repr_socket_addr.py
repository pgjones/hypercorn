import socket
import unittest

from hypercorn.utils import binds_for_sockets, repr_socket_addr


class ReprSocketAddrTest(unittest.TestCase):
    def test_hostname_bind_preferred_over_resolved_ip(self) -> None:
        self.assertEqual(
            repr_socket_addr(
                socket.AF_INET, ("93.184.216.34", 8443), "example.com:8443"
            ),
            "example.com:8443",
        )

    def test_socket_port_used_for_ephemeral_bind(self) -> None:
        self.assertEqual(
            repr_socket_addr(
                socket.AF_INET, ("93.184.216.34", 51234), "example.com:0"
            ),
            "example.com:51234",
        )
        self.assertEqual(
            repr_socket_addr(socket.AF_INET, ("127.0.0.1", 8000), "localhost"),
            "localhost:8000",
        )

    def test_hostname_bind_with_ipv6_socket(self) -> None:
        self.assertEqual(
            repr_socket_addr(
                socket.AF_INET6,
                ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 8443, 0, 0),
                "example.com:8443",
            ),
            "example.com:8443",
        )

    def test_ip_and_wildcard_binds_fall_back(self) -> None:
        cases = [
            (socket.AF_INET, ("127.0.0.1", 8000), "127.0.0.1:8000", "127.0.0.1:8000"),
            (socket.AF_INET, ("0.0.0.0", 8000), "0.0.0.0:8000", "0.0.0.0:8000"),
            (socket.AF_INET6, ("::", 8000, 0, 0), "[::]:8000", "[::]:8000"),
            (socket.AF_INET6, ("::1", 8000, 0, 0), "[::1]:8000", "[::1]:8000"),
            (socket.AF_INET6, ("::1", 8000, 0, 0), "::1", "[::1]:8000"),
        ]
        for family, address, bind, expected in cases:
            with self.subTest(bind=bind):
                self.assertEqual(repr_socket_addr(family, address, bind), expected)

    def test_unix_and_fd_binds_fall_back(self) -> None:
        self.assertEqual(
            repr_socket_addr(
                socket.AF_UNIX,
                "/tmp/hypercorn.sock",  # type: ignore[arg-type]
                "unix:/tmp/hypercorn.sock",
            ),
            "unix:/tmp/hypercorn.sock",
        )
        self.assertEqual(
            repr_socket_addr(socket.AF_INET, ("127.0.0.1", 8000), "fd://3"),
            "127.0.0.1:8000",
        )

    def test_no_bind_preserves_existing_behaviour(self) -> None:
        self.assertEqual(
            repr_socket_addr(socket.AF_INET, ("127.0.0.1", 8000)),
            "127.0.0.1:8000",
        )
        self.assertEqual(
            repr_socket_addr(socket.AF_INET6, ("::1", 8000, 0, 0)),
            "[::1]:8000",
        )
        self.assertEqual(
            repr_socket_addr(
                socket.AF_UNIX, "/tmp/hypercorn.sock"  # type: ignore[arg-type]
            ),
            "unix:/tmp/hypercorn.sock",
        )

    def test_non_hostname_binds_fall_back(self) -> None:
        for bind in (
            "user@example.com:8443",
            "example.com/path:8443",
            ":8443",
            "",
        ):
            with self.subTest(bind=bind):
                self.assertEqual(
                    repr_socket_addr(
                        socket.AF_INET, ("93.184.216.34", 8443), bind
                    ),
                    "93.184.216.34:8443",
                )


class BindsForSocketsTest(unittest.TestCase):
    def test_binds_paired_in_order(self) -> None:
        self.assertEqual(
            binds_for_sockets(
                ["example.com:8443", "127.0.0.1:8000"], [object(), object()]
            ),
            ["example.com:8443", "127.0.0.1:8000"],
        )

    def test_count_mismatch_falls_back(self) -> None:
        self.assertEqual(
            binds_for_sockets(["example.com:8443"], [object(), object()]),
            [None, None],
        )
        self.assertEqual(binds_for_sockets([], []), [])


if __name__ == "__main__":
    unittest.main()
