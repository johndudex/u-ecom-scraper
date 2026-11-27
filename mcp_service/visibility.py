"""Per-token tool visibility (arch §3.2; contract §7 D3 row).

Two cooperating layers, ONE source of truth — ``token.claims["enabled_tools"]``
intersected with the served catalog (stale names degrade to "not enabled",
never to an error or a leak):

* ``enabled_tools_check`` — the component-level ``auth=`` check. Verified
  against the installed fastmcp 4.2.6: a failing check hides the component
  from ``tools/list`` per request (stateless re-auth makes filtering
  inherently per-request — exactly D3's interleaved two-token shape).
* ``ToolVisibilityMiddleware`` — the CALL-path guard. The native
  component-auth failure surfaces as ``Unknown tool: '<requested name>'``
  (server.py:_get_tool returns None for both unknown and unauthorized, and
  call_tool raises with the name embedded) — same code and shape for both
  cases, but the echoed name makes the two raw bodies differ, which fails
  D3's byte-identity bar. This middleware closes that gap the pre-agreed
  way (arch §3.2's named fallback, PrivateToolFilter pattern): disabled
  AND unknown names alike are denied with ONE fixed, name-free error, so
  the captured bodies are byte-identical by construction. It sits INSIDE
  the usage middleware, so denied attempts are still accounted
  (authz_denied vs tool_error — the same served-name test this module
  exports).

LOG DISCIPLINE: no logger calls — nothing here touches credential
material, and the standing rule stays uniform.
"""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthContext
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

# Fixed, name-free not-found text: the ONE body a denied tools/call ever
# produces, whether the name is disabled-for-this-token or never existed.
# Client-safe by construction (D6 vocabulary checked by test_leakage_d6).
TOOL_NOT_FOUND_MESSAGE = "Unknown tool."


def enabled_tools_for(token: Any) -> set[str]:
    """The token's enabled tool names (claims) ∩ the served catalog."""
    if token is None:
        return set()
    claims = getattr(token, "claims", None) or {}
    enabled = claims.get("enabled_tools") or []
    if not isinstance(enabled, (list, tuple, set)):
        return set()
    from .tools import CATALOG_META

    return {name for name in enabled if name in CATALOG_META}


def tool_enabled_for(token: Any, name: str) -> bool:
    return name in enabled_tools_for(token)


def enabled_tools_check(ctx: AuthContext) -> bool:
    """Component ``auth=`` check (arch §3.2):
    ``ctx.component.name in ctx.token.claims["enabled_tools"]``."""
    if ctx.token is None:
        return False
    return ctx.component.name in enabled_tools_for(ctx.token)


class ToolNotFoundError(ToolError):
    """Raised for BOTH disabled-for-token and unknown tool names — one fixed
    client-safe message, no existence oracle (contract §7)."""


class ToolVisibilityMiddleware(Middleware):
    """D3 byte-identity guard on the tools/call path.

    ``on_call_tool`` denies — before ``call_next`` — any name that is not a
    served tool or is not enabled for the current token, with the fixed
    name-free ``TOOL_NOT_FOUND_MESSAGE``. Served-and-enabled names pass
    through untouched (invalid-argument errors etc. keep the framework's
    own handling; those carry no existence information — the client may
    call that tool, so nothing is disclosed)."""

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        name = context.message.name
        if not tool_enabled_for(get_access_token(), name):
            raise ToolNotFoundError(TOOL_NOT_FOUND_MESSAGE)
        return await call_next(context)
