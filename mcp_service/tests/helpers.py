"""Shared helpers for the mcp_service suite (W4).

Secrets discipline (plan_contract.md §7): ``MCP_SERVICE_SECRET`` is read from
the container env and is NEVER printed, logged, or echoed into an artifact.
"""

from __future__ import annotations

import importlib
import os

LIVE_BASE_URL = os.environ.get("MCP_TEST_BASE_URL", "http://localhost:8003")

# D6-class marker scan, W4 subset: substrings that must NEVER appear in a
# client-visible body (/health, auth-error bodies). Lowercase compare.
FORBIDDEN_MARKERS = (
    "django",
    "fastmcp",
    "uvicorn",
    "postgres",
    "redis",
    "python",
    "mcp_service",
    "celery",
    "traceback",
    "8000",
)


def seam_secret() -> str:
    """The real MCP_SERVICE_SECRET from the container env (value never printed)."""
    secret = os.environ.get("MCP_SERVICE_SECRET", "")
    assert secret, "MCP_SERVICE_SECRET must be set in the mcp_service container env"
    return secret


def reload_config_with(env: dict[str, str | None]):
    """Reload ``mcp_service.config`` under a temporary environment and return
    the reloaded ``settings`` object.

    The module validates the secret AT IMPORT (refuse-to-boot), so config
    tests reload it with mutated env. The finally block ALWAYS restores the
    real env AND reloads again — a test must never poison the module state
    for later imports (auth/app read it at their own import).
    """
    import mcp_service.config as config_mod

    saved = {key: os.environ.get(key) for key in env}
    try:
        for key, value in env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(config_mod)
        return config_mod.settings
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(config_mod)


def assert_no_internal_markers(text: str, context: str) -> None:
    lowered = text.lower()
    for marker in FORBIDDEN_MARKERS:
        assert marker not in lowered, (
            f"{context}: internal marker {marker!r} leaked into a client-visible body: {text!r}"
        )


async def list_registered_tools(server):
    """Enumerate a server's registered tools WITHOUT per-token auth filtering.

    ``list_tools(run_middleware=False)`` still applies component ``auth=``
    checks, and outside an HTTP request there is no access token in scope —
    every auth-gated tool would filter to nothing. The framework's own
    documented skip path is the STDIO transport ("STDIO trusts the local
    execution environment"), so the enumeration briefly sets the transport
    contextvar — local, in-process, exactly the trusted-environment case
    that flag exists for."""
    from fastmcp.server.context import _current_transport

    token = _current_transport.set("stdio")
    try:
        return list(await server.list_tools(run_middleware=False))
    finally:
        _current_transport.reset(token)
