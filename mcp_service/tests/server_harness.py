"""In-process test server harness (W5): the REAL app assembly over a stubbed seam.

The verifier, upstream client, and usage middleware are pointed at ONE
``httpx.MockTransport`` that plays the django seam: canned introspect bodies
per raw bearer token (contract §3 active shape), canned partner responses for
``/api/v1/*``, and a recording sink for ``POST /api/mcp/usage/`` batches
(contract §5). The MCP server itself is assembled by ``mcp_service.app``'s
own factory functions on an ephemeral-port uvicorn — REAL HTTP, real
middleware chain, real component auth — so D3/D4/D6 exercise the shipped
assembly, not a parallel one. Only the django seam is mocked (the REAL-token
proof stays W6's).

Secrets discipline: every credential here is SYNTHETIC (fixture data, not
deploy material); the synthetic upstream key is still never printed.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import httpx
import uvicorn

# --- Synthetic fixtures (NOT deploy credentials; never printed) ---------------

SEAM_BASE = "http://seam.test"
UPSTREAM_KEY = "synthetic-paired-upstream-key-fixture"
TOK_A = "synthetic-bearer-a"
TOK_B = "synthetic-bearer-b"
TOK_JUNK = "synthetic-junk-bearer"

INTROSPECT_PATH = "/api/mcp/introspect/"
USAGE_PATH = "/api/mcp/usage/"


def active_body(
    token_id: int,
    enabled_tools: list[str],
    enabled_skills: list[str] | None = None,
) -> dict[str, Any]:
    """Contract §3 active body, canned per token.

    [SUPERSESSION mcp-skills W2, flagged in scratch/mcp_skills/guardian_ledger.md]
    ``enabled_skills`` (7th key, contract §3 amendment): optional, defaults to
    the FULL served set — mirroring the django-side default-ON mint posture,
    so pre-skills fixtures keep behaving exactly as before the claim existed
    (the service maps only named keys and ignored it before the amendment).
    """
    if enabled_skills is None:
        from mcp_service.skills_provider import SERVED_SKILLS

        enabled_skills = sorted(SERVED_SKILLS)
    return {
        "active": True,
        "token_id": token_id,
        "client_id": f"fixture-{token_id}",
        "enabled_tools": sorted(enabled_tools),
        "enabled_skills": sorted(enabled_skills),
        "upstream_api_key": UPSTREAM_KEY,
        "expires_at": None,
    }


class SeamHarness:
    """One MockTransport playing introspect + usage + partner upstream."""

    def __init__(
        self,
        tokens: dict[str, dict[str, Any]] | None = None,
        upstream_handler: Any = None,
        usage_responses: list[httpx.Response] | None = None,
    ) -> None:
        self.tokens = tokens or {}
        self.upstream_handler = upstream_handler
        self.usage_responses = list(usage_responses or [])
        # Recording sinks (assertion material for D3/D4/caps).
        self.introspect_count = 0
        self.upstream_requests: list[httpx.Request] = []
        self.usage_posts: list[dict] = []  # parsed {"calls": [...]} bodies
        self.usage_attempts = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == INTROSPECT_PATH:
            return self._introspect(request)
        if path == USAGE_PATH:
            return self._usage(request)
        if path.startswith("/api/v1/"):
            self.upstream_requests.append(request)
            if self.upstream_handler is not None:
                return self.upstream_handler(request)
            return httpx.Response(
                404, json={"code": "not_found", "message": "no upstream stub"}
            )
        return httpx.Response(404, json={"error": "forbidden"})

    def _introspect(self, request: httpx.Request) -> httpx.Response:
        self.introspect_count += 1
        form = parse_qs(request.content.decode("utf-8"))
        raw = (form.get("token") or [""])[0]
        body = self.tokens.get(raw)
        if body is None:
            return httpx.Response(200, json={"active": False})
        return httpx.Response(200, json=body)

    def _usage(self, request: httpx.Request) -> httpx.Response:
        self.usage_attempts += 1
        try:
            body = json.loads(request.content.decode("utf-8"))
        except ValueError:
            return httpx.Response(400, json={"error": "invalid_body"})
        self.usage_posts.append(body)
        if self.usage_responses:
            return self.usage_responses.pop(0)
        calls = body.get("calls") if isinstance(body, dict) else None
        n = len(calls) if isinstance(calls, list) else 0
        return httpx.Response(200, json={"accepted": n, "dropped": 0})

    # --- assertion helpers -------------------------------------------------

    def usage_rows(self) -> list[dict]:
        rows: list[dict] = []
        for post in self.usage_posts:
            rows.extend(post.get("calls") or [])
        return rows


class ServerHandle:
    def __init__(self, base_url: str, mcp: Any, harness: SeamHarness, stack: Any):
        self.base_url = base_url
        self.mcp = mcp
        self.harness = harness
        self.stack = stack

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=20.0)

    async def rpc(
        self,
        client: httpx.AsyncClient,
        method: str,
        params: dict,
        token: str,
        msg_id: int = 1,
    ) -> httpx.Response:
        """One stateless JSON-RPC POST; the parsed payload is attached as
        ``resp.payload`` (SSE-framed or plain JSON)."""
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": msg_id,
                "method": method,
                "params": params,
            },
            headers=headers,
        )
        resp.payload = _parse_payload(resp)  # type: ignore[attr-defined]
        return resp

    async def initialize(self, client: httpx.AsyncClient, token: str) -> None:
        await self.rpc(
            client,
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "w5-test", "version": "0"},
            },
            token,
        )

    async def list_tool_names(self, token: str) -> list[str]:
        async with self.client() as client:
            await self.initialize(client, token)
            resp = await self.rpc(client, "tools/list", {}, token)
        payload = resp.payload
        return sorted(t["name"] for t in payload["result"]["tools"])


def _parse_payload(resp: httpx.Response) -> Any:
    content_type = resp.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:") :].strip())
        raise AssertionError(f"SSE response with no data line: {resp.text!r}")
    return resp.json()


@asynccontextmanager
async def spawned_server(app: Any):
    """Run an ASGI app on an ephemeral port (REAL HTTP); yield the base URL."""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    if not server.started:
        raise RuntimeError("test uvicorn failed to start")
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


@asynccontextmanager
async def test_server(
    tokens: dict[str, dict[str, Any]] | None = None,
    upstream_handler: Any = None,
    usage_responses: list[httpx.Response] | None = None,
    *,
    eager: bool = True,
    retry_delays: tuple[float, ...] = (0.0, 0.0),
    flush_count: int = 10_000,
    flush_interval_s: float = 10_000.0,
    rate_limit: Any = None,
):
    """The REAL mcp_service assembly (verifier, tools, middleware, shell) over
    a stubbed django seam, served over real HTTP.

    ``rate_limit``: an explicit TokenRateLimitMiddleware wins (tests inject
    small buckets); None (default) takes build_mcp_stack's config default
    (~30 r/s burst 60 — far above anything a test here fires); False adds
    none."""
    from starlette.applications import Starlette

    from mcp_service.app import assemble_shell, build_mcp_stack
    from mcp_service.auth import DjangoTokenVerifier
    from mcp_service.middleware import UsageAuditMiddleware
    from mcp_service.upstream import UpstreamClient

    harness = SeamHarness(tokens, upstream_handler, usage_responses)
    transport = harness.transport()

    verifier = DjangoTokenVerifier(
        base_url=SEAM_BASE,
        service_secret="synthetic-service-secret",
        transport=transport,
    )
    upstream = UpstreamClient(base_url=SEAM_BASE, transport=transport)
    usage = UsageAuditMiddleware(
        usage_url=SEAM_BASE + USAGE_PATH,
        service_secret="synthetic-service-secret",
        transport=transport,
        eager=eager,
        retry_delays=retry_delays,
        flush_count=flush_count,
        flush_interval_s=flush_interval_s,
    )
    mcp, mcp_app = build_mcp_stack(
        verifier=verifier,
        upstream=upstream,
        usage_middleware=usage,
        rate_limit_middleware=rate_limit,
    )
    shell = assemble_shell(
        mcp_app, verifier=verifier, upstream=upstream, usage_middleware=usage
    )
    assert isinstance(shell, Starlette)

    async with spawned_server(shell) as base:
        yield ServerHandle(base, mcp, harness, (verifier, upstream, usage))


def default_tokens(enabled_b: list[str]) -> dict[str, dict[str, Any]]:
    """Token A = every served tool; token B = the given subset."""
    from mcp_service.tools import CATALOG_META

    all_tools = sorted(CATALOG_META)
    return {
        TOK_A: active_body(42, all_tools),
        TOK_B: active_body(43, enabled_b),
    }
