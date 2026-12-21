from unittest import mock

from electrumsv.gui.qt import cosigner_pool


def test_cosigner_request_without_proxy(monkeypatch):
    monkeypatch.setattr(cosigner_pool, "get_proxy_settings", lambda: None)

    server = mock.MagicMock()
    server.__enter__.return_value = server
    server.get.return_value = "message"

    server_proxy = mock.Mock(return_value=server)
    monkeypatch.setattr(cosigner_pool, "ServerProxy", server_proxy)

    result = cosigner_pool.cosigner_request("get", "keyhash")

    assert result == "message"
    server_proxy.assert_called_once_with(
        "https://cosigner.electrum.org/",
        allow_none=True,
        transport=None,
    )
    server.get.assert_called_once_with("keyhash")
    server.__exit__.assert_called_once()


def test_cosigner_request_with_proxy(monkeypatch):
    proxy = {"kind": "SOCKS5", "host": "127.0.0.1", "port": 9050,
             "username": None, "password": None}
    monkeypatch.setattr(cosigner_pool, "get_proxy_settings", lambda: proxy)

    transport = mock.Mock()
    transport_class = mock.Mock(return_value=transport)
    monkeypatch.setattr(cosigner_pool, "SocksSafeTransport", transport_class)

    server = mock.MagicMock()
    server.__enter__.return_value = server
    server.put.return_value = True

    server_proxy = mock.Mock(return_value=server)
    monkeypatch.setattr(cosigner_pool, "ServerProxy", server_proxy)

    result = cosigner_pool.cosigner_request("put", "keyhash", "message")

    assert result is True
    transport_class.assert_called_once_with(proxy)
    server_proxy.assert_called_once_with(
        "https://cosigner.electrum.org/",
        allow_none=True,
        transport=transport,
    )
    server.put.assert_called_once_with("keyhash", "message")
    server.__exit__.assert_called_once()
