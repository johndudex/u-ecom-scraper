"""W6 D8 E2E runner (arch §9) — the REAL fastmcp.Client over real HTTP
against the RUNNING compose service (no in-memory, no stdio).

Invocation (orchestrated from the host; raw credentials via ENV ONLY —
they never reach disk, logs, or artifacts):

    docker compose --profile full exec -T \\
        -e MCP_E2E_TOKEN_A=<raw> -e MCP_E2E_TOKEN_B=<raw> \\
        -e MCP_E2E_TOKEN_A_ID=<id> -e MCP_E2E_TOKEN_B_ID=<id> \\
        -e MCP_E2E_PREFIX_A=<prefix> -e MCP_E2E_PREFIX_B=<prefix> \\
        -e MCP_E2E_JOB_ID=<fixture job id> \\
        mcp_service python -m mcp_service.e2e.run_e2e

The service must be running with MCP_USAGE_FLUSH=eager for the D4
equality (the orchestrator's temporary compose override sets it for THIS
run only). The runner self-checks that env — same container, same mode.

Sequence (mirrors D8 exactly):
  1. connect by URL → capture ``client.protocol_version`` VERBATIM →
     assert == "2026-07-28" (arch §7 — never a raw initialize read: a raw
     initialize offering 2026-07-28 is answered 2025-11-25 by the
     framework handshake quirk; the negotiated client value is the pin)
  2. token A tools/list (17) vs token B tools/list (16, minus X), calls
     INTERLEAVED (A,B,A,B) against the ONE running server
  3. B calls X vs B calls a never-existed name → BYTE-IDENTICAL error
     bodies (raw HTTP, same JSON-RPC id, captured verbatim); A calls X
     succeeds (control)
  4. cheap calls: validate_schema on a fixture schema (pure function),
     list_jobs + get_job_status against the SEEDED fixture job
  5. ONE deliberately failing call: get_job_status job_id=999999999 →
     isError result — still counted
  6. bad-token connect → 401 → body scanned (no tool names, no internals)
  7. usage equality: the runner emits per-token calls_made; the
     django-side verify script counts rows_created and asserts equality
     (including the failing call and the tools/list rows)

ZERO scrape jobs (cap 0): create_job / discover_fields / check_site are
NEVER called — enforced by an explicit guard on the call ledger.

Artifacts: stdout carries exactly ONE sanitized transcript line
("E2E_TRANSCRIPT <json>"); the orchestrator extracts it to
scratch/mcp/e2e/transcript.json. Token references are PREFIX-ONLY.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

PROTOCOL_PIN = "2026-07-28"  # arch §7: the pin, asserted exactly
X_TOOL = "list_jobs"  # the one tool token B lacks (no required args — D3's choice)
NEVER_EXISTED = "definitely_not_a_real_tool_e2e"
JUNK_BEARER = "e2e-junk-bearer-not-a-real-token"
BAD_JOB_ID = 999999999  # the deliberately failing call's target
FIXTURE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "price": {"type": "number"},
    },
    "required": ["title"],
}

# Zero-scrape-job cap (binding): these tools are FORBIDDEN in the e2e — the
# ledger guard below fails the run if any appears.
FORBIDDEN_TOOLS = frozenset({"create_job", "discover_fields", "check_site"})

# D6 scan vocabulary — same markers as the in-suite scanner
# (mcp_service/tests/test_leakage_d6.py), re-declared here so the runner
# does not import the test package.
MARKERS: tuple[str, ...] = (
    "railway.internal", "localhost", "127.0.0.1", "0.0.0.0",
    "browser-service", "browser_service", "file-master", "file_master",
    "mcp_service", "django", "postgres", "redis", "celery",
    "fastmcp", "uvicorn", "starlette",
    "x-api-key", "x-mcp-service-secret", "key_hash", "mcp_service_secret",
    "mcp_pairing_encryption_key", "model_config_encryption_key",
    "upstream_api_key", "paired_key_secret",
    "workspace/", "scrapers/", ".env",
    "traceback", "most recent call last", 'file "',
)
_PORT_RE = re.compile(r"(?<![\w./])\d{4,5}(?![\w./])")

ACCEPT_HEADERS = {"Accept": "application/json, text/event-stream"}

# [mcp-skills W4] The ONE structural mask re-declared from suite 5 (the
# runner imports no test package): the JSON-RPC error CODE field
# ("code":-32602) is protocol-required on every error body — structure,
# not prose. Applied to the skills denial surfaces before the port scan.
_JSONRPC_CODE_RE = re.compile(r'"code":\s*-?\d+')


def _env(name: str, *, required: bool = True) -> str:
    value = os.environ.get(name, "")
    if required and not value:
        raise SystemExit(f"run_e2e: required env {name} is not set")
    return value


def _scan(text: str, surface: str, failures: list[str]) -> None:
    lowered = (text or "").lower()
    for marker in MARKERS:
        if marker in lowered:
            failures.append(f"{surface}: marker {marker!r} leaked: {text[:200]!r}")
    for match in _PORT_RE.finditer(text or ""):
        failures.append(
            f"{surface}: port-shaped number {match.group()!r} leaked: {text[:200]!r}"
        )


def _strip_framework_meta(tools: list[Any]) -> list[dict[str, Any]]:
    """Serialize listed tools WITHOUT the framework's extension envelope
    before scanning — the SAME allowlist the in-suite D6 scanner applies
    (test_leakage_d6.strip_framework_meta): FastMCP 4.2.6 unconditionally
    injects the ``fastmcp`` namespace (``{"fastmcp": {"tags": [...]}}``)
    into every listed tool and no setting suppresses it. On the WIRE the
    field is ``_meta``; in the client-side pydantic model dump it renders
    as ``meta`` — both spellings are stripped here. It is the framework's
    own envelope, identical on every FastMCP server and carrying no site
    data — protocol structure, not a leak surface."""
    return [
        {k: v for k, v in t.model_dump().items() if k not in ("_meta", "meta")}
        for t in tools
    ]


def _parse_payload(resp: Any) -> Any:
    content_type = resp.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:"):].strip())
        raise AssertionError(f"SSE response with no data line: {resp.text!r}")
    return resp.json()


class Ledger:
    """Per-token tally of every accounted call the runner issues (the
    tools/calls + tools/lists that MUST become usage rows)."""

    def __init__(self) -> None:
        self.by_token: dict[str, list[str]] = {"A": [], "B": []}

    def add(self, token: str, tool: str) -> None:
        if tool in FORBIDDEN_TOOLS:
            raise AssertionError(f"zero-scrape-job cap violated: {tool} called")
        self.by_token[token].append(tool)

    def totals(self) -> dict[str, int]:
        return {t: len(calls) for t, calls in self.by_token.items()}


async def main() -> int:
    started_at = datetime.now(timezone.utc).isoformat()
    base = _env("MCP_E2E_BASE_URL", required=False) or "http://localhost:8003/mcp"
    raw_a = _env("MCP_E2E_TOKEN_A")
    raw_b = _env("MCP_E2E_TOKEN_B")
    prefix_a = _env("MCP_E2E_PREFIX_A", required=False) or "A????????"
    prefix_b = _env("MCP_E2E_PREFIX_B", required=False) or "B????????"
    id_a = int(_env("MCP_E2E_TOKEN_A_ID"))
    id_b = int(_env("MCP_E2E_TOKEN_B_ID"))
    job_id = int(_env("MCP_E2E_JOB_ID"))

    failures: list[str] = []
    scan_failures: list[str] = []
    transcript: dict[str, Any] = {
        "run": {
            "started_at": started_at,
            "base_url": base,
            "usage_flush_env": os.environ.get("MCP_USAGE_FLUSH", ""),
        },
    }

    def check(condition: bool, message: str) -> bool:
        if not condition:
            failures.append(message)
        return bool(condition)

    # The eager-flush self-check: same container, same mode as the service.
    check(
        transcript["run"]["usage_flush_env"] == "eager",
        "service not in eager flush mode (MCP_USAGE_FLUSH != eager) — "
        "usage equality cannot hold",
    )

    ledger = Ledger()

    import httpx
    from fastmcp import Client

    # --- 1. connect by URL → protocol pin (VERBATIM capture) ---------------
    # --- 2. interleaved tools/list: A(17) vs B(16 minus X) on ONE server ----
    interleaved: list[dict[str, Any]] = []
    protocol_version: str | None = None
    async with Client(base, auth=raw_a) as client_a, Client(base, auth=raw_b) as client_b:
        tools_a1 = await client_a.list_tools()
        ledger.add("A", "__list__")
        protocol_version = client_a.protocol_version  # the §7 pin source
        interleaved.append({"token": "A", "count": len(tools_a1)})

        tools_b1 = await client_b.list_tools()
        ledger.add("B", "__list__")
        interleaved.append({"token": "B", "count": len(tools_b1)})

        tools_a2 = await client_a.list_tools()
        ledger.add("A", "__list__")
        interleaved.append({"token": "A", "count": len(tools_a2)})

        tools_b2 = await client_b.list_tools()
        ledger.add("B", "__list__")
        interleaved.append({"token": "B", "count": len(tools_b2)})

        names_a = sorted(t.name for t in tools_a1)
        names_b = sorted(t.name for t in tools_b1)

        # --- 3. cheap calls (client A) + control + the failing call --------
        # Control: A calls X (the tool B lacks) — must succeed.
        control = await client_a.call_tool(X_TOOL, {"page": 1, "page_size": 5})
        ledger.add("A", X_TOOL)
        control_data = control.data if control.data is not None else {}
        fixture_seen = any(
            int(j.get("job_id", -1)) == job_id
            for j in (control_data.get("jobs") or [])
            if isinstance(j, dict)
        )

        schema_result = await client_a.call_tool(
            "validate_schema", {"schema": FIXTURE_SCHEMA}
        )
        ledger.add("A", "validate_schema")

        status_ok = await client_a.call_tool("get_job_status", {"job_id": job_id})
        ledger.add("A", "get_job_status")

        # The ONE deliberately failing call: partner 404 → isError result.
        failing_error = None
        try:
            await client_a.call_tool("get_job_status", {"job_id": BAD_JOB_ID})
            failures.append("failing call unexpectedly succeeded")
        except Exception as exc:  # noqa: BLE001 — the client raises ToolError
            failing_error = f"{type(exc).__name__}: {exc}"[:400]
        ledger.add("A", "get_job_status")

    transcript["protocol"] = {
        "captured_verbatim": protocol_version,
        "pinned": PROTOCOL_PIN,
    }
    check(
        protocol_version == PROTOCOL_PIN,
        f"protocol pin: negotiated {protocol_version!r} != {PROTOCOL_PIN!r}",
    )

    transcript["visibility"] = {
        "x_tool": X_TOOL,
        "interleaved": interleaved,
        "token_a_count": len(names_a),
        "token_b_count": len(names_b),
        "x_absent_from_b": X_TOOL not in names_b,
        "token_a_names": names_a,
    }
    check(len(names_a) == 17, f"token A listed {len(names_a)} tools, expected 17")
    check(len(names_b) == 16, f"token B listed {len(names_b)} tools, expected 16")
    check(X_TOOL not in names_b, f"X ({X_TOOL}) leaked into token B's list")
    check(
        [e["count"] for e in interleaved] == [17, 16, 17, 16],
        f"interleaved lists drifted: {interleaved}",
    )

    transcript["calls"] = {
        "control": {
            "token": "A",
            "tool": X_TOOL,
            "ok": not control.is_error,
            "fixture_job_seen": fixture_seen,
        },
        "validate_schema": {
            "ok": not schema_result.is_error,
            "data_keys": sorted(schema_result.data) if isinstance(schema_result.data, dict) else [],
        },
        "get_job_status_fixture": {
            "ok": not status_ok.is_error,
            "job_id_matches": bool(
                isinstance(status_ok.data, dict)
                and int(status_ok.data.get("job_id", -1)) == job_id
            ),
        },
        "get_job_status_failing": {
            "job_id": BAD_JOB_ID,
            "error": failing_error,
            "is_error": failing_error is not None,
        },
    }
    check(not control.is_error, "control call (A calling X) failed")
    check(fixture_seen, f"fixture job {job_id} not in A's list_jobs result")
    check(not schema_result.is_error, "validate_schema fixture call failed")
    check(not status_ok.is_error, "get_job_status fixture call failed")
    check(
        transcript["calls"]["get_job_status_fixture"]["job_id_matches"],
        "get_job_status returned a different job id",
    )
    check(failing_error is not None, "deliberately failing call did not error")

    # --- 3b. byte-identity: B calling X vs a never-existed name (raw HTTP) --
    async with httpx.AsyncClient(base_url=base.rsplit("/mcp", 1)[0], timeout=30.0) as raw:
        headers_b = {**ACCEPT_HEADERS, "Authorization": f"Bearer {raw_b}"}
        await raw.post("/mcp", json={
            "jsonrpc": "2.0", "id": 90,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_PIN,
                "capabilities": {},
                "clientInfo": {"name": "e2e-byteidentity", "version": "0"},
            },
        }, headers=headers_b)

        disabled = await raw.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1,
            "method": "tools/call",
            "params": {"name": X_TOOL, "arguments": {}},
        }, headers=headers_b)
        ledger.add("B", X_TOOL)

        nonexistent = await raw.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1,  # same id: bodies must match byte for byte
            "method": "tools/call",
            "params": {"name": NEVER_EXISTED, "arguments": {}},
        }, headers=headers_b)
        ledger.add("B", NEVER_EXISTED)

        # --- 6. bad-token connect → 401 → body scanned ---------------------
        junk_headers = {**ACCEPT_HEADERS, "Authorization": f"Bearer {JUNK_BEARER}"}
        bad = await raw.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_PIN,
                "capabilities": {},
                "clientInfo": {"name": "e2e-badtoken", "version": "0"},
            },
        }, headers=junk_headers)

        health = await raw.get("/health")

    disabled_payload = _parse_payload(disabled)
    _parse_payload(nonexistent)  # parses + shape-validates the twin body
    transcript["byte_identity"] = {
        "disabled_status": disabled.status_code,
        "nonexistent_status": nonexistent.status_code,
        "byte_identical": disabled.content == nonexistent.content,
        "body_verbatim": disabled.text,
        "body_length": len(disabled.content),
        "disabled_is_error": bool(disabled_payload.get("result", {}).get("isError")),
    }
    check(disabled.status_code == nonexistent.status_code == 200, "denial status codes differ")
    check(
        disabled.content == nonexistent.content,
        f"existence oracle: disabled={disabled.text!r} nonexistent={nonexistent.text!r}",
    )
    check(
        bool(disabled_payload.get("result", {}).get("isError")),
        "disabled-tool call did not surface as isError result",
    )

    transcript["bad_token"] = {
        "status": bad.status_code,
        "body": bad.text,
    }
    check(bad.status_code == 401, f"bad-token connect got HTTP {bad.status_code}")

    transcript["health_probe"] = {
        "status": health.status_code,
        "body": health.json() if health.status_code == 200 else health.text,
    }
    check(health.status_code == 200, "service /health not 200 during run")

    # --- 3c. [mcp-skills W4] the skills surface: per-token subsets ----------
    # Real Client + SkillsClientExtension; two tokens with DISJOINT skill
    # sets (the seeder mints them that way) so cross-read denial is proven
    # in BOTH directions on one running server.
    from fastmcp.skills.client import SkillsClientExtension

    skills_a = [s for s in _env("MCP_E2E_SKILLS_A", required=False).split(",") if s]
    skills_b = [s for s in _env("MCP_E2E_SKILLS_B", required=False).split(",") if s]
    hidden_for_b = skills_a[0] if skills_a else ""
    hidden_for_a = skills_b[0] if skills_b else ""
    skills_block: dict[str, Any] = {}
    exts = [SkillsClientExtension()]
    async with (
        Client(base, auth=raw_a, extensions=exts) as sa,
        Client(base, auth=raw_b, extensions=exts) as sb,
    ):
        inter: list[dict[str, Any]] = []
        listed_a1 = await sa.list_skills()
        ledger.add("A", "__skills_list__")
        inter.append({"token": "A", "count": len(listed_a1)})
        listed_b1 = await sb.list_skills()
        ledger.add("B", "__skills_list__")
        inter.append({"token": "B", "count": len(listed_b1)})
        listed_a2 = await sa.list_skills()
        ledger.add("A", "__skills_list__")
        listed_b2 = await sb.list_skills()
        ledger.add("B", "__skills_list__")
        inter.append({"token": "A", "count": len(listed_a2)})
        inter.append({"token": "B", "count": len(listed_b2)})
        names_sa = sorted(
            s.frontmatter.root["name"]
            if hasattr(s.frontmatter, "root") else s.frontmatter["name"]
            for s in listed_a1
        )
        names_sb = sorted(
            s.frontmatter.root["name"]
            if hasattr(s.frontmatter, "root") else s.frontmatter["name"]
            for s in listed_b1
        )

        # read_skill for an OWN skill: the client verifies size + digest of
        # every file against the manifest (digest verification is the
        # client's job per the spec — its success is the proof here).
        read_ok_len = 0
        try:
            # read_skill verifies EVERY file's size + SHA-256 digest against
            # the manifest (client-side, per the spec) — its clean return IS
            # the digest verification; the body rides files["SKILL.md"].
            doc = await sa.read_skill(f"skill://{names_sa[0]}/SKILL.md")
            read_ok_len = len(doc.files.get("SKILL.md") or b"")
        except Exception as exc:  # noqa: BLE001
            skills_block["read_error"] = f"{type(exc).__name__}: {exc}"[:200]
        # read_skill composes TWO accounted requests (skills/get for the
        # manifest + resources/read of the file) — both are rows, both are
        # ledgered (equality is per accounted request).
        ledger.add("A", f"skill:{names_sa[0]}")
        ledger.add("A", f"skill:{names_sa[0]}")

        # Cross-read denials, both directions (disjoint sets):
        denial_b = denial_a = None
        try:
            await sb.get_skill(f"skill://{hidden_for_b}/SKILL.md")
            failures.append("token B read a skill outside its set (LEAK)")
        except Exception as exc:  # noqa: BLE001
            denial_b = f"{type(exc).__name__}: {exc}"[:200]
        ledger.add("B", f"skill:{hidden_for_b}")
        try:
            await sa.get_skill(f"skill://{hidden_for_a}/SKILL.md")
            failures.append("token A read a skill outside its set (LEAK)")
        except Exception as exc:  # noqa: BLE001
            denial_a = f"{type(exc).__name__}: {exc}"[:200]
        ledger.add("A", f"skill:{hidden_for_a}")

    skills_block.update(
        {
            "interleaved": inter,
            "token_a_names": names_sa,
            "token_b_names": names_sb,
            "sets_disjoint": not (set(names_sa) & set(names_sb)),
            "cross_read_denial_b": denial_b,
            "cross_read_denial_a": denial_a,
            "read_skill_ok_chars": read_ok_len,
        }
    )
    transcript["skills"] = skills_block
    check(bool(skills_a) and bool(skills_b), "skills e2e env subsets not set")
    check(
        names_sa == sorted(skills_a) and names_sb == sorted(skills_b),
        f"skills subsets wrong: A={names_sa} B={names_sb}",
    )
    check(
        [e["count"] for e in inter]
        == [len(skills_a), len(skills_b), len(skills_a), len(skills_b)],
        f"interleaved skills lists drifted: {inter}",
    )
    check(
        not (set(names_sa) & set(names_sb)),
        f"skill sets not disjoint: {set(names_sa) & set(names_sb)}",
    )
    check(denial_b is not None and denial_a is not None, "cross-read denial missing")
    check(read_ok_len > 0, f"read_skill returned empty: {skills_block}")

    # --- 3d. [mcp-skills W4] byte-identity on skills/get (raw, modern) ------
    skills_denial_bodies: dict[str, str] = {}
    async with httpx.AsyncClient(
        base_url=base.rsplit("/mcp", 1)[0], timeout=30.0
    ) as raw:
        meta = {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL_PIN,
                "io.modelcontextprotocol/clientCapabilities": {
                    "extensions": {"io.modelcontextprotocol/skills": {}}
                },
            }
        }

        async def skill_rpc(msg_id: int, uri: str, token: str) -> Any:
            return await raw.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0", "id": msg_id,
                    "method": "skills/get", "params": dict(meta, uri=uri),
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    **ACCEPT_HEADERS,
                    "Mcp-Method": "skills/get",
                    "MCP-Protocol-Version": PROTOCOL_PIN,
                    "Mcp-Name": uri,
                },
            )

        sk_hidden = await skill_rpc(1, f"skill://{hidden_for_b}/SKILL.md", raw_b)
        ledger.add("B", f"skill:{hidden_for_b}")
        sk_fab = await skill_rpc(
            1, "skill://scraper-e2e-fabricated/SKILL.md", raw_b
        )
        ledger.add("B", "skill:scraper-e2e-fabricated")
    skills_denial_bodies["hidden"] = sk_hidden.text
    skills_denial_bodies["fabricated"] = sk_fab.text
    transcript["skills"]["get_denial_byte_identical"] = (
        sk_hidden.content.replace(
            f"skill://{hidden_for_b}/".encode(), b"skill://scraper-e2e-fabricated/"
        )
        == sk_fab.content
    )
    transcript["skills"]["get_denial_status"] = sk_hidden.status_code
    check(
        transcript["skills"]["get_denial_byte_identical"],
        f"skills/get existence oracle: hidden={sk_hidden.text!r} fab={sk_fab.text!r}",
    )
    check(sk_hidden.status_code == sk_fab.status_code == 400, "skills/get denial status")

    # --- D6 scan over every client-reachable surface captured this run -----
    surfaces = {
        "bad_token_401_body": bad.text,
        "denial_body_disabled": disabled.text,
        "denial_body_nonexistent": nonexistent.text,
        "health_body": health.text,
        "tools_list_a": json.dumps(_strip_framework_meta(tools_a1), default=str),
        "tools_list_b": json.dumps(_strip_framework_meta(tools_b1), default=str),
        "failing_call_error": failing_error or "",
        "skills_denial_hidden": _JSONRPC_CODE_RE.sub(
            '"code":N', skills_denial_bodies["hidden"]
        ),
        "skills_denial_fabricated": _JSONRPC_CODE_RE.sub(
            '"code":N', skills_denial_bodies["fabricated"]
        ),
        "skills_denial_client_b": denial_b or "",
        "skills_denial_client_a": denial_a or "",
        # Our own counters (read_skill_ok_chars) are legitimately 4-digit
        # byte counts — excluded from the SCAN copy like read_error; they
        # stay in the transcript.
        "skills_block": json.dumps(
            {
                k: v
                for k, v in skills_block.items()
                if k not in ("read_error", "read_skill_ok_chars")
            },
            default=str,
        ),
    }
    for surface, text in surfaces.items():
        _scan(text, surface, scan_failures)
    transcript["scan"] = {
        "surfaces": sorted(surfaces),
        "failures": scan_failures,
    }
    check(not scan_failures, f"D6 scan failed: {scan_failures}")

    # --- 7. ledger emission (the verify script asserts rows_created == it) --
    transcript["tokens"] = {
        "A": {"id": id_a, "prefix": prefix_a, "calls_made": ledger.totals()["A"]},
        "B": {"id": id_b, "prefix": prefix_b, "calls_made": ledger.totals()["B"]},
    }
    transcript["totals"] = {
        "calls_made": sum(ledger.totals().values()),
        "forbidden_tools_called": sorted(
            {t for calls in ledger.by_token.values() for t in calls} & FORBIDDEN_TOOLS
        ),
    }
    check(
        not transcript["totals"]["forbidden_tools_called"],
        "zero-scrape-job cap violated",
    )
    check(
        ledger.totals()["A"] >= 6 and ledger.totals()["B"] >= 4,
        f"ledger implausibly small: {ledger.totals()}",
    )

    transcript["all_assertions_passed"] = not failures
    transcript["failures"] = failures
    print("E2E_TRANSCRIPT " + json.dumps(transcript))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
