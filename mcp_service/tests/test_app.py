"""Starlette shell endpoints against the LIVE in-container uvicorn
(http://localhost:8003): /health shape, framework-shaped 401s on /mcp,
/internal/catalog secret enforcement, and the outermost IP token bucket.

W4 scope guard: NO tools are registered yet (W5 owns the 17-tool catalog) —
pinned by test_no_tools_registered_yet and the empty served catalog.
"""

from __future__ import annotations

import asyncio

import httpx

from mcp_service.tests.helpers import (
    LIVE_BASE_URL,
    assert_no_internal_markers,
    seam_secret,
)

INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2026-07-28",
        "capabilities": {},
        "clientInfo": {"name": "w4-test", "version": "0"},
    },
}


def live_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=LIVE_BASE_URL, timeout=15.0)


async def post_mcp(client: httpx.AsyncClient, token: str | None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post("/mcp", json=INITIALIZE_BODY, headers=headers)


# --- /health: public, 200 both ways, ZERO internals in the body ------------


async def test_health_shape_and_no_internals() -> None:
    async with live_client() as client:
        resp = await client.get("/health")
    assert resp.status_code == 200  # compose healthcheck accepts ok AND degraded
    body = resp.json()
    assert set(body) == {"status", "upstream_ok"}
    assert body["status"] in ("ok", "degraded")
    assert isinstance(body["upstream_ok"], bool)
    assert body["status"] == ("ok" if body["upstream_ok"] else "degraded")
    assert_no_internal_markers(resp.text, "/health body")


# --- /mcp: framework-shaped 401, byte-identical for every refusal cause ----


async def test_unauth_post_mcp_with_junk_bearer_is_401() -> None:
    async with live_client() as client:
        resp = await post_mcp(client, "w4-junk-bearer-token")
    assert resp.status_code == 401
    assert_no_internal_markers(resp.text, "/mcp 401 body (junk bearer)")
    body = resp.json()
    # No tool catalog content in an auth refusal — there are no tools yet and
    # there must never be names here once W5 registers them.
    assert "tools" not in body


async def test_unauth_post_mcp_without_authorization_is_401() -> None:
    async with live_client() as client:
        no_auth = await post_mcp(client, None)
    assert no_auth.status_code == 401
    assert_no_internal_markers(no_auth.text, "/mcp 401 body (no auth header)")


async def test_unauth_post_mcp_refusals_are_byte_identical() -> None:
    # Contract §7: byte-identical 401 body across ALL refusal causes — the
    # raw framework answers a MISSING header with an empty body and a
    # presented-but-invalid token with a JSON one (an oracle); the shell's
    # NormalizeUnauthorizedBody wrapper collapses every 401 onto one
    # client-safe constant. No-auth, two different junk bearers (the
    # verify_token -> None family: invalid/revoked/expired/seam-down), and
    # the fixed constant must all be the exact same bytes.
    from mcp_service.app import UNAUTHORIZED_BODY

    async with live_client() as client:
        no_auth = await post_mcp(client, None)
        junk_a = await post_mcp(client, "w4-junk-bearer-token-a")
        junk_b = await post_mcp(client, "w4-junk-bearer-token-b")

    assert no_auth.status_code == junk_a.status_code == junk_b.status_code == 401
    assert no_auth.content == junk_a.content == junk_b.content
    assert no_auth.content == UNAUTHORIZED_BODY


# --- /internal/catalog: secret check INSIDE the handler ---------------------


async def test_internal_catalog_missing_secret_is_403() -> None:
    async with live_client() as client:
        resp = await client.get("/internal/catalog")
    assert resp.status_code == 403
    assert resp.json() == {"error": "forbidden"}


async def test_internal_catalog_wrong_secret_is_identical_403() -> None:
    async with live_client() as client:
        missing = await client.get("/internal/catalog")
        wrong = await client.get(
            "/internal/catalog", headers={"X-MCP-Service-Secret": "wrong-secret"}
        )
    assert wrong.status_code == 403
    assert wrong.content == missing.content  # same bytes — no guess oracle


async def test_internal_catalog_right_secret_serves_catalog() -> None:
    # Supersedes W4's empty-catalog scope guard: the served catalog is the
    # 18-tool reconciliation set now that W5 registers the tools and
    # wave-86's repair added the missing W84 restart_job row.
    from mcp_service.tools import CATALOG_META

    async with live_client() as client:
        resp = await client.get(
            "/internal/catalog", headers={"X-MCP-Service-Secret": seam_secret()}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"tools"}
    # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18: restart_job row added
    # to complete the W84 fix-flow tool (pre-existing service-side gap).
    assert len(body["tools"]) == 18
    assert {t["name"] for t in body["tools"]} == set(CATALOG_META)
    for entry in body["tools"]:
        assert set(entry) == {"name", "mutating", "cost_hint"}


# --- W5 catalog pins (supersede W4's no-tools-yet scope guard) ---------------


async def test_catalog_tools_registered() -> None:
    # The catalog (18 tools: 17 + W84's restart_job, repaired wave-86).
    # The DERIVATION against
    # spec+urlconf lives in test_catalog_d1.py; this pins the live instance.
    from mcp_service import app as app_module
    from mcp_service.tests.helpers import list_registered_tools
    from mcp_service.tools import CATALOG_META

    tools = await list_registered_tools(app_module.mcp)
    assert {t.name for t in tools} == set(CATALOG_META)
    # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18 (restart_job repair).
    assert len(tools) == 18


# --- IP token bucket: outermost, pre-auth flood is bounded ------------------
# LAST test in the module on purpose: it drains this peer's bucket (40 burst
# + 20/s refill), then sleeps past the refill window so the compose
# healthcheck (same 127.0.0.1 peer, 15s interval) never sees a 429.


async def test_ip_bucket_bounds_junk_flood() -> None:
    statuses: list[int] = []
    async with live_client() as client:
        # 50 concurrent junk bearers from ONE peer: capacity 40 passes to the
        # auth layer (401), the excess is refused by the bucket (429). Cheap
        # by design (§8 test pin) and deterministic under concurrency.
        responses = await asyncio.gather(
            *(post_mcp(client, "w4-flood-junk-token") for _ in range(50))
        )
        statuses = [r.status_code for r in responses]

    assert len(statuses) == 50
    assert set(statuses) <= {401, 429}
    assert statuses.count(429) >= 1, "bucket must engage on a 50-burst"
    assert statuses.count(401) >= 1, "first requests pass the bucket to auth"

    for r in responses:
        assert_no_internal_markers(r.text, "flood response body")

    # Refill window: 40-token bucket at 20/s is full again after ~2s.
    await asyncio.sleep(2.5)
