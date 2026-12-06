"""Host-header allow-lists for the HTTP services (API, MCP, UI).

Identity is a demo identity, not authentication, so the services must only be
reachable by the operator. Besides binding to localhost (the Docker ports are
published on 127.0.0.1 only), every HTTP service rejects requests whose
``Host`` header is not allowed. That blocks DNS-rebinding attacks, where a web
page the user visits re-points its own domain at 127.0.0.1 and then reads the
local service as "same origin".

Allowed: ``localhost``, ``127.0.0.1``, ``::1`` and the extra host names in
``OC_ALLOWED_HOSTS`` (comma-separated, e.g. ``api`` for the API's Docker
service name).
"""

from __future__ import annotations

import os
import re

from mcp.server.transport_security import TransportSecuritySettings

DEFAULT_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1", "::1")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")


def allowed_hosts() -> list[str]:
    """Default local hosts plus validated names from ``OC_ALLOWED_HOSTS``."""
    extra = [h.strip().lower() for h in os.environ.get("OC_ALLOWED_HOSTS", "").split(",")]
    for host in extra:
        if host and (host == "*" or not _HOST_RE.fullmatch(host)):
            raise ValueError(f"invalid host in OC_ALLOWED_HOSTS: {host!r} (wildcards not allowed)")
    return list(dict.fromkeys([*DEFAULT_HOSTS, *(h for h in extra if h)]))


def _with_brackets(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def trusted_host_list() -> list[str]:
    """Host names for Starlette's ``TrustedHostMiddleware`` (which ignores ports)."""
    return [_with_brackets(h) for h in allowed_hosts()]


def mcp_transport_security() -> TransportSecuritySettings:
    """DNS-rebinding protection for the MCP server, on whatever interface it binds.

    The MCP SDK only enables this automatically when binding to localhost; in a
    container the server binds 0.0.0.0, so it is always set explicitly here.
    """
    hosts = [_with_brackets(h) for h in allowed_hosts()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[*hosts, *(f"{h}:*" for h in hosts)],
        allowed_origins=[o for h in hosts for o in (f"http://{h}", f"http://{h}:*")],
    )
