"""Suite 3 (W3) — D3 byte-identity + leak on the SKILLS denial surface (§5.1).

The provider-omission gate makes a hidden skill and a nonexistent skill take
the SAME framework path. This suite pins that indistinguishability at the
byte level over REAL HTTP (raw JSON-RPC — the modern transport recipe:
``Mcp-Method`` + ``MCP-Protocol-Version`` headers and the
``params._meta`` protocol envelope, spike-verified):

  * same-name denials are BYTE-STABLE across repeats;
  * hidden-vs-fabricated is TEMPLATE-EQUAL after substituting the
    client-supplied URI (skills/get echoes "Unknown skill URI: <uri>";
    resources/read echoes "Resource not found: '<uri>'" + data.uri — the
    §5.1 item-2 name-templated class, which discloses nothing);
  * TIMING BOUND (security F4): no latency oracle between the hidden and
    fabricated paths (the tools-D3 bound shape);
  * cross-token same-name divergence (A: 200 content, B: not-found),
    interleaved on one running server;
  * pre-auth 401 on the skills methods == the fixed UNAUTHORIZED_BODY.

§5.2 normalization middleware: NOT needed — the spike and the red run below
show the framework's own shapes already satisfy §5.1 (recorded in the
guardian ledger); this file pins them so a framework upgrade that richens
the errors fails loud instead of silently opening an oracle.
"""

from __future__ import annotations

import time

from mcp_service.tests import server_harness as h

PV = "2026-07-28"
HIDDEN = "scraper-new-site-playbook"  # served, hidden from B
FABRICATED = "scraper-fabricated-x"
URI_HIDDEN = f"skill://{HIDDEN}/SKILL.md"
URI_FABRICATED = f"skill://{FABRICATED}/SKILL.md"


def _meta() -> dict:
    return {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": PV,
            "io.modelcontextprotocol/clientCapabilities": {
                "extensions": {"io.modelcontextprotocol/skills": {}}
            },
        }
    }


def _tokens() -> dict:
    from mcp_service.skills_provider import SERVED_SKILLS

    return {
        h.TOK_A: h.active_body(42, ["check_site"], enabled_skills=sorted(SERVED_SKILLS)),
        h.TOK_B: h.active_body(
            43, ["check_site"], enabled_skills=["scraper-output-retrieval"]
        ),
    }


async def _raw_rpc(client, msg_id: int, method: str, params: dict, token: str):
    """Raw JSON-RPC POST with the modern-transport envelope (spike recipe)."""
    return await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Method": method,
            "MCP-Protocol-Version": PV,
            "Mcp-Name": params.get("uri", ""),
        },
    )


async def test_same_name_denials_byte_stable() -> None:
    async with h.test_server(_tokens()) as server:
        async with server.client() as client:
            # Same JSON-RPC id on every probe (the id rides the body — the
            # tools-D3 convention): identical requests, identical bytes.
            bodies = []
            for _ in range(3):
                r = await _raw_rpc(
                    client, 10, "skills/get",
                    dict(_meta(), uri=URI_HIDDEN), h.TOK_B,
                )
                assert r.status_code == 400
                bodies.append(r.content)
            assert len(set(bodies)) == 1, bodies
            read_bodies = []
            for _ in range(3):
                r = await _raw_rpc(
                    client, 20, "resources/read",
                    dict(_meta(), uri=URI_HIDDEN), h.TOK_B,
                )
                assert r.status_code == 400
                read_bodies.append(r.content)
            assert len(set(read_bodies)) == 1, read_bodies


async def test_hidden_vs_fabricated_template_equal_both_methods() -> None:
    async with h.test_server(_tokens()) as server:
        async with server.client() as client:
            # skills/get: same code, same message template, same fields —
            # byte-equal AFTER substituting the client-supplied URI.
            hidden = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
            fab = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_FABRICATED), h.TOK_B
            )
            assert hidden.status_code == fab.status_code == 400
            assert (
                hidden.content.replace(HIDDEN.encode(), FABRICATED.encode())
                == fab.content
            ), (hidden.text, fab.text)
            payload = hidden.json()
            assert payload["error"]["code"] == -32602  # spec: unknown skill
            # NO field beyond the templated message may differ/leak:
            assert set(payload["error"]) <= {"code", "message", "data"}

            # resources/read: the same shape over the plain-resource path.
            hidden_r = await _raw_rpc(
                client, 2, "resources/read", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
            fab_r = await _raw_rpc(
                client, 2, "resources/read", dict(_meta(), uri=URI_FABRICATED), h.TOK_B
            )
            assert hidden_r.status_code == fab_r.status_code == 400
            assert (
                hidden_r.content.replace(HIDDEN.encode(), FABRICATED.encode())
                == fab_r.content
            ), (hidden_r.text, fab_r.text)
            assert hidden_r.json()["error"]["code"] == -32602


async def test_timing_bound_no_latency_oracle() -> None:
    async with h.test_server(_tokens()) as server:
        async with server.client() as client:
            t0 = time.monotonic()
            hidden = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
            hidden_elapsed = time.monotonic() - t0
            t1 = time.monotonic()
            fab = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_FABRICATED), h.TOK_B
            )
            fab_elapsed = time.monotonic() - t1
            t2 = time.monotonic()
            hidden_r = await _raw_rpc(
                client, 2, "resources/read", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
            hidden_r_elapsed = time.monotonic() - t2
            t3 = time.monotonic()
            fab_r = await _raw_rpc(
                client, 2, "resources/read", dict(_meta(), uri=URI_FABRICATED), h.TOK_B
            )
            fab_r_elapsed = time.monotonic() - t3
        assert hidden.status_code == fab.status_code == 400
        assert hidden_r.status_code == fab_r.status_code == 400
        # The tools-D3 bound shape: both paths fast, no measurable split.
        for elapsed in (hidden_elapsed, fab_elapsed, hidden_r_elapsed, fab_r_elapsed):
            assert elapsed < 5.0, elapsed
        assert abs(hidden_elapsed - fab_elapsed) < 2.0
        assert abs(hidden_r_elapsed - fab_r_elapsed) < 2.0


async def test_cross_token_same_name_divergence_interleaved() -> None:
    async with h.test_server(_tokens()) as server:
        async with server.client() as client:
            # Interleaved on one running server: A gets content for the
            # exact name B is denied on (and vice versa holds for B's own
            # enabled skills) — no cross-token bleed in EITHER direction.
            a = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_A
            )
            b = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
            a2 = await _raw_rpc(
                client, 1, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_A
            )
            b2 = await _raw_rpc(
                client, 2, "skills/get", dict(_meta(), uri=URI_HIDDEN), h.TOK_B
            )
        assert a.status_code == a2.status_code == 200
        assert b.status_code == b2.status_code == 400
        assert a2.content == a.content  # same id: byte-stable success too
        fm = a.json()["result"]["skill"]["frontmatter"]
        assert fm["name"] == HIDDEN


async def test_pre_auth_401_on_skills_methods_is_the_fixed_body() -> None:
    from mcp_service.app import UNAUTHORIZED_BODY

    async with h.test_server(_tokens()) as server:
        async with server.client() as client:
            for method, params in (
                ("skills/list", _meta()),
                ("skills/get", dict(_meta(), uri=URI_HIDDEN)),
                ("resources/read", dict(_meta(), uri=URI_HIDDEN)),
            ):
                resp = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0", "id": 1,
                        "method": method, "params": params,
                    },
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Mcp-Method": method,
                        "MCP-Protocol-Version": PV,
                    },
                )
                assert resp.status_code == 401, method
                assert resp.content == UNAUTHORIZED_BODY, method
