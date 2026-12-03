"""Offline test policy, installed before test modules are imported."""
import ipaddress
import os
import socket

import pytest

for key in ('HF_DATASET_REPO', 'HF_TOKEN', 'THE_ODDS_API_KEY', 'GOOGLE_CLOUD_PROJECT', 'GOOGLE_APPLICATION_CREDENTIALS'):
    os.environ[key] = ''
os.environ['APP_ENV'] = 'test'
os.environ['LANGSMITH_TRACING'] = 'false'


def allowed(host):
    if host in (None, 'localhost'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_patch = pytest.MonkeyPatch()


def guard(original):
    def checked(sock, address, *args, **kwargs):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not allowed(address[0]):
            raise RuntimeError('External network forbidden by test policy')
        return original(sock, address, *args, **kwargs)
    return checked


for method in ('connect', 'connect_ex', 'sendto'):
    original = getattr(socket.socket, method)
    if method == 'sendto':
        def sendto(sock, data, *args, _original=original):
            address = args[-1]
            if not allowed(address[0]):
                raise RuntimeError('External network forbidden by test policy')
            return _original(sock, data, *args)
        _patch.setattr(socket.socket, method, sendto)
    else:
        _patch.setattr(socket.socket, method, guard(original))
_lookup = socket.getaddrinfo


def lookup(host, *args, **kwargs):
    if not allowed(host):
        raise RuntimeError('External DNS forbidden by test policy')
    return _lookup(host, *args, **kwargs)


_patch.setattr(socket, 'getaddrinfo', lookup)


def pytest_unconfigure(config):
    _patch.undo()


def pytest_collection_modifyitems(items):
    for item in items:
        name = item.path.stem
        groups = {'unit'}
        if any(word in name for word in ('history', 'storage', 'ingestion', 'paper_trading')):
            groups = {'integration', 'persistence'}
        if name in ('test_security', 'test_network_policy'):
            groups.add('security')
        if name in ('test_client_contract', 'test_api', 'test_paper_trading_temporal_integrity'):
            groups.update(('integration', 'contract'))
        if name in ('test_ml_pipeline', 'test_leakage', 'test_simulator'):
            groups.add('ml')
        for group in groups:
            item.add_marker(getattr(pytest.mark, group))
