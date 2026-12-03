"""Wave-86 workstream B — the MCP ``all_users`` read-widening parameter.

Nine read tools gain an optional ``all_users`` boolean that forwards the
``all_users`` query parameter to the partner API when true (absent from
the upstream call otherwise — byte-identical to today, which the first
test pins). The partner API is the authorization point: a key without
admin-read that sends a truthy value gets a 403 whose envelope the MCP
service passes through verbatim and accounts as ``upstream_error``/ok
False (no new error class — middleware._classify_exception covers
UpstreamHttpError already).

Mutating tools never gain the argument (FastMCP schemas are
signature-derived, so absence is enforced by construction; the test pins
it). The catalog snapshot (mcp_catalog.py) is untouched by this wave.

Harness: the same injected-transport server assembly as
test_upstream_caps.py — the REAL middleware chain over a stubbed django
seam, with the partner requests recorded for query-string assertions.
"""

from __future__ import annotations

import json

import httpx
import pytest

from mcp_service.tests import server_harness as h

MSG_403 = "forbidden: all_users requires an admin-read key."

# The 9 widened read tools: name -> (tool arguments, partner path).
WIDENED_TOOLS = {
    "list_jobs": ({}, "/api/v1/jobs"),
    "get_job_status": ({"job_id": 1}, "/api/v1/jobs/1"),
    "get_job_callback": ({"job_id": 1}, "/api/v1/jobs/1/callback"),
    "get_job_sample": ({"job_id": 1}, "/api/v1/jobs/1/sample"),
    "get_job_output": ({"job_id": 1}, "/api/v1/jobs/1/output"),
    "download_job_output": ({"job_id": 1}, "/api/v1/jobs/1/output/download"),
    "get_job_scraper_code": ({"job_id": 1}, "/api/v1/jobs/1/scraper-code"),
    "list_extractors": ({}, "/api/v1/extractors"),
    "get_extractor": ({"slug": "s"}, "/api/v1/extractors/s"),
}

# Parametrize rows: (tool, arguments, partner path).
WIDENED_ROWS = sorted((tool, args, path) for tool, (args, path) in WIDENED_TOOLS.items())

MUTATING_TOOLS = (
    "create_job",
    "cancel_job",
    "restart_job",
    "patch_extractor",
    "archive_extractor",
    "unarchive_extractor",
)


def _tokens() -> dict:
    from mcp_service.tools import CATALOG_META

    return {h.TOK_A: h.active_body(42, sorted(CATALOG_META))}


def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={"ok": True, "items": [], "total_items": 0}
    )


def _params_for(server, path: str) -> dict[str, str]:
    """Query params of the LAST partner request to ``path``."""
    seen = None
    for request in server.harness.upstream_requests:
        if request.url.path == path:
            seen = {k: v for k, v in request.url.params.items()}
    assert seen is not None, f"no partner request recorded for {path}"
    return seen


async def _call(server, tool: str, arguments: dict) -> dict:
    async with server.client() as client:
        await server.initialize(client, h.TOK_A)
        resp = await server.rpc(
            client, "tools/call", {"name": tool, "arguments": arguments}, h.TOK_A
        )
    return resp.payload["result"]


# --- 1. Absent parameter sends nothing (byte-identical upstream pin) ----------


@pytest.mark.parametrize("tool,arguments,path", WIDENED_ROWS)
async def test_all_users_absent_sends_no_param(tool, arguments, path) -> None:
    async with h.test_server(_tokens(), _ok_handler) as server:
        result = await _call(server, tool, dict(arguments))
        assert result["isError"] is False
        params = _params_for(server, path)
        assert "all_users" not in params, (
            f"{tool} leaked all_users={params.get('all_users')!r} "
            "on a default call — upstream calls must stay byte-identical"
        )


# --- 2. all_users=true forwarded on all 9 read tools --------------------------


@pytest.mark.parametrize("tool,arguments,path", WIDENED_ROWS)
async def test_all_users_true_forwarded(tool, arguments, path) -> None:
    async with h.test_server(_tokens(), _ok_handler) as server:
        arguments = dict(arguments, all_users=True)
        result = await _call(server, tool, arguments)
        assert result["isError"] is False
        assert _params_for(server, path).get("all_users") == "true"


# --- 3. Non-admin 403 passes through verbatim, accounted upstream_error -------


async def test_non_admin_403_passthrough_envelope() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        # The partner envelope the admin-read refusal produces (workstream A):
        # {"code": "forbidden", "message": "all_users requires an
        # admin-read key."} — the service prefixes the code with ": ".
        return httpx.Response(
            403,
            json={
                "code": "forbidden",
                "message": "all_users requires an admin-read key.",
            },
        )

    async with h.test_server(_tokens(), forbidden) as server:
        result = await _call(server, "get_job_status", {"job_id": 1, "all_users": True})
        assert result["isError"] is True
        # The passthrough envelope: EXACTLY "code: message", nothing added.
        text = result["content"][0]["text"]
        assert text == MSG_403, f"envelope drifted: {text!r}"

        # Usage accounting needs NO new error class: the middleware's
        # existing classifier reads UpstreamHttpError -> upstream_error.
        rows = server.harness.usage_rows()
        rows = [r for r in rows if r["tool"] == "get_job_status"]
        assert len(rows) == 1
        assert rows[0]["ok"] is False
        assert rows[0]["error_class"] == "upstream_error"


# --- 4. Mutating tool schemas never gain the argument --------------------------


async def test_mutating_tools_reject_no_all_users_arg() -> None:
    async with h.test_server(_tokens(), _ok_handler) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(client, "tools/list", {}, h.TOK_A)
        schemas = {
            t["name"]: t.get("inputSchema", {})
            for t in resp.payload["result"]["tools"]
        }
        for name in MUTATING_TOOLS:
            assert name in schemas, f"{name} not served"
            properties = schemas[name].get("properties", {})
            assert "all_users" not in properties, (
                f"mutating tool {name} gained all_users — read-only widening "
                "must never reach a mutating schema"
            )


# --- 5. The download (streaming) path forwards the parameter -------------------


async def test_download_forwarding() -> None:
    small = b'{"site": {}, "products": [{"id": 1}], "metadata": {}}'

    def small_file(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=small)

    async with h.test_server(_tokens(), small_file) as server:
        result = await _call(
            server, "download_job_output", {"job_id": 1, "all_users": True}
        )
        assert result["isError"] is False
        params = _params_for(server, "/api/v1/jobs/1/output/download")
        assert params.get("all_users") == "true"


# --- 6. W84 restart_job tool (service-side repair, wave-86) --------------------
# The partner restart endpoint existed since W84 but the MCP tool never did
# (pre-existing gap; service-side D1 failed). This pins the repaired tool's
# passthrough shape: POST + body forwarded, mutating schema, no all_users arg.


async def test_restart_job_forwards_post_and_body() -> None:
    seen: dict[str, object] = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"ok": True})

    async with h.test_server(_tokens(), ok) as server:
        result = await _call(
            server,
            "restart_job",
            {
                "job_id": 7,
                "notes": "fix the price mapping",
                "target_fields": ["price", "title"],
            },
        )
        assert result["isError"] is False
        assert seen["method"] == "POST"
        assert seen["path"] == "/api/v1/jobs/7/restart"
        assert seen["body"] == {
            "notes": "fix the price mapping",
            "target_fields": ["price", "title"],
        }


async def test_restart_job_absent_body_fields_not_sent() -> None:
    seen: dict[str, object] = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"ok": True})

    async with h.test_server(_tokens(), ok) as server:
        result = await _call(server, "restart_job", {"job_id": 7})
        assert result["isError"] is False
        assert seen["body"] == {}
