"""Shared test setup: no test may reach the real internet.

One guard for the whole session (autouse, session scope): TCP/UDP connect, UDP sendto and
DNS lookups are refused for anything but loopback; Unix sockets (the fake plugin manager)
are allowed. Tests that patch socket.getaddrinfo themselves (test_net) do so on top of it
and get it back afterwards.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

_LOCAL_NAMES = {"localhost", "localhost.", "ip6-localhost"}


class NetworkBlocked(OSError):
    pass


def _local_host(host) -> bool:
    if host is None:
        return True   # getaddrinfo(None, port): the wildcard/loopback address
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _local(sock: socket.socket, address) -> bool:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return True   # AF_UNIX
    return isinstance(address, tuple) and bool(address) and _local_host(address[0])


def _refuse(what) -> NetworkBlocked:
    return NetworkBlocked(f"tests must not use the network ({what})")


@pytest.fixture(autouse=True, scope="session")
def _no_internet():
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    real_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        if not _local(self, address):
            raise _refuse(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        if not _local(self, address):
            raise _refuse(address)
        return real_connect_ex(self, address)

    def sendto(self, data, *args):
        # sendto(data, address) or sendto(data, flags, address)
        if args and not _local(self, args[-1]):
            raise _refuse(args[-1])
        return real_sendto(self, data, *args)

    def getaddrinfo(host, *args, **kwargs):
        if not _local_host(host):
            raise socket.gaierror(socket.EAI_NONAME, f"tests must not resolve {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", connect)
        mp.setattr(socket.socket, "connect_ex", connect_ex)
        mp.setattr(socket.socket, "sendto", sendto)
        mp.setattr(socket, "getaddrinfo", getaddrinfo)
        yield
