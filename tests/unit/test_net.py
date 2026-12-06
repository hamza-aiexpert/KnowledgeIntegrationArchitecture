"""Host allow-lists (DNS-rebinding protection) for the API, MCP server and UI."""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.transport_security import TransportSecurityMiddleware

from open_context.net import allowed_hosts, mcp_transport_security, trusted_host_list


def test_defaults_are_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OC_ALLOWED_HOSTS", raising=False)
    assert allowed_hosts() == ["localhost", "127.0.0.1", "::1"]
    assert trusted_host_list() == ["localhost", "127.0.0.1", "[::1]"]


def test_extra_hosts_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC_ALLOWED_HOSTS", " api, UI ,,api")
    assert allowed_hosts() == ["localhost", "127.0.0.1", "::1", "api", "ui"]


@pytest.mark.parametrize("bad", ["*", "*.example.com", "evil host", "a/b", "-x"])
def test_wildcards_and_junk_are_rejected(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("OC_ALLOWED_HOSTS", bad)
    with pytest.raises(ValueError, match="OC_ALLOWED_HOSTS"):
        allowed_hosts()


def test_mcp_settings_accept_local_hosts_and_reject_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OC_ALLOWED_HOSTS", "mcp")
    settings = mcp_transport_security()
    assert settings.enable_dns_rebinding_protection
    mw = TransportSecurityMiddleware(settings)
    for ok in ("localhost:8001", "127.0.0.1:8001", "[::1]:8001", "mcp:8001", "localhost"):
        assert mw._validate_host(ok), ok
    for bad in ("evil.example:8001", "localhost.evil.example:8001", "127.0.0.1.nip.io:8001"):
        assert not mw._validate_host(bad), bad
    assert mw._validate_origin("http://localhost:3000")
    assert not mw._validate_origin("http://evil.example")


def test_mcp_run_always_passes_transport_security(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.server.mcpserver import MCPServer

    from open_context.mcp_server import server as srv

    seen: dict[str, Any] = {}

    def fake_run(self: MCPServer, transport: str, **kw: Any) -> None:
        seen.update(kw, transport=transport)

    monkeypatch.setattr(MCPServer, "run", fake_run)
    srv.run("http://api:8000", "streamable-http", host="0.0.0.0", port=8001)
    assert seen["transport"] == "streamable-http"
    assert seen["transport_security"].enable_dns_rebinding_protection
