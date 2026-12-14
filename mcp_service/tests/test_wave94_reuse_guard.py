"""wave-94 consent guard — tests 27a-d + 27-docstring (plan_impl_consent.md §3).

The guard: ``create_job`` asks the user via protocol-native elicitation when
the upstream refuses the create with 422 ``reuse_consent_required`` (the
django-side consent gate is the SINGLE eligibility authority — the tool calls
upstream FIRST and never re-implements eligibility), translates the answer
into ``re_use_scraper_if_exists`` on the re-round, and honors an explicit
flag by skipping the guard entirely.

The seam: ``server_harness`` plays the django partner API with a
MockTransport that scripts the 422 consent envelope for flag-less creates
and 200 job JSON for flag-bearing ones, so every test here drives the REAL
app assembly (real middleware chain, real usage accounting, real elicitation
loop over HTTP — the server_harness W5 pattern).

Round counting per the binding test table: round 1 = one upstream call (the
refused flag-less create); the re-round goes straight to answer handling
(E1 step 3 — a declined answer makes NO second upstream call because the
create was already refused; an accepted answer makes exactly ONE
flag-bearing call). Round 1 is the only round that may discover non-consent
errors, and those re-raise unchanged.

Secrets discipline: all credentials synthetic (server_harness fixtures;
never printed).
"""

from __future__ import annotations

import json

import httpx
import pytest

from mcp_service.tests import server_harness as h

JOB_JSON = {"job_id": 9001, "state": "inprogress"}

CREATE_ARGS = {
    "url": "https://example.com/p/1",
    "input_mode": "list_page",
    "listing_urls": ["https://example.com/c/all"],
    "target_fields": ["title"],
}

# The django-side 422 envelope (sync_api.yaml §1.5 shape) the guard must
# translate into an ask; message flows VERBATIM into the elicitation.
CONSENT_422 = {
    "code": "reuse_consent_required",
    "message": (
        "This site already has a passing scraper (job #806). Re-send with "
        '"re_use_scraper_if_exists": true to reuse it (baseline-tested; a '
        "failed baseline falls back to a full build within the same job) "
        "or false to build fresh."
    ),
    "details": {
        "flag": "re_use_scraper_if_exists",
        "prior_job": {"job_id": 806},
        "evidence": "passing test report",
    },
}


def _tokens() -> dict:
    from mcp_service.tools import CATALOG_META

    return {h.TOK_A: h.active_body(42, sorted(CATALOG_META))}


def _consent_seam():
    """Partner seam: flag-less create → the 422 consent envelope; a
    flag-bearing create → 200 job JSON; other paths → 200 job JSON."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode() or "{}")
        if (
            request.url.path == "/api/v1/jobs"
            and body.get("re_use_scraper_if_exists") is None
        ):
            return httpx.Response(422, json=CONSENT_422)
        return httpx.Response(200, json=JOB_JSON)

    return handler


def _open_seam():
    """Partner seam for a NON-eligible site: everything 200s (no consent
    gate fires upstream)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=JOB_JSON)

    return handler


def _elicitor(recorder: list, answer):
    """fastmcp ElicitationHandler contract: (message, response_type, params,
    request_context) → awaitable of dict | ElicitResult."""

    async def handler(message, response_type, params, request_context):
        recorder.append(message)
        return answer

    return handler


async def test_27a_guard_round_trip_accept_reuse() -> None:
    from fastmcp import Client

    asked: list[str] = []
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, {"reuse_scraper": "reuse"}),
        ) as client:
            result = await client.call_tool("create_job", dict(CREATE_ARGS))

    assert result.is_error is False
    assert result.data == JOB_JSON
    requests = server.harness.upstream_requests
    assert len(requests) == 2, f"expected 2 upstream calls, got {len(requests)}"
    first = json.loads(requests[0].content.decode())
    second = json.loads(requests[1].content.decode())
    assert "re_use_scraper_if_exists" not in first, "round 1 must be flag-less"
    assert second["re_use_scraper_if_exists"] is True
    assert len(asked) == 1, f"the elicitation handler ran {len(asked)} times"
    # The upstream message flows verbatim into the elicitation (§7).
    assert "re_use_scraper_if_exists" in (asked[0] or "")


async def test_27a_fresh_accept_builds_full_pipeline() -> None:
    from fastmcp import Client

    asked: list[str] = []
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, {"reuse_scraper": "fresh"}),
        ) as client:
            result = await client.call_tool("create_job", dict(CREATE_ARGS))

    assert result.is_error is False
    assert result.data == JOB_JSON
    requests = server.harness.upstream_requests
    assert len(requests) == 2, f"expected 2 upstream calls, got {len(requests)}"
    second = json.loads(requests[1].content.decode())
    assert second["re_use_scraper_if_exists"] is False
    assert len(asked) == 1


async def test_27a_decline_returns_honest_not_created() -> None:
    from fastmcp import Client
    from mcp.types import ElicitResult

    asked: list[str] = []
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, ElicitResult(action="decline")),
        ) as client:
            result = await client.call_tool("create_job", dict(CREATE_ARGS))

    assert result.is_error is False
    assert result.data == {
        "status": "not_created",
        "reason": "user declined the reuse prompt",
    }
    requests = server.harness.upstream_requests
    # NO second upstream call — the create was already refused before the
    # ask; there is nothing to decline against (v4-E1 step 3).
    assert len(requests) == 1, f"expected 1 upstream call, got {len(requests)}"
    first = json.loads(requests[0].content.decode())
    assert "re_use_scraper_if_exists" not in first
    assert len(asked) == 1


async def test_27b_ask_round_usage_accounting() -> None:
    from fastmcp import Client

    asked: list[str] = []
    result = None
    raised: Exception | None = None
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, {"reuse_scraper": "reuse"}),
        ) as client:
            try:
                result = await client.call_tool("create_job", dict(CREATE_ARGS))
            except Exception as exc:  # noqa: BLE001 — captured so the usage
                # assertions below still run; re-asserted below.
                raised = exc
        rows = [
            r for r in server.harness.usage_rows() if r["tool"] == "create_job"
        ]

    # E3: an ask round IS a call — the InputRequiredToolResult carries
    # is_error False, so UsageAuditMiddleware records ok with ZERO
    # middleware changes. One row per round, both ok.
    assert len(rows) == 2, f"expected one usage row per round, got {rows}"
    assert all(
        r["ok"] is True and r["error_class"] == "" for r in rows
    ), f"ask/final rounds must both classify ok, got {rows}"
    assert raised is None, f"the call raised instead of asking: {raised!r}"
    assert result is not None and result.is_error is False
    first = json.loads(server.harness.upstream_requests[0].content.decode())
    assert "re_use_scraper_if_exists" not in first, (
        "the ask round must not create anything — nothing rides the flag"
    )


async def test_27c_non_eliciting_client_fails_honestly() -> None:
    from fastmcp import Client
    from mcp.shared.exceptions import MCPError

    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(f"{server.base_url}/mcp", auth=h.TOK_A) as client:
            with pytest.raises(MCPError, match="Elicitation not supported"):
                await client.call_tool("create_job", dict(CREATE_ARGS))

    requests = server.harness.upstream_requests
    # The refused create, and NO flag-bearing retry — the honest failure
    # mode (v4-E4); no job was created.
    assert len(requests) == 1, f"expected 1 upstream call, got {len(requests)}"
    first = json.loads(requests[0].content.decode())
    assert "re_use_scraper_if_exists" not in first
    rows = [
        r for r in server.harness.usage_rows() if r["tool"] == "create_job"
    ]
    # [PLAN DEVIATION, documented] the plan's 27c predicted "no ok usage
    # row (tool_error/upstream_error)" — but the MCPError is raised
    # CLIENT-side AFTER the server completed round 1, whose result is an
    # InputRequiredToolResult with is_error False: the ask round IS an ok
    # call (ledger R12's own live-verified fact, and the same mechanics
    # test 27b pins). The load-bearing 27c invariants stand: the raise, no
    # flag-bearing retry, no job created. The row is pinned as the ask
    # round (ok) rather than the plan's mispredicted error row.
    assert len(rows) == 1, f"expected exactly the ask-round row, got {rows}"
    assert rows[0]["ok"] is True and rows[0]["error_class"] == "", (
        f"the ask round must classify ok, got {rows[0]}"
    )


async def test_27d_flag_true_skips_guard_one_round() -> None:
    from fastmcp import Client

    asked: list[str] = []
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, {"reuse_scraper": "reuse"}),
        ) as client:
            result = await client.call_tool(
                "create_job", {**CREATE_ARGS, "re_use_scraper_if_exists": True}
            )
            assert result.is_error is False
            assert result.data == JOB_JSON
            assert len(server.harness.upstream_requests) == 1, (
                "flag present → exactly ONE round"
            )
            body = json.loads(
                server.harness.upstream_requests[0].content.decode()
            )
            assert body["re_use_scraper_if_exists"] is True

    assert asked == [], "the guard must never fire when the flag is present"


async def test_27d_flag_false_skips_guard_one_round() -> None:
    from fastmcp import Client

    asked: list[str] = []
    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=_elicitor(asked, {"reuse_scraper": "reuse"}),
        ) as client:
            result = await client.call_tool(
                "create_job", {**CREATE_ARGS, "re_use_scraper_if_exists": False}
            )
            assert result.is_error is False
            assert result.data == JOB_JSON
            assert len(server.harness.upstream_requests) == 1
            body = json.loads(
                server.harness.upstream_requests[0].content.decode()
            )
            assert body["re_use_scraper_if_exists"] is False

    assert asked == [], "the guard must never fire when the flag is present"


async def test_27d_non_eligible_flag_absent_passes_through() -> None:
    """Regression pin (plan §3 27d tail): a non-eligible site + no flag is
    byte-identical to today — one round, no ask, normal create."""
    from fastmcp import Client

    async with h.test_server(_tokens(), _open_seam()) as server:
        async with Client(f"{server.base_url}/mcp", auth=h.TOK_A) as client:
            result = await client.call_tool("create_job", dict(CREATE_ARGS))
            assert result.is_error is False
            assert result.data == JOB_JSON
            assert len(server.harness.upstream_requests) == 1
            body = json.loads(
                server.harness.upstream_requests[0].content.decode()
            )
            assert "re_use_scraper_if_exists" not in body


async def test_27_docstring_mandate_surfaced() -> None:
    from fastmcp import Client

    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(f"{server.base_url}/mcp", auth=h.TOK_A) as client:
            tools = await client.list_tools()

    by_name = {t.name: t for t in tools}
    desc = by_name["create_job"].description or ""
    assert "re_use_scraper_if_exists" in desc, (
        f"docstring must name the flag; got: {desc!r}"
    )
    assert "elicitation" in desc.lower(), (
        f"docstring must disclose the ask; got: {desc!r}"
    )


async def test_27e_elicitation_schema_is_base_spec() -> None:
    """[w94b prod finding 2026-12-14] The reuse elicitation's requestedSchema
    must be a BASE-spec primitive property (type+enum) — the SEP-1330
    oneOf/const/title shape is rejected by Claude Code's client validator
    ("Invalid elicitation request") BEFORE any user prompt, which kills the
    guard for exactly the clients the contract targets. Pin the base shape:
    string enum, no oneOf/const anywhere in the schema; the option
    explanations ride the message (suffix), not oneOf titles."""
    from fastmcp import Client

    captured: list = []

    async def capture(message, response_type, params, request_context):
        captured.append(params)
        return {"reuse_scraper": "reuse"}

    async with h.test_server(_tokens(), _consent_seam()) as server:
        async with Client(
            f"{server.base_url}/mcp",
            auth=h.TOK_A,
            elicitation_handler=capture,
        ) as client:
            result = await client.call_tool("create_job", dict(CREATE_ARGS))

    assert result.is_error is False
    assert len(captured) == 1, f"guard asked {len(captured)} times"
    params = captured[0]
    schema = getattr(params, "requested_schema", None) or getattr(
        params, "requestedSchema", None
    )
    raw = json.dumps(schema, default=str)
    prop = schema["properties"]["reuse_scraper"]
    assert prop.get("type") == "string", f"property must be string: {raw!r}"
    assert prop.get("enum") == ["reuse", "fresh"], f"enum mismatch: {raw!r}"
    assert "oneOf" not in raw and '"const"' not in raw, (
        f"SEP-1330 shapes regress the guard for base-spec clients: {raw!r}"
    )
    # option explanations ride the MESSAGE (base-spec clients get no titles)
    assert "falls back to a full build" in (params.message or "")
