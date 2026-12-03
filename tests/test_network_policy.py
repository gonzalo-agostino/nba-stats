import socket

import pytest


@pytest.mark.parametrize('host', ['api.the-odds-api.com', 'huggingface.co', 'aiplatform.googleapis.com', 'espn.com', 'nba.com', '8.8.8.8', '2001:4860:4860::8888'])
def test_external_dns_blocked(host):
    with pytest.raises(RuntimeError, match='External DNS'):
        socket.getaddrinfo(host, 443)


@pytest.mark.parametrize('method', ['connect', 'connect_ex'])
def test_direct_ip_blocked(method):
    with socket.socket() as sock, pytest.raises(RuntimeError, match='External network'):
        getattr(sock, method)(('8.8.8.8', 443))


def test_udp_blocked():
    with socket.socket(type=socket.SOCK_DGRAM) as sock, pytest.raises(RuntimeError, match='External network'):
        sock.sendto(b'test', ('8.8.8.8', 53))


def test_loopback_allowed():
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        server.listen()
        with socket.create_connection(server.getsockname(), timeout=1):
            connection, _ = server.accept()
            connection.close()
