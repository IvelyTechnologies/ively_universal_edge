"""Strict cloud URL validation and non-destructive reachability checks."""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import requests

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
    r"(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$"
)


class CloudURLError(ValueError):
    """Raised when a cloud URL fails strict validation."""


@dataclass(frozen=True)
class CloudURL:
    """Normalized cloud endpoint used by provisioning."""

    raw: str
    scheme: str
    host: str
    port: Optional[int] = None

    @property
    def host_header(self) -> str:
        if self.port:
            return f"{self.host}:{self.port}"
        return self.host

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host_header}"


@dataclass(frozen=True)
class ReachabilityResult:
    ok: bool
    url: str
    status_code: Optional[int] = None
    error: Optional[str] = None


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if host.lower() == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return bool(_HOSTNAME_RE.match(host))


def parse_and_validate_cloud_url(raw: str, *, default_scheme: str = "https") -> CloudURL:
    """
    Validate a cloud URL for provisioning.

    Accepts:
      - http(s)://host[:port][/...]
      - bare hostname or IP (optional :port) — scheme defaults to ``default_scheme``

    Rejects missing/invalid schemes, empty hosts, and malformed hostnames.
    Path/query fragments are ignored; only scheme+host(+port) matter for edge config.
    """
    text = (raw or "").strip()
    if not text:
        raise CloudURLError("Cloud URL is required")

    if "://" in text:
        parsed = urlparse(text)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise CloudURLError(
                f"Cloud URL scheme must be http or https (got {scheme!r})"
            )
        host = (parsed.hostname or "").strip()
        if not host:
            raise CloudURLError("Cloud URL is missing a host")
        if not _is_valid_hostname(host):
            raise CloudURLError(f"Cloud URL host is invalid: {host!r}")
        return CloudURL(raw=text, scheme=scheme, host=host, port=parsed.port)

    # Bare host / host:port — require a valid host; invent https for probes.
    if "/" in text or "?" in text or "#" in text or " " in text:
        raise CloudURLError(
            "Cloud URL without a scheme must be a hostname or IP "
            "(optionally with :port), not a path"
        )

    host_part = text
    port: Optional[int] = None
    if text.count(":") == 1:
        host_part, port_s = text.rsplit(":", 1)
        if not port_s.isdigit():
            raise CloudURLError(f"Cloud URL port is invalid: {port_s!r}")
        port = int(port_s)
        if not (1 <= port <= 65535):
            raise CloudURLError(f"Cloud URL port out of range: {port}")
    elif text.count(":") > 1:
        # Likely an IPv6 literal without brackets/scheme — require URL form.
        try:
            ipaddress.IPv6Address(text)
        except ValueError as exc:
            raise CloudURLError(
                "IPv6 cloud URLs must use http(s)://[addr] or http(s)://[addr]:port"
            ) from exc
        host_part = text

    host_part = host_part.strip().strip("[]")
    if not host_part:
        raise CloudURLError("Cloud URL is missing a host")
    if not _is_valid_hostname(host_part):
        raise CloudURLError(f"Cloud URL host is invalid: {host_part!r}")

    scheme = (default_scheme or "https").lower()
    if scheme not in ("http", "https"):
        raise CloudURLError("default_scheme must be http or https")
    return CloudURL(raw=text, scheme=scheme, host=host_part, port=port)


def check_cloud_url_reachable(
    cloud: CloudURL | str,
    *,
    timeout: float = 5.0,
    session: Optional[requests.Session] = None,
) -> ReachabilityResult:
    """
    Non-destructive reachability probe.

    Issues a GET to the cloud root (follows redirects). Any HTTP response
    (including 4xx/5xx) counts as reachable — connection errors do not.
    """
    if isinstance(cloud, str):
        cloud = parse_and_validate_cloud_url(cloud)

    timeout = max(0.5, float(timeout))
    schemes = [cloud.scheme]
    other = "http" if cloud.scheme == "https" else "https"
    if other not in schemes:
        schemes.append(other)

    http = session or requests.Session()
    last_error = "unreachable"
    last_url = cloud.base_url

    for scheme in schemes:
        url = f"{scheme}://{cloud.host_header}/"
        last_url = url
        try:
            response = http.get(url, timeout=timeout, allow_redirects=True)
            return ReachabilityResult(
                ok=True,
                url=url,
                status_code=response.status_code,
                error=None,
            )
        except requests.RequestException as exc:
            last_error = str(exc) or exc.__class__.__name__
            continue
        except OSError as exc:
            last_error = str(exc) or exc.__class__.__name__
            continue

    return ReachabilityResult(ok=False, url=last_url, status_code=None, error=last_error)


def check_basic_network(*, timeout: float = 3.0) -> tuple[bool, str]:
    """Cheap connectivity check via DNS + TCP to a public resolver."""
    timeout = max(0.5, float(timeout))
    try:
        socket.setdefaulttimeout(timeout)
        socket.getaddrinfo("1.1.1.1", 443, proto=socket.IPPROTO_TCP)
        with socket.create_connection(("1.1.1.1", 443), timeout=timeout):
            return True, "Outbound TCP connectivity OK"
    except OSError as exc:
        return False, f"Network connectivity check failed: {exc}"
