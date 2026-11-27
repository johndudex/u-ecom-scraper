"""W6 — token-keyed rate limiting at the MCP layer (arch §6 'Rate abuse').

~30 r/s burst 60 per MCP token (``get_client_id`` resolves the introspected
``token_id``), added INSIDE the usage middleware so accounting stays
OUTERMOST — an over-limit rejection is still a usage row; nothing can
short-circuit a call out of the accounting (arch §5.1 explicitly includes
"rate-limit rejections raised before ``call_next()``").

Pinned here:
  * wire shape of a rejected request: HTTP 200 + JSON-RPC error object with
    code ``-32000`` and ONE fixed id-free message — the stock fastmcp error
    embeds the client identifier ("Rate limit exceeded for client: …"),
    which for this service is an internal token id on a client-visible
    body (D6);
  * a rejected tools/call IS accounted (ok=false, rate-limit error class
    from the closed contract §5 vocabulary with the JSON-RPC code
    appended) — this doubles as the ORDER pin: had the limiter been added
    OUTSIDE the usage middleware, the rejection would raise before
    ``on_call_tool`` and write no row;
  * buckets are PER TOKEN — exhausting token A leaves token B unaffected
    (the paired ApiKey's own upstream limiter stays a second, separate
    layer with a different scope);
  * burst boundary: exactly ``burst`` requests pass, the next is rejected;
  * ``token_client_id`` resolution: claims token_id -> ``token:<id>``,
    missing/unattributable -> one fixed fallback (never a credential,
    never a prefix);
  * kill switch + defaults: MCP_RATE_LIMIT=0 disables (house convention:
    default ON, "0" disables); rates default 30 r/s / burst 60.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx

from mcp_service.tests import server_harness as h

REJECTED_CODE = -32000


def _ok(request):
    return httpx.Response(200, json={"job_id": 1, "state": "inprogress"})


def _tokens() -> dict:
    return {
        h.TOK_A: h.active_body(42, ["get_job_status"]),
        h.TOK_B: h.active_body(43, ["get_job_status"]),
    }


def _limiter(burst: int = 3):
    from mcp_service.rate_limit import TokenRateLimitMiddleware

    return TokenRateLimitMiddleware(
        max_requests_per_second=0.01, burst_capacity=burst
    )


async def _rpc(server, client: httpx.AsyncClient, token: str, msg_id: int = 1):
    return await server.rpc(
        client,
        "tools/call",
        {"name": "get_job_status", "arguments": {"job_id": 1}},
        token,
        msg_id=msg_id,
    )


# --- wire shape + client safety (D6) ----------------------------------------


async def test_rejection_shape_is_client_safe() -> None:
    from mcp_service.rate_limit import RATE_LIMIT_MESSAGE

    async with h.test_server(_tokens(), _ok, rate_limit=_limiter(3)) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)  # bucket: 2 left
            ok1 = await _rpc(server, client, h.TOK_A)  # bucket: 1 left
            ok2 = await _rpc(server, client, h.TOK_A)  # bucket: 0 left
            rejected = await _rpc(server, client, h.TOK_A)  # over limit

    assert ok1.payload["result"]["isError"] is False
    assert ok2.payload["result"]["isError"] is False
    assert rejected.status_code == 200  # JSON-RPC over HTTP: 200 + error obj
    error = rejected.payload["error"]
    assert error["code"] == REJECTED_CODE
    assert error["message"] == RATE_LIMIT_MESSAGE
    # D6: the stock message embeds the client identifier — for this service
    # an internal token id. Neither the id nor the bucket key may appear.
    assert "token:" not in error["message"].lower()
    assert "42" not in error["message"]
    assert "client" not in error["message"].lower()


# --- accounting: a rejected call is still a row (and the order pin) ---------


async def test_over_limit_call_is_still_accounted() -> None:
    from mcp_service.middleware import RATE_LIMITED

    async with h.test_server(_tokens(), _ok, rate_limit=_limiter(2)) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)  # bucket: 1 left
            await _rpc(server, client, h.TOK_A)  # ok, bucket: 0
            await _rpc(server, client, h.TOK_A)  # rejected -> still a row
            await _rpc(server, client, h.TOK_A)  # rejected -> still a row
        rows = server.harness.usage_rows()

    calls = [r for r in rows if r["tool"] != "__list__"]
    assert len(calls) == 3, f"expected 3 accounted tools/calls, got {rows}"
    ok_rows = [r for r in calls if r["ok"] is True]
    rejected_rows = [r for r in calls if r["ok"] is False]
    assert len(ok_rows) == 1
    assert len(rejected_rows) == 2
    # Closed contract §5 vocabulary with the JSON-RPC code appended.
    assert all(r["error_class"] == RATE_LIMITED for r in rejected_rows)
    assert all(r["token_id"] == 42 for r in calls)


async def test_over_limit_list_is_still_accounted() -> None:
    from mcp_service.middleware import RATE_LIMITED

    async with h.test_server(_tokens(), _ok, rate_limit=_limiter(1)) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)  # bucket: 0 left
            resp = await server.rpc(client, "tools/list", {}, h.TOK_A)
        rows = server.harness.usage_rows()

    assert resp.payload.get("error", {}).get("code") == REJECTED_CODE
    list_rows = [r for r in rows if r["tool"] == "__list__"]
    assert len(list_rows) == 1
    assert list_rows[0]["ok"] is False
    assert list_rows[0]["error_class"] == RATE_LIMITED


# --- per-token buckets -------------------------------------------------------


async def test_buckets_are_per_token() -> None:
    async with h.test_server(_tokens(), _ok, rate_limit=_limiter(2)) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)  # A bucket: 1 left
            await _rpc(server, client, h.TOK_A)  # A bucket: 0
            rejected_a = await _rpc(server, client, h.TOK_A)  # A over limit

            # Token B's bucket is independent — fresh capacity.
            await server.initialize(client, h.TOK_B)  # B bucket: 1 left
            ok_b = await _rpc(server, client, h.TOK_B)  # B bucket: 0

    assert rejected_a.payload.get("error", {}).get("code") == REJECTED_CODE
    assert ok_b.payload["result"]["isError"] is False


async def test_burst_boundary_exact() -> None:
    # burst=3: initialize + 2 calls consume the bucket EXACTLY; the next
    # request is the first rejected one (no off-by-one either way).
    async with h.test_server(_tokens(), _ok, rate_limit=_limiter(3)) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            r1 = await _rpc(server, client, h.TOK_A)
            r2 = await _rpc(server, client, h.TOK_A)
            r3 = await _rpc(server, client, h.TOK_A)

    assert r1.payload["result"]["isError"] is False
    assert r2.payload["result"]["isError"] is False
    assert r3.payload.get("error", {}).get("code") == REJECTED_CODE


# --- client-id resolution (unit) ---------------------------------------------


def test_token_client_id_maps_claims_and_fallbacks() -> None:
    from mcp_service.rate_limit import UNATTRIBUTED_CLIENT_ID

    # claims token_id -> "token:<id>" (stable, non-credential bucket key);
    # anything else falls back to ONE fixed id — never a credential, never
    # a prefix, and never a raise.
    assert _resolve(SimpleNamespace(claims={"token_id": 42})) == "token:42"
    assert _resolve(None) == UNATTRIBUTED_CLIENT_ID
    assert _resolve(SimpleNamespace(claims={})) == UNATTRIBUTED_CLIENT_ID
    assert _resolve(SimpleNamespace(claims={"token_id": "42"})) == (
        UNATTRIBUTED_CLIENT_ID  # string ids are NOT trusted
    )
    assert _resolve(SimpleNamespace(claims={"token_id": True})) == (
        UNATTRIBUTED_CLIENT_ID  # bools are not ids
    )


def _resolve(token):
    from fastmcp.server.dependencies import get_access_token

    import mcp_service.rate_limit as rl

    original = get_access_token
    rl.get_access_token = lambda: token
    try:
        return rl.token_client_id(None)
    finally:
        rl.get_access_token = original


# --- config: defaults + kill switch (unit) -----------------------------------


def _load_with_env(monkeypatch, env: dict):
    for key in ("MCP_RATE_LIMIT", "MCP_RATE_LIMIT_RPS", "MCP_RATE_LIMIT_BURST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_SERVICE_SECRET", "unit-test-secret-not-dev")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    from mcp_service import config

    return config.load_settings()


def test_config_defaults_and_kill_switch(monkeypatch) -> None:
    settings = _load_with_env(monkeypatch, {})
    assert settings.rate_limit_enabled is True  # default ON
    assert settings.rate_limit_per_s == 30.0  # ~30 r/s (arch §6)
    assert settings.rate_limit_burst == 60  # burst 60 (arch §6)

    off = _load_with_env(monkeypatch, {"MCP_RATE_LIMIT": "0"})
    assert off.rate_limit_enabled is False  # "0" disables (house convention)

    tuned = _load_with_env(
        monkeypatch, {"MCP_RATE_LIMIT_RPS": "10", "MCP_RATE_LIMIT_BURST": "25"}
    )
    assert tuned.rate_limit_per_s == 10.0
    assert tuned.rate_limit_burst == 25
