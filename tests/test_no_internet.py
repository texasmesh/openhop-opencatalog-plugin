"""The session-wide guard in conftest.py: nothing in the test run reaches the internet."""

import socket

import pytest


def test_dns_for_public_names_is_refused():
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("api.github.com", 443)


def test_tcp_connect_to_a_public_address_is_refused():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(OSError, match="must not use the network"):
            s.connect(("140.82.112.5", 443))
        with pytest.raises(OSError, match="must not use the network"):
            s.connect_ex(("140.82.112.5", 443))


@pytest.mark.parametrize("args", [(("8.8.8.8", 53),), (0, ("8.8.8.8", 53))])
def test_udp_sendto_a_public_address_is_refused(args):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        with pytest.raises(OSError, match="must not use the network"):
            s.sendto(b"x", *args)


def test_loopback_still_works():
    assert socket.getaddrinfo("localhost", 80)
    assert socket.getaddrinfo("127.0.0.1", 80)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        rx.bind(("127.0.0.1", 0))
        tx.sendto(b"ping", rx.getsockname())
        assert rx.recv(4) == b"ping"
