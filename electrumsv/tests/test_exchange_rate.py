from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from electrumsv.exchange_rate import ExchangeBase


class FakeProxy:
    def __init__(self, kind, username='', password=''):
        self._kind = kind
        self._username = username
        self._password = password

    def kind(self):
        return self._kind

    def host(self):
        return '127.0.0.1'

    def port(self):
        return 9050

    def username(self):
        return self._username

    def password(self):
        return self._password


def test_get_json_without_proxy(monkeypatch):
    response = Mock()
    response.json.return_value = {'rate': 123}
    request = Mock(return_value=response)

    monkeypatch.setattr('electrumsv.exchange_rate.requests.request', request)

    exchange = ExchangeBase()
    result = exchange.get_json('example.com', '/api/rates')

    assert result == {'rate': 123}
    request.assert_called_once_with(
        'GET',
        'https://example.com/api/rates',
        headers={'User-Agent': 'ElectrumSV'},
        timeout=10,
    )
    response.raise_for_status.assert_called_once()


@pytest.mark.parametrize(
    ('kind', 'scheme'),
    [
        ('SOCKS4', 'socks4a'),
        ('SOCKS5', 'socks5h'),
    ],
)
def test_get_json_uses_configured_proxy(monkeypatch, kind, scheme):
    response = Mock()
    response.json.return_value = {'rate': 123}
    request = Mock(return_value=response)

    monkeypatch.setattr('electrumsv.exchange_rate.requests.request', request)

    proxy = FakeProxy(kind)
    network = SimpleNamespace(proxy=proxy)
    exchange = ExchangeBase(network)

    result = exchange.get_json('example.com', '/api/rates')

    assert result == {'rate': 123}
    request.assert_called_once_with(
        'GET',
        'https://example.com/api/rates',
        headers={'User-Agent': 'ElectrumSV'},
        timeout=10,
        proxies={
            'http': f'{scheme}://127.0.0.1:9050',
            'https': f'{scheme}://127.0.0.1:9050',
        },
    )


def test_get_json_escapes_proxy_credentials(monkeypatch):
    response = Mock()
    response.json.return_value = {'rate': 123}
    request = Mock(return_value=response)

    monkeypatch.setattr('electrumsv.exchange_rate.requests.request', request)

    proxy = FakeProxy('SOCKS5', 'user@name', 'p@ss:word')
    network = SimpleNamespace(proxy=proxy)
    exchange = ExchangeBase(network)

    exchange.get_json('example.com', '/api/rates')

    assert request.call_args.kwargs['proxies'] == {
        'http': 'socks5h://user%40name:p%40ss%3Aword@127.0.0.1:9050',
        'https': 'socks5h://user%40name:p%40ss%3Aword@127.0.0.1:9050',
    }


def test_get_json_rejects_unsupported_proxy_type(monkeypatch):
    request = Mock()
    monkeypatch.setattr('electrumsv.exchange_rate.requests.request', request)

    proxy = FakeProxy('HTTP')
    network = SimpleNamespace(proxy=proxy)
    exchange = ExchangeBase(network)

    with pytest.raises(ValueError, match='Unsupported exchange-rate proxy type'):
        exchange.get_json('example.com', '/api/rates')

    request.assert_not_called()
