"""Token-keyed rate limiting at the MCP layer (arch §6 "Rate abuse" row; W6).

fastmcp's ``RateLimitingMiddleware`` provides the token-bucket machinery;
this module adapts it to THIS service's identity model:

* ``get_client_id`` resolves the INTROSPECTED token id (``token:<id>``), so
  buckets are per MCP token — two tenants never share a budget, and the
  paired ApiKey's own upstream limiter stays a SECOND, independent layer
  with a different scope (arch §6: "two layers, different scopes").
* The stock rejection message embeds the client identifier
  (``Rate limit exceeded for client: token:42``) — an internal token id on
  a client-visible body, which fails the D6 discipline. The subclass
  rewrites every rejection to ONE fixed, id-free message.
* Chain position: added INSIDE ``UsageAuditMiddleware`` (accounting stays
  outermost) — a rejected call still raises THROUGH the usage hooks and is
  therefore accounted (arch §5.1: "including rate-limit rejections raised
  before ``call_next()``").
* Kill switch: ``MCP_RATE_LIMIT=0`` removes the middleware entirely (house
  convention: default ON, "0" disables — see config.py).

m7 caveat (named, accepted): fastmcp's ``check_rate_limit`` helper is
fail-open on Redis-down — irrelevant here, because this is the IN-PROCESS
token-bucket layer; it has no Redis dependency at all.

LOG DISCIPLINE: no logger calls — bucket keys are token ids only, never
credential material, and the standing uniform rule stays intact.
"""

from __future__ import annotations

from typing import Any

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.server.middleware.rate_limiting import (
    RateLimitError,
    RateLimitingMiddleware,
)

# ONE fixed, id-free rejection message (D6). Pinned by test_rate_limit.
RATE_LIMIT_MESSAGE = "rate limit exceeded"

# Bucket key for a request with no attributable token (unreachable
# post-auth in the HTTP deployment; fail-safe rather than raise).
UNATTRIBUTED_CLIENT_ID = "unattributed"


def token_client_id(context: MiddlewareContext) -> str:
    """Bucket key = the introspected token's DB id — stable per tenant,
    never a credential (the raw bearer never becomes a key)."""
    token: Any = get_access_token()
    claims = (getattr(token, "claims", None) or {}) if token is not None else {}
    token_id = claims.get("token_id")
    if isinstance(token_id, int) and not isinstance(token_id, bool):
        return f"token:{token_id}"
    return UNATTRIBUTED_CLIENT_ID


class TokenRateLimitMiddleware(RateLimitingMiddleware):
    """``RateLimitingMiddleware`` keyed by the introspected token_id, with
    client-safe rejection bodies.

    ``on_request`` fires for every post-auth request (initialize included),
    which is exactly the abuse surface: a chatty client is throttled per
    token before its requests reach tool dispatch."""

    def __init__(self, *, max_requests_per_second: float, burst_capacity: int) -> None:
        super().__init__(
            max_requests_per_second=max_requests_per_second,
            burst_capacity=burst_capacity,
            get_client_id=token_client_id,
        )

    async def on_request(self, context: MiddlewareContext, call_next):
        try:
            return await super().on_request(context, call_next)
        except RateLimitError:
            # The stock error embeds the client identifier — an internal
            # token id on a client-visible body. Rewrite to the ONE fixed
            # id-free message (same code, same JSON-RPC error shape).
            raise RateLimitError(RATE_LIMIT_MESSAGE) from None
