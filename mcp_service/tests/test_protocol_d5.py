"""D5 — protocol pin regression: the REAL fastmcp client negotiates exactly
``2026-07-28`` against this server (arch §7). The value is READ from the
negotiated connection — the server pins nothing in code. W6's e2e re-asserts
this against the live deployed service; this keeps it from regressing in CI.
"""

from __future__ import annotations

from mcp_service.tests import server_harness as h


def _tokens() -> dict:
    from mcp_service.tools import CATALOG_META

    return {h.TOK_A: h.active_body(42, sorted(CATALOG_META))}


def _ok(request):
    import httpx

    return httpx.Response(200, json={"job_id": 1, "state": "inprogress"})


async def test_client_negotiates_modern_protocol_revision() -> None:
    from fastmcp import Client

    async with h.test_server(_tokens(), _ok) as server:
        async with Client(f"{server.base_url}/mcp", auth=h.TOK_A) as client:
            tools = await client.list_tools()
            assert len(tools) == 18  # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18: restart_job (W84 fix-flow) repaired service-side.
            assert client.protocol_version == "2026-07-28"

            result = await client.call_tool("get_job_status", {"job_id": 1})
            assert result.content, "tool call through the real client must succeed"
