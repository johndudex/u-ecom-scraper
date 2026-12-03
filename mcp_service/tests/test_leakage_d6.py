"""D6 — leakage scanner: ZERO internal markers on every client-reachable
surface of the tool layer.

Swept surfaces (all via the in-process harness server, real HTTP):
  * tools/list output — every tool name, description, input schema,
    output schema, and annotations, serialized verbatim;
  * tool error bodies — unknown tool, disabled tool, upstream partner
    error, over-cap download, invalid arguments;
  * the auth-failure 401 body, /health body, and /internal/catalog body.

Marker vocabulary (mandate D6): internal hostnames and service names,
credential header/env names, storage paths, framework names, traceback
shapes, and port numbers. The scan is case-insensitive; 4+ digit
standalone numbers are treated as port-shaped.
"""

from __future__ import annotations

import json
import re

from mcp_service.tests import server_harness as h

MARKERS: tuple[str, ...] = (
    # internal hosts / service names
    "railway.internal",
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "browser-service",
    "browser_service",
    "file-master",
    "file_master",
    "mcp_service",
    "django",
    "postgres",
    "redis",
    "celery",
    "fastmcp",
    "uvicorn",
    "starlette",
    # credential material names (header + env)
    "x-api-key",
    "x-mcp-service-secret",
    "key_hash",
    "mcp_service_secret",
    "mcp_pairing_encryption_key",
    "model_config_encryption_key",
    "upstream_api_key",
    "paired_key_secret",
    # storage paths
    "workspace/",
    "scrapers/",
    ".env",
    # framework / debugging shapes
    "traceback",
    "most recent call last",
    'file "',
)

# Port-shaped numbers: 4-5 digit standalone integers (8000/8003/5555 class).
_PORT_RE = re.compile(r"(?<![\w./])\d{4,5}(?![\w./])")

# Legit numeric content that appears in hand-vetted descriptions (sizes,
# counts, caps, timeouts) — 4+ digit numbers are NOT allowed anywhere, so
# no allowlist is needed; if one ever becomes necessary that is a red flag.


def scan(text: str, surface: str, failures: list[str]) -> None:
    lowered = text.lower()
    for marker in MARKERS:
        if marker in lowered:
            failures.append(f"{surface}: marker {marker!r} leaked: {text[:400]!r}")
    for match in _PORT_RE.finditer(text):
        failures.append(
            f"{surface}: port-shaped number {match.group()!r} leaked: {text[:400]!r}"
        )


def strip_framework_meta(payload: dict, failures: list[str]) -> dict:
    """Remove — under assertion — the ONE framework-hardwired wire field
    before scanning the tools/list payload.

    FastMCP 4.2.6's ``Component.get_meta()`` UNCONDITIONALLY injects
    ``_meta.fastmcp = {"tags": [...], ...}`` into every listed tool; no
    tool-level or server-level setting suppresses it (verified in the
    installed source — it merges OVER whatever ``meta`` the tool carries).
    That namespace key is the framework's own extension envelope, identical
    on every FastMCP server, and carries no site data — protocol structure,
    not a leak surface. The exclusion below is therefore an ALLOWLIST, not
    a blind drop: the stripped ``_meta`` must contain exactly the known
    benign keys, or this test fails loud (so a future framework version
    putting anything richer there gets caught, not excused)."""
    tools = payload.get("result", {}).get("tools", [])
    for tool in tools:
        meta = tool.pop("_meta", None)
        if meta is None:
            continue
        if not isinstance(meta, dict) or set(meta) - {"fastmcp"}:
            failures.append(
                f"tools/list _meta richer than the known-benign shape: {meta!r}"
            )
        fastmcp_ns = meta.get("fastmcp")
        if not isinstance(fastmcp_ns, dict) or set(fastmcp_ns) - {"tags", "version"}:
            failures.append(
                f"tools/list _meta.fastmcp carries unexpected keys: {fastmcp_ns!r}"
            )
    return payload


def _tokens() -> dict:
    from mcp_service.tools import CATALOG_META

    return {h.TOK_A: h.active_body(42, sorted(CATALOG_META))}


def _upstream_handler(request):
    import httpx

    path = request.url.path
    if path.endswith("/output/download"):
        return httpx.Response(200, json={"site": {}, "products": [], "metadata": {}})
    if path.endswith("/jobs/1"):
        return httpx.Response(200, json={"job_id": 1, "state": "inprogress"})
    return httpx.Response(
        404, json={"code": "not_found", "message": "Job 1 does not exist"}
    )


async def test_no_internal_markers_on_any_client_surface() -> None:
    failures: list[str] = []
    async with h.test_server(_tokens(), _upstream_handler) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)

            # --- tools/list: names, descriptions, schemas, annotations -----
            listing = await server.rpc(client, "tools/list", {}, h.TOK_A)
            tools = listing.payload["result"]["tools"]
            # [AUTHORIZED EDIT 2026-12-03 wave-86] 17 -> 18 (restart_job repair).
            assert len(tools) == 18
            scan(
                json.dumps(strip_framework_meta(listing.payload, failures)),
                "tools/list payload",
                failures,
            )
            for tool in tools:
                scan(tool.get("name", ""), f"tool name {tool.get('name')}", failures)
                scan(tool.get("description", ""), f"description of {tool['name']}", failures)
                scan(json.dumps(tool.get("inputSchema", {})), f"inputSchema of {tool['name']}", failures)
                if tool.get("outputSchema"):
                    scan(json.dumps(tool["outputSchema"]), f"outputSchema of {tool['name']}", failures)
                scan(json.dumps(tool.get("annotations", {})), f"annotations of {tool['name']}", failures)

            # --- error bodies ------------------------------------------------
            error_surfaces: list[tuple[str, object]] = []

            resp = await server.rpc(
                client, "tools/call", {"name": "no_such_tool", "arguments": {}}, h.TOK_A
            )
            error_surfaces.append(("unknown-tool error", resp))

            # a tool that exists but is disabled for token B
            from mcp_service.tools import CATALOG_META

            disabled_name = sorted(CATALOG_META)[0]
            tokens = server.harness.tokens
            tokens[h.TOK_B] = h.active_body(
                43, [n for n in sorted(CATALOG_META) if n != disabled_name]
            )
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": disabled_name, "arguments": {}},
                h.TOK_B,
            )
            error_surfaces.append(("disabled-tool error", resp))

            # upstream partner error (envelope code/message only)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_status", "arguments": {"job_id": 999}},
                h.TOK_A,
            )
            error_surfaces.append(("upstream-error body", resp))

            # invalid arguments for an enabled tool
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_status", "arguments": {"job_id": "not-an-int"}},
                h.TOK_A,
            )
            error_surfaces.append(("invalid-args body", resp))

            # successful structured result (also client-visible)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "get_job_status", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
            scan(resp.text, "successful tool result body", failures)

            for surface, r in error_surfaces:
                assert r.status_code == 200  # tool errors ride isError results
                scan(r.text, surface, failures)

            # --- auth + shell surfaces --------------------------------------
            no_auth = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert no_auth.status_code == 401
            scan(no_auth.text, "401 body", failures)

            health = await client.get("/health")
            assert health.status_code == 200
            scan(health.text, "/health body", failures)

            catalog = await client.get(
                "/internal/catalog",
                headers={"X-MCP-Service-Secret": "wrong-secret"},
            )
            assert catalog.status_code == 403
            scan(catalog.text, "/internal/catalog refusal body", failures)

    assert not failures, "\n".join(failures)


async def test_over_cap_download_error_body_is_clean() -> None:
    # The byte-cap refusal is a client-visible error body — scan it too.
    import httpx

    five_mb = 5 * 1024 * 1024

    def oversized(request):
        return httpx.Response(
            200, content=b"x" * (five_mb + 1), headers={"content-type": "application/json"}
        )

    failures: list[str] = []
    async with h.test_server(_tokens(), oversized) as server:
        async with server.client() as client:
            await server.initialize(client, h.TOK_A)
            resp = await server.rpc(
                client,
                "tools/call",
                {"name": "download_job_output", "arguments": {"job_id": 1}},
                h.TOK_A,
            )
        assert resp.payload["result"]["isError"] is True
        text = resp.payload["result"]["content"][0]["text"]
        assert "get_job_output" in text  # the pointer (binding decision 2)
        scan(text, "over-cap download error", failures)

    assert not failures, "\n".join(failures)


# ── [mcp-skills W3] The four NEW client-visible surfaces (plan §5.3) ──────────
# skills/list payload (names, descriptions, manifest URIs/digests/sizes),
# skills/get metadata, SKILL.md content via resources/read, and every new
# denial body. Same vocabulary (MARKERS + _PORT_RE) — this file IS the one
# vocabulary. _meta.fastmcp gets the same ALLOWLIST treatment as
# strip_framework_meta (allowlisted shape or fail loud).

_PV = "2026-07-28"


def _skills_meta() -> dict:
    return {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": _PV,
            "io.modelcontextprotocol/clientCapabilities": {
                "extensions": {"io.modelcontextprotocol/skills": {}}
            },
        }
    }


def _assert_meta_benign(node, surface: str, failures: list[str]) -> None:
    """Recursive _meta allowlist — allowlisted shape or FAIL LOUD (the
    strip_framework_meta rule): ``fastmcp: {tags, version}`` (the framework
    envelope every FastMCP server emits) and
    ``io.modelcontextprotocol/serverInfo: {name, version}`` (the extensions
    protocol's own namespace on extension responses — the SERVER's public
    name/version, both already client-visible via initialize). Anything
    richer gets caught, not excused."""
    if isinstance(node, dict):
        meta = node.get("_meta")
        if meta is not None:
            if not isinstance(meta, dict) or set(meta) - {
                "fastmcp",
                "io.modelcontextprotocol/serverInfo",
            }:
                failures.append(f"{surface}: _meta richer than known-benign: {meta!r}")
            if isinstance(meta, dict):
                ns = meta.get("fastmcp")
                if ns is not None and (
                    not isinstance(ns, dict) or set(ns) - {"tags", "version"}
                ):
                    failures.append(
                        f"{surface}: _meta.fastmcp unexpected keys: {ns!r}"
                    )
                si = meta.get("io.modelcontextprotocol/serverInfo")
                if si is not None and (
                    not isinstance(si, dict) or set(si) - {"name", "version"}
                ):
                    failures.append(
                        f"{surface}: _meta.serverInfo unexpected keys: {si!r}"
                    )
        for value in node.values():
            _assert_meta_benign(value, surface, failures)
    elif isinstance(node, list):
        for value in node:
            _assert_meta_benign(value, surface, failures)


# The ONE narrow numeric exemption on the skills surface: the spec's own
# manifest wire shape REQUIRES a per-file byte size (an integer JSON field),
# and file sizes are legitimately 4-digit — that is structure, not prose.
# Mask exactly `"size": <int>` before the port scan; every PROSE surface
# (descriptions, SKILL.md bodies, denial messages) stays fully scanned.
# Digests cannot trip _PORT_RE (hex runs carry \w boundaries).
_MANIFEST_SIZE_RE = re.compile(r'"size":\s*\d+')


def _mask_manifest_sizes(text: str) -> str:
    return _MANIFEST_SIZE_RE.sub('"size":N', text)


# Second structural mask: the JSON-RPC error CODE field ("code":-32602) —
# the protocol's own required field on every error response, not prose.
_JSONRPC_CODE_RE = re.compile(r'"code":\s*-?\d+')


def _strip_benign_meta(node):
    """Recursively REMOVE _meta keys after _assert_meta_benign validated
    them (the strip_framework_meta treatment, extended to skills/resource
    payloads): the framework's own envelope keys ("fastmcp",
    "io.modelcontextprotocol/serverInfo") are protocol structure identical
    on every server — scanned payloads exclude them, but ONLY after the
    allowlist check above has verified the shape (fail loud, not blind-drop)."""
    if isinstance(node, dict):
        return {
            k: _strip_benign_meta(v)
            for k, v in node.items()
            if k != "_meta"
        }
    if isinstance(node, list):
        return [_strip_benign_meta(v) for v in node]
    return node


async def _d6_rpc(client, msg_id, method, params, token):
    return await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Method": method,
            "MCP-Protocol-Version": _PV,
            "Mcp-Name": params.get("uri", ""),
        },
    )


async def test_no_internal_markers_on_skills_surfaces() -> None:
    from mcp_service.skills_provider import SERVED_SKILLS

    hidden = "scraper-new-site-playbook"
    fab = "skill://scraper-fabricated-d6/SKILL.md"
    tokens = {
        h.TOK_A: h.active_body(42, ["check_site"], enabled_skills=sorted(SERVED_SKILLS)),
        h.TOK_B: h.active_body(
            43, ["check_site"], enabled_skills=["scraper-output-retrieval"]
        ),
    }
    failures: list[str] = []
    async with h.test_server(tokens) as server:
        async with server.client() as client:
            responses = []
            # 1. skills/list payload (full wire text) + structural _meta pass
            r = await _d6_rpc(client, 1, "skills/list", _skills_meta(), h.TOK_A)
            responses.append(("skills/list payload", r))
            _assert_meta_benign(r.json(), "skills/list payload", failures)
            # 2. skills/get metadata (allowed read)
            r = await _d6_rpc(
                client, 2, "skills/get",
                dict(_skills_meta(), uri=f"skill://{hidden}/SKILL.md"), h.TOK_A,
            )
            responses.append(("skills/get metadata", r))
            _assert_meta_benign(r.json(), "skills/get metadata", failures)
            # 3. SKILL.md CONTENT via resources/read (the served bytes)
            r = await _d6_rpc(
                client, 3, "resources/read",
                dict(_skills_meta(), uri=f"skill://{hidden}/SKILL.md"), h.TOK_A,
            )
            responses.append(("resources/read SKILL.md body", r))
            # 4. resources/list (the degradation enumeration channel)
            r = await _d6_rpc(client, 4, "resources/list", _skills_meta(), h.TOK_A)
            responses.append(("resources/list payload", r))
            _assert_meta_benign(r.json(), "resources/list payload", failures)
            # 5. every NEW denial body: hidden + fabricated, both methods
            for i, (method, uri, tok) in enumerate(
                [
                    ("skills/get", f"skill://{hidden}/SKILL.md", h.TOK_B),
                    ("skills/get", fab, h.TOK_B),
                    ("resources/read", f"skill://{hidden}/SKILL.md", h.TOK_B),
                    ("resources/read", fab, h.TOK_B),
                ]
            ):
                r = await _d6_rpc(
                    client, 10 + i, method, dict(_skills_meta(), uri=uri), tok
                )
                responses.append((f"denial body {method}", r))

            for surface, r in responses:
                # ONE prepared text per response, masks documented above:
                # payload surfaces scan the _meta-stripped JSON (every
                # prose byte — names, descriptions, URIs — minus the
                # validated framework envelope); denial bodies scan the raw
                # bytes with the JSON-RPC code field masked.
                try:
                    prepared = json.dumps(_strip_benign_meta(r.json()))
                except ValueError:
                    prepared = r.text
                prepared = _JSONRPC_CODE_RE.sub('"code":N', prepared)
                scan(_mask_manifest_sizes(prepared), surface, failures)

            # Structure check on the exempted field: sizes are real ints
            # inside the spec's 16 MiB per-skill limit (not arbitrary
            # numbers smuggled through the exemption).
            listing = responses[0][1].json()
            for entry in listing.get("result", {}).get("skills", []):
                for res in entry.get("resources") or []:
                    assert isinstance(res.get("size"), int), res
                    assert 0 < res["size"] <= 16 * 1024 * 1024, res

    assert not failures, "\n".join(failures)
