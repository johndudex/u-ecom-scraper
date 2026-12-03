"""D3 — per-token tool visibility, per request, interleaved, one server.

Token A is enabled for every served tool; token B lacks exactly one tool X.
Everything runs against the in-process harness server (real HTTP, real
assembly, stubbed django seam — the real-token proof is W6's e2e):

  * A lists all 17, B lists 17-minus-X, interleaved (A,B,A,B) — stateless
    re-auth per request means one process serves both views concurrently.
  * B calling X and B calling a never-existed name get BYTE-IDENTICAL error
    bodies (raw response bytes captured verbatim) plus a timing bound —
    no existence oracle on the call surface (contract §7).
  * D2 tool layer: the disabled-tool attempt is accounted as authz_denied;
    the unknown-name attempt as tool_error; a pre-auth 401 writes NO row.
"""

from __future__ import annotations

import time

from mcp_service.tests import server_harness as h

NEVER_EXISTED = "definitely_not_a_real_tool_name"


def _pick_x() -> str:
    """X = a served tool with NO required arguments, so the control call
    (A calling X with empty arguments) validates. One explicit choice, not
    a name list (D1 derives the full catalog elsewhere)."""
    from mcp_service.tools import CATALOG_META

    assert "list_jobs" in CATALOG_META
    return "list_jobs"


def _tokens() -> dict:
    x = _pick_x()
    from mcp_service.tools import CATALOG_META

    enabled_b = [n for n in sorted(CATALOG_META) if n != x]
    return h.default_tokens(enabled_b)


def _ok_upstream(request):
    return __import__("httpx").Response(
        200, json={"job_id": 1, "state": "inprogress"}
    )


async def test_token_a_lists_every_served_tool() -> None:
    async with h.test_server(_tokens(), _ok_upstream) as server:
        from mcp_service.tools import CATALOG_META

        names = await server.list_tool_names(h.TOK_A)
        assert names == sorted(CATALOG_META)
        assert len(names) == 18  # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18: restart_job (W84 fix-flow) repaired service-side.


async def test_token_b_lists_catalog_minus_x() -> None:
    async with h.test_server(_tokens(), _ok_upstream) as server:
        x = _pick_x()
        names = await server.list_tool_names(h.TOK_B)
        assert x not in names
        assert len(names) == 17  # [AUTHORIZED EDIT 2026-12-03 wave-86] 16 -> 17 (catalog minus one, restart_job repair).


async def test_lists_interleave_per_request_on_one_server() -> None:
    async with h.test_server(_tokens(), _ok_upstream) as server:
        x = _pick_x()
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            seen = []
            for token in (h.TOK_A, h.TOK_B, h.TOK_A, h.TOK_B):
                resp = await server.rpc(client, "tools/list", {}, token)
                tools = resp.payload["result"]["tools"]
                seen.append((token, sorted(t["name"] for t in tools)))
        # Every view is filtered for ITS token, on the same process, with no
        # cross-contamination from the previous request (stateless re-auth).
        for token, names in seen:
            if token == h.TOK_B:
                assert len(names) == 17  # [AUTHORIZED EDIT 2026-12-03 wave-86] 16 -> 17 (catalog minus one, restart_job repair).
                assert x not in names
            else:
                assert len(names) == 18  # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18: restart_job (W84 fix-flow) repaired service-side.
                assert x in names


async def test_disabled_tool_error_is_byte_identical_to_nonexistent() -> None:
    async with h.test_server(_tokens(), _ok_upstream) as server:
        x = _pick_x()
        async with server.client() as client:
            await server.initialize(client, h.TOK_B)

            t0 = time.monotonic()
            disabled = await server.rpc(
                client, "tools/call", {"name": x, "arguments": {}}, h.TOK_B
            )
            disabled_elapsed = time.monotonic() - t0

            t1 = time.monotonic()
            nonexistent = await server.rpc(
                client,
                "tools/call",
                {"name": NEVER_EXISTED, "arguments": {}},
                h.TOK_B,
                msg_id=1,  # same JSON-RPC id: bodies must match byte for byte
            )
            nonexistent_elapsed = time.monotonic() - t1

        assert disabled.status_code == nonexistent.status_code == 200
        # THE D3 assertion: verbatim byte equality of the two error bodies.
        assert disabled.content == nonexistent.content, (
            f"existence oracle on tools/call:\n  disabled:    {disabled.text!r}\n"
            f"  nonexistent: {nonexistent.text!r}"
        )
        payload = disabled.payload
        assert payload["result"]["isError"] is True
        # Timing sanity: no measurable side channel between the two paths.
        assert disabled_elapsed < 5.0 and nonexistent_elapsed < 5.0
        assert abs(disabled_elapsed - nonexistent_elapsed) < 2.0


async def test_token_a_calls_the_tool_b_is_missing() -> None:
    # Control: the same tool X succeeds for A on the same server process.
    async with h.test_server(_tokens(), _ok_upstream) as server:
        x = _pick_x()
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client, "tools/call", {"name": x, "arguments": {}}, h.TOK_A
            )
        assert resp.payload["result"]["isError"] is False


async def test_disabled_attempt_accounted_authz_denied() -> None:
    # D2 at the TOOL layer: a disabled-tool call attempt is a usage row with
    # error_class=authz_denied (closed vocabulary, contract §5).
    async with h.test_server(_tokens(), _ok_upstream) as server:
        x = _pick_x()
        async with server.client() as client:
            await server.initialize(client, h.TOK_B)
            await server.rpc(client, "tools/call", {"name": x, "arguments": {}}, h.TOK_B)
            await server.rpc(
                client,
                "tools/call",
                {"name": NEVER_EXISTED, "arguments": {}},
                h.TOK_B,
            )
        rows = [r for r in server.harness.usage_rows() if r["tool"] != "__list__"]
        by_tool = {r["tool"]: r for r in rows}
        assert by_tool[x]["ok"] is False
        assert by_tool[x]["error_class"] == "authz_denied"
        assert by_tool[x]["token_id"] == 43
        assert by_tool[NEVER_EXISTED]["ok"] is False
        assert by_tool[NEVER_EXISTED]["error_class"] == "tool_error"


async def test_pre_auth_401_writes_no_usage_rows() -> None:
    # Contract §5: pre-auth 401s are NOT rows (no token to attribute; a row
    # per bad guess would amplify brute force into self-DoS).
    from mcp_service.app import UNAUTHORIZED_BODY

    async with h.test_server(_tokens(), _ok_upstream) as server:
        async with server.client() as client:
            resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                },
                headers={
                    "Authorization": f"Bearer {h.TOK_JUNK}",
                    "Accept": "application/json, text/event-stream",
                },
            )
        assert resp.status_code == 401
        assert resp.content == UNAUTHORIZED_BODY  # byte-identical refusal
        assert server.harness.usage_rows() == []
