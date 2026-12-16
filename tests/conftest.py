"""Shared test setup: no test may reach the real internet."""

from __future__ import annotations

import ipaddress
import socket

import pytest

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _local(sock: socket.socket, address) -> bool:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return True   # AF_UNIX: the fake plugin manager
    try:
        return ipaddress.ip_address(address[0]).is_loopback
    except ValueError:
        return address[0] == "localhost"


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    """Refuse connections to anything but loopback and Unix sockets."""

    def connect(self, address):
        if not _local(self, address):
            raise OSError("tests must not use the network")
        return _real_connect(self, address)

    def connect_ex(self, address):
        if not _local(self, address):
            raise OSError("tests must not use the network")
        return _real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
