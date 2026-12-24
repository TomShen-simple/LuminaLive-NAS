"""urlopen with one overall deadline.

``urllib``'s ``timeout`` applies to every single socket operation, and
``socket.create_connection`` spends it again on every address of a host. A dead
CDN name with eight addresses therefore blocks for 8 x timeout, and one such
source is enough to stall a whole scan. Here all addresses, redirects and TLS
handshakes of a request share the same deadline.
"""
from __future__ import annotations

import http.client
import socket
import ssl
import time
from functools import lru_cache
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener


MIN_CONNECT_SECONDS = 1.0


def remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("overall deadline exceeded")
    return left


def connect(address: tuple[str, int], timeout: float, deadline: float, source_address=None) -> socket.socket:
    """Try every address of the host, sharing the time left between them."""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    last_error: OSError | None = None
    for index, (family, kind, proto, _, sockaddr) in enumerate(infos):
        left = remaining(deadline)
        share = max(MIN_CONNECT_SECONDS, left / (len(infos) - index))
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(min(timeout, left, share))
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            sock.settimeout(min(timeout, remaining(deadline)))
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    raise last_error or OSError("host has no usable address")


@lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    return context


def _connection_factory(connection_class, deadline: float):
    def build(host: str, **kwargs):
        connection = connection_class(host, **kwargs)
        connection._create_connection = (
            lambda address, timeout, source_address=None: connect(address, timeout, deadline, source_address)
        )
        return connection

    return build


class _DeadlineHTTPHandler(HTTPHandler):
    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline

    def http_open(self, req):
        return self.do_open(_connection_factory(http.client.HTTPConnection, self._deadline), req)


class _DeadlineHTTPSHandler(HTTPSHandler):
    def __init__(self, deadline: float) -> None:
        super().__init__(context=_ssl_context())
        self._deadline = deadline

    def https_open(self, req):
        return self.do_open(
            _connection_factory(http.client.HTTPSConnection, self._deadline), req, context=_ssl_context()
        )


def urlopen(request: Request, timeout: float, deadline: float):
    """Open ``request``; proxies from the environment keep working as in urllib."""
    opener = build_opener(_DeadlineHTTPHandler(deadline), _DeadlineHTTPSHandler(deadline))
    return opener.open(request, timeout=min(timeout, remaining(deadline)))


def read_chunks(response, limit: int, deadline: float):
    """Yield at most ``limit`` bytes, giving up once the deadline has passed."""
    # read1() returns after one network read, so a slow drip cannot hide in read().
    read = getattr(response, "read1", response.read)
    total = 0
    while total < limit:
        remaining(deadline)
        chunk = read(min(16_384, limit - total))
        if not chunk:
            return
        total += len(chunk)
        yield chunk
