import http.client
import ssl
from urllib.parse import quote
from xmlrpc.client import SafeTransport

import socks

from electrumsv.app_state import app_state
from electrumsv.network import SVProxy


def get_proxy_settings():
    proxy = app_state.config.get("proxy", None)

    if proxy is None:
        return None

    if isinstance(proxy, str):
        proxy = SVProxy.from_string(proxy)

        if proxy is None:
            raise ValueError("Configured proxy could not be parsed")

    kind = proxy.kind().upper()
    if kind not in ("SOCKS4", "SOCKS5"):
        raise ValueError(f"Unsupported proxy type: {kind}")

    return {
        "kind": kind,
        "host": str(proxy.host()),
        "port": int(proxy.port()),
        "username": proxy.username() or None,
        "password": proxy.password() or None,
    }


def requests_proxy_urls(proxy):
    if proxy is None:
        return None

    scheme = {
        "SOCKS4": "socks4a",
        "SOCKS5": "socks5h",
    }[proxy["kind"]]

    auth = ""
    if proxy["username"]:
        username = quote(proxy["username"], safe="")
        password = quote(proxy["password"] or "", safe="")
        auth = f"{username}:{password}@"

    url = f'{scheme}://{auth}{proxy["host"]}:{proxy["port"]}'
    return {"http": url, "https": url}


def create_proxy_socket(destination, proxy, timeout=None):
    proxy_type = {
        "SOCKS4": socks.SOCKS4,
        "SOCKS5": socks.SOCKS5,
    }[proxy["kind"]]

    return socks.create_connection(
        destination,
        timeout=timeout,
        proxy_type=proxy_type,
        proxy_addr=proxy["host"],
        proxy_port=proxy["port"],
        proxy_rdns=True,
        proxy_username=proxy["username"],
        proxy_password=proxy["password"],
    )


class SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, proxy, timeout=None, context=None, **kwargs):
        super().__init__(host, timeout=timeout, context=context, **kwargs)
        self._proxy = proxy

    def connect(self):
        sock = create_proxy_socket(
            (self.host, self.port),
            self._proxy,
            self.timeout,
        )
        if self.timeout is not None:
            sock.settimeout(self.timeout)

        self.sock = self._context.wrap_socket(
            sock,
            server_hostname=self.host,
        )


class SocksSafeTransport(SafeTransport):
    def __init__(self, proxy, **kwargs):
        super().__init__(**kwargs)
        self._proxy = proxy

    def make_connection(self, host):
        if self._connection and host == self._connection[0]:
            return self._connection[1]

        chost, self._extra_headers, x509 = self.get_host_info(host)
        connection = SocksHTTPSConnection(
            chost,
            self._proxy,
            context=self.context or ssl.create_default_context(),
            **(x509 or {}),
        )
        self._connection = host, connection
        return connection


def proxy_request(method, url, **kwargs):
    import requests

    proxy = get_proxy_settings()

    if proxy is None:
        return requests.request(method, url, **kwargs)

    # Ignore environment proxy exclusions when an application proxy
    # is configured. Never allow a direct connection as a fallback.
    with requests.Session() as session:
        session.trust_env = False
        kwargs["proxies"] = requests_proxy_urls(proxy)
        return session.request(method, url, **kwargs)
