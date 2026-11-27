"""mcp_service ASGI app — FastMCP server under a thin Starlette shell (W4).

Layout (arch §1.1): FastMCP in stateless HTTP mode mounted at ``/mcp`` inside
a Starlette shell that adds two side routes the MCP app cannot own — custom
routes inside ``http_app()`` are NEVER auth-protected (verified FastMCP
design, deployment_http.md), and ``/internal/catalog`` needs its
service-secret check to live INSIDE the handler. The shell exists for that.

Lifespan wiring is load-bearing (deployment_http.md): the outer Starlette app
MUST pass ``mcp_app.lifespan`` — mounted apps never run their own lifespan,
so without it the FastMCP session manager never initializes. Here it is
wrapped to also close the verifier's shared httpx client on shutdown.

W4 scope: NO tools are registered (W5 owns the 17-tool catalog) and there is
no usage middleware yet (W5). What ships here: the auth verifier, the
outermost per-IP token bucket (contract §8a — it sits on the shell so it
guards pre-auth floods BEFORE the /mcp mount sees traffic), /health, and
/internal/catalog.

Body discipline (D6): /health and every error body this file produces carry
NO internal markers — no service names, no versions, no tool names.
"""

from __future__ import annotations

import secrets
import time
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import config
from .auth import DjangoTokenVerifier

verifier = DjangoTokenVerifier(
    base_url=config.settings.django_base_url,
    service_secret=config.settings.service_secret,
    timeout_s=config.settings.introspect_timeout_s,
    max_concurrency=config.settings.introspect_max_concurrency,
    negative_cache_ttl_s=config.settings.negative_cache_ttl_s,
)

mcp = FastMCP(
    name="scraper-mcp",
    auth=verifier,
    # Unexpected exceptions must not leak URLs/tracebacks to clients (arch
    # §4.2); explicit ToolErrors keep their (client-safe) messages.
    mask_error_details=True,
)
# NO tools registered here — W5 owns the 17-tool catalog (arch §3.3).

# stateless_http=True: every request carries a fresh transport context — no
# session affinity, and per-request auth (exactly what per-token tool
# visibility needs). The MCP endpoint lives at inner path "/mcp" and the shell
# mounts this app at "/" (see routes below): mount prefix + inner path = the
# final URL, so POST /mcp is served EXACTLY at /mcp — a prefix mount of
# "/mcp" around an inner "/" would 307-redirect /mcp -> /mcp/ instead.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


# --- Side route: GET /health (public, deliberately unprotected) -------------


async def health(_request: Request) -> Response:
    """Liveness + ONE boolean upstream flag. 200 for BOTH ok and degraded —
    a django outage must not restart-loop this container (compose checks
    status only). No internal names/versions/tool names in the body (D6)."""
    upstream_ok = await verifier.probe_upstream()
    return JSONResponse(
        {
            "status": "ok" if upstream_ok else "degraded",
            "upstream_ok": upstream_ok,
        }
    )


# --- Side route: GET /internal/catalog (secret check INSIDE the handler) ----


def served_catalog() -> list[dict[str, Any]]:
    """The served tool catalog for reconciliation (arch §3.4). Empty until W5
    registers the 17 tools; non-sensitive metadata only — custom routes are
    never auth-protected, so even a correct-secret caller gets nothing more."""
    return []


async def internal_catalog(request: Request) -> Response:
    provided = request.headers.get(config.SEAM_SECRET_HEADER, "")
    expected = config.settings.service_secret
    # Constant-time compare, fail-closed on empty (same discipline as the
    # django-side seam guard, plan_contract.md §1).
    authorized = False
    if provided and expected:
        try:
            authorized = secrets.compare_digest(provided, expected)
        except TypeError:
            authorized = False
    if not authorized:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse({"tools": served_catalog()})


# --- Outermost middleware: per-IP token bucket (contract §8a) ----------------


class PeerRateLimitMiddleware:
    """In-process token bucket, ~20 r/s burst 40 per peer IP.

    Pure ASGI and added to the SHELL, so it wraps routing itself — a pre-auth
    junk-bearer flood dies HERE, before the /mcp mount (and FastMCP's own
    middlewares, which cannot see pre-auth traffic) is reached. Over-limit
    requests get a plain 429 with no internals."""

    def __init__(self, app: ASGIApp, rate_per_s: float, burst: int) -> None:
        self.app = app
        self._rate = max(0.1, float(rate_per_s))
        self._burst = max(1, int(burst))
        # ip -> (tokens, last_refill_monotonic)
        self._buckets: dict[str, tuple[float, float]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        ip = (client[0] if client else "") or "unknown"
        if not self._consume(ip, time.monotonic()):
            response = PlainTextResponse("too many requests", status_code=429)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _consume(self, ip: str, now: float) -> bool:
        tokens, last = self._buckets.get(ip, (float(self._burst), now))
        tokens = min(float(self._burst), tokens + (now - last) * self._rate)
        allowed = tokens >= 1.0
        self._buckets[ip] = (tokens - 1.0 if allowed else tokens, now)
        if len(self._buckets) > 8192:
            self._prune(now)
        return allowed

    def _prune(self, now: float) -> None:
        # Bounded memory: drop peers idle past the refill window, then reset
        # the table if an attack keeps it oversized with fresh keys.
        stale = [ip for ip, (_, last) in self._buckets.items() if now - last > 60.0]
        for ip in stale:
            del self._buckets[ip]
        if len(self._buckets) > 8192:
            self._buckets.clear()


# --- 401 body normalization (contract §7: byte-identical across ALL causes) ---

# Fixed 401 body for the MCP surface. FastMCP's auth stack answers a MISSING
# Authorization header with an EMPTY 401 body but a PRESENTED-but-invalid
# token with a JSON one — an oracle distinguishing "no token" from "bad
# token" (and, with body drift across versions, worse). The wrapper below
# collapses every 401 the MCP app emits onto this one client-safe constant
# (no internals, no tool names — D6 vocabulary checked by test_app).
UNAUTHORIZED_BODY = (
    b'{"error": "invalid_token", "error_description": "Authentication failed. '
    b'Provide a valid bearer token."}'
)


class NormalizeUnauthorizedBody:
    """Pure-ASGI wrapper (mounted around the MCP app only): rewrite every
    401 response body to UNAUTHORIZED_BODY, headers otherwise untouched.

    This is the ONE place refusal-cause byte-identity is enforced — missing
    header, junk bearer, revoked/expired token, seam-down fail-closed ALL
    surface as 401 from the MCP app and all now share exact bytes. 401s never
    stream, so replacing the full body at start-of-response is safe; any
    further body chunks from the inner app are swallowed."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        replaced = False

        async def send_wrapper(message) -> None:
            nonlocal replaced
            if replaced and message["type"] == "http.response.body":
                return  # fixed body already sent
            if (
                message["type"] == "http.response.start"
                and message.get("status") == 401
            ):
                replaced = True
                headers = [
                    (k, v)
                    for (k, v) in message.get("headers", [])
                    if k.lower() not in (b"content-length", b"content-type")
                ]
                headers.append((b"content-type", b"application/json"))
                headers.append((b"content-length", str(len(UNAUTHORIZED_BODY)).encode()))
                await send({**message, "headers": headers})
                await send(
                    {
                        "type": "http.response.body",
                        "body": UNAUTHORIZED_BODY,
                        "more_body": False,
                    }
                )
                return
            await send(message)

        await self.app(scope, receive, send_wrapper)


# --- Shell assembly -----------------------------------------------------------


@asynccontextmanager
async def _lifespan(app: Starlette):
    # mcp_app.lifespan initializes the FastMCP session manager (required);
    # the wrapper adds shutdown of the verifier's shared httpx client.
    async with mcp_app.lifespan(app):  # type: ignore[arg-type]
        try:
            yield
        finally:
            await verifier.aclose()


routes: list[BaseRoute] = [
    Route("/health", health, methods=["GET"]),
    Route("/internal/catalog", internal_catalog, methods=["GET"]),
    # Root mount, listed LAST: the exact-match side routes above win, every
    # other path falls through to the MCP app (which serves /mcp and 404s
    # the rest — TokenVerifier contributes no well-known routes). The
    # normalizer wraps ONLY the MCP app, so /health and /internal/catalog
    # responses pass through untouched.
    Mount("/", app=NormalizeUnauthorizedBody(mcp_app)),
]

app = Starlette(
    routes=routes,
    middleware=[
        Middleware(
            PeerRateLimitMiddleware,
            rate_per_s=config.settings.ip_bucket_rate_per_s,
            burst=config.settings.ip_bucket_burst,
        )
    ],
    lifespan=_lifespan,
)
