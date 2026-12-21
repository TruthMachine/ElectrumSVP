from unittest import mock

import pytest

from electrumsv import proxy_utils


@pytest.fixture
def proxy_settings():
    return {
        "kind": "SOCKS5",
        "host": "127.0.0.1",
        "port": 9050,
        "username": None,
        "password": None,
    }


def test_get_proxy_settings_rejects_invalid_legacy_proxy(monkeypatch):
    app_state_mock = mock.Mock()
    app_state_mock.config.get.return_value = "not-a-valid-proxy"
    monkeypatch.setattr(proxy_utils, "app_state", app_state_mock)

    with pytest.raises(ValueError, match="could not be parsed"):
        proxy_utils.get_proxy_settings()


@pytest.mark.parametrize("kind, scheme", [
    ("SOCKS4", "socks4a"),
    ("SOCKS5", "socks5h"),
])
def test_requests_proxy_urls(kind, scheme, proxy_settings):
    proxy_settings["kind"] = kind

    expected = f"{scheme}://127.0.0.1:9050"
    assert proxy_utils.requests_proxy_urls(proxy_settings) == {
        "http": expected,
        "https": expected,
    }


def test_requests_proxy_urls_escapes_credentials(proxy_settings):
    proxy_settings["username"] = "user@name"
    proxy_settings["password"] = "p@ss:word/"

    result = proxy_utils.requests_proxy_urls(proxy_settings)

    assert result["https"] == (
        "socks5h://user%40name:p%40ss%3Aword%2F@127.0.0.1:9050"
    )


def test_requests_proxy_urls_without_proxy():
    assert proxy_utils.requests_proxy_urls(None) is None


def test_proxy_request_uses_direct_request_when_proxy_disabled(monkeypatch):
    monkeypatch.setattr(proxy_utils, "get_proxy_settings", lambda: None)

    request = mock.Mock(return_value="response")
    monkeypatch.setattr("requests.request", request)

    result = proxy_utils.proxy_request("GET", "https://example.com")

    assert result == "response"
    request.assert_called_once_with("GET", "https://example.com")


def test_proxy_request_uses_configured_proxy(monkeypatch, proxy_settings):
    monkeypatch.setattr(proxy_utils, "get_proxy_settings",
        lambda: proxy_settings)

    session = mock.MagicMock()
    session.request.return_value = "response"

    session_context = mock.MagicMock()
    session_context.__enter__.return_value = session
    monkeypatch.setattr("requests.Session", lambda: session_context)

    result = proxy_utils.proxy_request("GET", "https://example.com")

    assert result == "response"
    assert session.trust_env is False
    session.request.assert_called_once_with(
        "GET",
        "https://example.com",
        proxies=proxy_utils.requests_proxy_urls(proxy_settings),
    )


def test_proxy_request_does_not_fall_back_to_direct(monkeypatch, proxy_settings):
    monkeypatch.setattr(proxy_utils, "get_proxy_settings",
        lambda: proxy_settings)

    session = mock.MagicMock()
    session.request.side_effect = RuntimeError("proxy unavailable")

    session_context = mock.MagicMock()
    session_context.__enter__.return_value = session
    monkeypatch.setattr("requests.Session", lambda: session_context)

    direct_request = mock.Mock()
    monkeypatch.setattr("requests.request", direct_request)

    with pytest.raises(RuntimeError, match="proxy unavailable"):
        proxy_utils.proxy_request("GET", "https://example.com")

    direct_request.assert_not_called()
