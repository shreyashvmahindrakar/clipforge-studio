"""Pinned-IP, redirect-free HTTP fetcher for authorised HLS media."""
import http.client
import ipaddress
import socket
from urllib.parse import urlsplit

from app.config import get_settings


class RemoteSourceError(ValueError):
    pass


def validate_hls_url(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    settings = get_settings()
    allowed_hosts = {host.strip().lower() for host in settings.source_hosts.split(",") if host.strip()}
    if parsed.username or parsed.password or parsed.fragment:
        raise RemoteSourceError("Credentials and fragments are not allowed in source URLs")
    host = (parsed.hostname or "").lower()
    if not host or host not in allowed_hosts:
        raise RemoteSourceError("Source host is not in CLIPFORGE_SOURCE_HOSTS")
    if parsed.scheme == "https":
        port = parsed.port or 443
        if port != 443 and not settings.allow_private_test_sources:
            raise RemoteSourceError("Only the standard HTTPS port is supported")
    elif parsed.scheme == "http" and settings.allow_private_test_sources:
        port = parsed.port or 80
    else:
        raise RemoteSourceError("Only HTTPS HLS is supported")
    if not parsed.path.lower().endswith(".m3u8"):
        raise RemoteSourceError("Source URL must point to an HLS playlist")
    return host, port


def _resolved_address(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RemoteSourceError(f"Could not resolve source host: {exc}") from exc
    addresses = [item[4][0] for item in infos]
    if not addresses:
        raise RemoteSourceError("Source host has no address")
    if not get_settings().allow_private_test_sources and any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise RemoteSourceError("Source host resolves to a private or reserved address")
    return addresses[0]


class SafeHttpClient:
    def __init__(self, origin_url: str):
        self.host, self.port = validate_hls_url(origin_url)
        self.scheme = urlsplit(origin_url).scheme

    def get(self, url: str, max_bytes: int) -> bytes:
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() != self.host or parsed.scheme != self.scheme or (parsed.port or (443 if self.scheme == "https" else 80)) != self.port:
            raise RemoteSourceError("HLS content must remain on the authorised source origin")
        if parsed.username or parsed.password or parsed.fragment:
            raise RemoteSourceError("Invalid HLS content URL")
        address = _resolved_address(self.host, self.port)
        connection_type = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(self.host, self.port, timeout=10)
        # Keep TLS verification and SNI on the hostname while connecting only to the validated IP.
        connection._create_connection = lambda *_args, **_kwargs: socket.create_connection((address, self.port), timeout=10)
        try:
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request("GET", target, headers={"User-Agent": "ClipForgeStudio/0.2", "Accept": "*/*"})
            response = connection.getresponse()
            if response.status != 200:
                raise RemoteSourceError(f"HLS request returned HTTP {response.status}")
            if response.length is not None and response.length > max_bytes:
                raise RemoteSourceError("HLS response exceeds size limit")
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise RemoteSourceError("HLS response exceeds size limit")
            return body
        except (OSError, http.client.HTTPException) as exc:
            raise RemoteSourceError(f"HLS request failed: {exc}") from exc
        finally:
            connection.close()
