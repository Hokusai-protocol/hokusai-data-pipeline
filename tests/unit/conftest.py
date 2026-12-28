"""Unit tests must not reach the network.

Several unit tests drive the real auth middleware. When a test forgot to stub
it, the request went to the production auth service, because that is the
default ``HOKUSAI_AUTH_SERVICE_URL``. Each CI run left 29 rejected calls there.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(str(host).split("%", 1)[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch):
    """Refuse non-loopback connections, and fail tests that tried production.

    The refusal is an ``OSError``, so code under test sees an ordinary network
    failure. Application code often catches that, so attempts on our own public
    hosts are also reported when the test finishes.
    """
    attempts: list[str] = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def refuse(host: object) -> None:
        attempts.append(str(host))
        raise ConnectionRefusedError(f"unit tests may not connect to {host!r}")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not _is_local(host):
            refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def guard(real):
        def guarded(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address[0]):
                refuse(address[0])
            return real(self, address)

        return guarded

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guard(real_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(real_connect_ex))

    yield

    production = sorted({host for host in attempts if host.endswith("hokus.ai")})
    if production:
        pytest.fail(f"unit test called production: {', '.join(production)}. Stub the client.")
