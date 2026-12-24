import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.request import Request

from app import http_client, resolver


class SlowConnectSocket:
    """Behaves like an address that never answers: connect() burns its timeout."""

    attempts: list[str] = []

    def __init__(self, *args) -> None:
        self._timeout = 0.0

    def settimeout(self, value: float) -> None:
        self._timeout = value

    def connect(self, sockaddr) -> None:
        self.attempts.append(sockaddr[0])
        time.sleep(self._timeout)
        raise TimeoutError("timed out")

    def close(self) -> None:
        return None


class DripHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "100000")
        self.end_headers()
        try:
            for _ in range(200):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass

    def log_message(self, *args) -> None:
        return None


class DeadlineTest(unittest.TestCase):
    def test_dead_host_with_many_addresses_shares_one_deadline(self) -> None:
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"203.0.113.{n}", 443)) for n in range(1, 9)]
        SlowConnectSocket.attempts = []
        started = time.monotonic()
        with mock.patch.object(http_client.socket, "getaddrinfo", return_value=infos), mock.patch.object(
            http_client.socket, "socket", SlowConnectSocket
        ), mock.patch.object(http_client, "MIN_CONNECT_SECONDS", 0.01):
            with self.assertRaises(TimeoutError):
                http_client.connect(("dead.test", 443), timeout=10, deadline=started + 0.4)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertGreaterEqual(len(SlowConnectSocket.attempts), 6, "later addresses must still get a chance")

    def test_urllib_connections_use_the_deadline_connector(self) -> None:
        # Guards the http.client hook: if it stops working, sources can stall scans again.
        for url in ("http://dead.test/a", "https://dead.test/a"):
            with self.subTest(url=url), mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}), mock.patch.object(
                http_client, "connect", side_effect=ConnectionRefusedError()
            ) as connector:
                with self.assertRaises(OSError):
                    http_client.urlopen(Request(url), timeout=5, deadline=time.monotonic() + 5)
                connector.assert_called_once()

    def test_slow_drip_response_is_cut_off(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), DripHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            started = time.monotonic()
            with mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
                with self.assertRaises(TimeoutError):
                    resolver.fetch(f"http://127.0.0.1:{server.server_port}/", deadline=started + 0.5)
            self.assertLess(time.monotonic() - started, 3)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
