"""Upstream seam + MCP-layer caps (arch §3.3 table, §4.2; contract §7).

Unit level against ``httpx.MockTransport`` (no server needed):
  * non-2xx partner responses -> ToolError carrying ONLY the envelope's
    code/message — never URL, headers, or tracebacks;
  * timeouts / unreachable upstream -> generic client-safe errors with the
    right accounting class;
  * the X-API-Key header forwards the introspected upstream key verbatim;
  * follow_redirects=False (contract §2 — a path drift fails loud).

Server level (harness): the download byte cap, the page_size clamps, and
the scraper-code truncation pointer.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_service.tests import server_harness as h

KEY = h.UPSTREAM_KEY


def make_upstream(handler, **overrides):
    from mcp_service.upstream import UpstreamClient

    params = {"base_url": h.SEAM_BASE, "transport": httpx.MockTransport(handler)}
    params.update(overrides)
    return UpstreamClient(**params)


# --- Unit: partner-envelope error mapping (§4.2) -------------------------------


async def test_non_2xx_maps_to_envelope_code_and_message_only() -> None:
    from fastmcp.exceptions import ToolError

    up = make_upstream(
        lambda req: httpx.Response(
            404, json={"code": "not_found", "message": "Job 999 does not exist"}
        )
    )
    try:
        await up.request("GET", "/api/v1/jobs/999", api_key=KEY)
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        message = str(exc)
        assert "not_found" in message
        assert "Job 999 does not exist" in message
        # NEVER the transport detail: no URL, no path, no headers, no status.
        assert "http" not in message.lower()
        assert "/api/v1" not in message
        assert "404" not in message
        assert "x-api-key" not in message.lower()
        assert "traceback" not in message.lower()
    finally:
        await up.aclose()


async def test_non_json_error_body_maps_to_generic_message() -> None:
    from fastmcp.exceptions import ToolError

    up = make_upstream(lambda req: httpx.Response(502, text="<html>bad gateway</html>"))
    try:
        await up.request("GET", "/api/v1/jobs/1", api_key=KEY)
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        message = str(exc)
        assert "http" not in message.lower()
        assert "/api/v1" not in message
        assert "<html>" not in message  # raw body never forwarded
    finally:
        await up.aclose()


async def test_timeout_maps_to_timeout_class() -> None:
    from mcp_service.upstream import UpstreamTimeoutError

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    up = make_upstream(slow)
    try:
        await up.request("GET", "/api/v1/jobs/1", api_key=KEY, timeout_s=0.2)
        raise AssertionError("expected UpstreamTimeoutError")
    except UpstreamTimeoutError as exc:
        assert exc.error_class == "timeout"
        assert "http" not in str(exc).lower()
    finally:
        await up.aclose()


async def test_unreachable_upstream_maps_to_unavailable() -> None:
    from mcp_service.upstream import UpstreamUnavailableError

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    up = make_upstream(dead)
    try:
        await up.request("GET", "/api/v1/jobs/1", api_key=KEY)
        raise AssertionError("expected UpstreamUnavailableError")
    except UpstreamUnavailableError as exc:
        assert exc.error_class == "upstream_error"
        assert "http" not in str(exc).lower()
    finally:
        await up.aclose()


async def test_upstream_key_forwarded_verbatim_and_redirects_not_followed() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/redirect-me"):
            return httpx.Response(301, headers={"Location": "/api/v1/jobs/1"})
        seen["key"] = request.headers.get("X-API-Key", "")
        return httpx.Response(200, json={"ok": True})

    up = make_upstream(handler)
    try:
        await up.request("GET", "/api/v1/jobs/1", api_key=KEY)
        assert seen["key"] == KEY

        # A redirect is a path drift — it must surface as an error, never be
        # silently followed (contract §2).
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError):
            await up.request("GET", "/api/v1/jobs/1/redirect-me", api_key=KEY)
    finally:
        await up.aclose()


def test_upstream_timeout_budgets_are_pinned() -> None:
    # arch §4.2: default 30 s; discover_fields 90 s; download 120 s.
    from mcp_service import upstream as upstream_mod

    assert upstream_mod.DEFAULT_TIMEOUT_S == 30.0
    assert upstream_mod.DISCOVER_FIELDS_TIMEOUT_S == 90.0
    assert upstream_mod.DOWNLOAD_TIMEOUT_S == 120.0


def test_cap_defaults_are_pinned() -> None:
    from mcp_service import config

    assert config.DOWNLOAD_CAP_BYTES == 5 * 1024 * 1024  # binding decision 2
    assert config.OUTPUT_PAGE_SIZE_CAP == 200
    assert config.LIST_PAGE_SIZE_CAP == 100
    assert config.settings.download_cap_bytes == 5 * 1024 * 1024
    assert config.settings.output_page_size_cap == 200
    assert config.settings.list_page_size_cap == 100


# --- Server level: caps enforced at the MCP layer (§3.3 table) -----------------


def _tokens() -> dict:
    from mcp_service.tools import CATALOG_META

    return {h.TOK_A: h.active_body(42, sorted(CATALOG_META))}


def _recorded_params(server) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for request in server.harness.upstream_requests:
        out[request.url.path] = dict(request.url.params)
    return out


async def test_download_refuses_over_cap_with_pointer_error() -> None:
    five_mb = 5 * 1024 * 1024

    def oversized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (five_mb + 1))

    async with h.test_server(_tokens(), oversized) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "download_job_output", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
        payload = resp.payload
        assert payload["result"]["isError"] is True
        text = payload["result"]["content"][0]["text"]
        assert "get_job_output" in text  # the paging pointer (decision 2)


async def test_download_under_cap_succeeds() -> None:
    small = b'{"site": {}, "products": [{"id": 1}], "metadata": {}}'

    def small_file(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=small)

    async with h.test_server(_tokens(), small_file) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "download_job_output", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
        assert resp.payload["result"]["isError"] is False
        structured = resp.payload["result"].get("structuredContent", {})
        assert structured.get("products") == [{"id": 1}]


async def test_get_job_output_page_size_clamped_to_200() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [], "total_items": 0})

    async with h.test_server(_tokens(), ok) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_output", "arguments": {"job_id": 1, "page_size": 500}},
                h.TOK_A,
            )
        assert resp.payload["result"]["isError"] is False
        params = _recorded_params(server)
        assert params["/api/v1/jobs/1/output"]["page_size"] == "200"


async def test_list_jobs_page_size_clamped_to_100() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jobs": [], "total_items": 0})

    async with h.test_server(_tokens(), ok) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "list_jobs", "arguments": {"page_size": 500}},
                h.TOK_A,
            )
        assert resp.payload["result"]["isError"] is False
        params = _recorded_params(server)
        assert params["/api/v1/jobs"]["page_size"] == "100"


async def test_scraper_code_truncated_past_cap_with_pointer() -> None:
    from mcp_service import config

    cap = config.settings.scraper_code_cap_bytes
    long_code = "# line\n" * (cap // 6 + 100)

    def code(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": long_code, "filename": "x_scraper.py", "size_bytes": len(long_code), "url": "/api/v1/jobs/1/scraper-code"},
        )

    async with h.test_server(_tokens(), code) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_scraper_code", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
        structured = resp.payload["result"]["structuredContent"]
        assert structured["truncated"] is True
        assert len(structured["code"].encode()) <= cap
        assert len(structured["code"].encode()) < len(long_code.encode())
        assert structured["size_bytes"] == len(long_code)  # true size kept
