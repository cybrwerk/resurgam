"""Outbound HTTP for notification channels (ADR 0038).

A channel a customer admin set up may only reach public addresses over
HTTPS (`UrlPolicy.PUBLIC_ONLY`): the appliance itself makes the call, so
an unrestricted URL would let a customer probe the operator's management
network (PVE/PBS APIs, the appliance's own services).

The check runs where the connection is made, not on the URL text: the
transport's network backend resolves the host, refuses the connection if
any resolved address is not public, and connects to the checked address.
A DNS answer that changes between "validate" and "connect" (rebinding)
therefore cannot slip through. TLS still verifies the certificate against
the host name from the URL. Redirects are never followed, and proxy
settings from the environment are ignored, for every channel.
"""

from __future__ import annotations

import ipaddress
import socket
import typing
from urllib.parse import urlsplit

import httpcore
import httpx

from resurgam_api.version import running_version

REQUEST_TIMEOUT_SECONDS = 10.0


class TargetNotAllowedError(Exception):
    """The URL or the address it resolves to is not allowed for this channel."""


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url_shape(url: str, *, public_only: bool) -> None:
    """Static checks before anything is stored or sent. Raises
    `TargetNotAllowedError` with a message fit for the operator."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise TargetNotAllowedError("The URL must start with https:// (or http://) and name a host.")
    if parts.username or parts.password:
        raise TargetNotAllowedError("Credentials in the URL are not supported; use the token field.")
    if public_only:
        if parts.scheme != "https":
            raise TargetNotAllowedError("Only https:// URLs are allowed for channels a customer admin sets up.")
        host = parts.hostname
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None and not is_public_address(host):
            raise TargetNotAllowedError(
                f"{host} is not a public address. Ask a platform admin to set up channels to internal systems."
            )
        if host.lower() == "localhost" or host.lower().endswith((".localhost", ".local", ".internal")):
            raise TargetNotAllowedError(
                f"{host} is not a public host. Ask a platform admin to set up channels to internal systems."
            )


def display_target(url: str) -> str:
    """scheme://host[:port] -- what the UI may show without leaking the
    secret path of a Teams/Slack webhook URL."""
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname}{port}"


class _PublicOnlyBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self._inner = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise httpcore.ConnectError(f"cannot resolve {host}: {exc}") from exc
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        blocked = [a for a in addresses if not is_public_address(a)]
        if blocked or not addresses:
            raise httpcore.ConnectError(
                f"{host} resolves to {', '.join(blocked) or 'nothing'}, which is not a public address"
            )
        last: Exception | None = None
        for address in addresses:
            try:
                return self._inner.connect_tcp(address, port, timeout, local_address, socket_options)
            except httpcore.ConnectError as exc:
                last = exc
        raise last or httpcore.ConnectError(f"cannot connect to {host}")

    def connect_unix_socket(self, *args: typing.Any, **kwargs: typing.Any) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("unix sockets are not allowed")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _PublicOnlyTransport(httpx.HTTPTransport):
    def __init__(self) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=_PublicOnlyBackend(),
        )


def make_client(*, public_only: bool) -> httpx.Client:
    transport = _PublicOnlyTransport() if public_only else httpx.HTTPTransport(trust_env=False)
    return httpx.Client(
        transport=transport,
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": f"RESURGAM/{running_version()} notifications"},
    )
