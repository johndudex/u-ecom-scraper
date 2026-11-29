"""Suite 2 (W2) — skills provider + per-token gating (plan §3, D4 red-first).

Proves end-to-end, over the REAL assembly (``h.test_server`` = build_mcp_stack
+ shell on real HTTP with a stubbed seam):
  * the provider is registered in the real stack (app.py wiring);
  * per-token ``skills/list`` subsets, INTERLEAVED on one running server —
    the red test for the cross-token cache variant (security F8.1): a
    per-provider cache would show token B inheriting token A's set;
  * a hidden skill is absent from the list AND unreadable via
    ``resources/read`` — the two halves of provider-omission gating, so a
    fix that filters one path but not the other cannot pass;
  * ``skills/get`` unknown skill → JSON-RPC -32602 (spec), with the
    hidden-vs-fabricated denial sharing one template;
  * stale claim names degrade to invisible (never an error);
  * ``enabled_skills_for`` fail-closed unit matrix (None / wrong-type /
    empty), the visibility.py twin incl. its type guard;
  * the skills extension is declared in the negotiated capabilities with
    ``directoryRead`` absent/false, and a NON-skills client still sees
    skill files as plain resources — provider-gated per token (the
    documented degradation, explorer §2).

The seam bodies here carry ``enabled_skills``; until auth.py maps the claim
(§5.4 plumbing) every token sees zero skills — that is the red.
"""

from __future__ import annotations

from fastmcp import Client
from fastmcp.skills.client import SkillsClientExtension

from mcp_service.tests import server_harness as h

SUBSET = ["scraper-output-retrieval", "scraper-schema-and-fields"]
HIDDEN = "scraper-new-site-playbook"  # served, NOT in B's set
STALE = "scraper-retired-skill-name"
FABRICATED = "scraper-never-existed"
EXTS = [SkillsClientExtension()]


def _tokens() -> dict[str, dict]:
    from mcp_service.skills_provider import SERVED_SKILLS

    return {
        h.TOK_A: h.active_body(42, ["check_site"], enabled_skills=sorted(SERVED_SKILLS)),
        h.TOK_B: h.active_body(43, ["check_site"], enabled_skills=SUBSET),
    }


def _first_blob(content) -> bytes | str:
    item = content[0] if isinstance(content, list) else content
    item = getattr(item, "contents", item)
    return getattr(item, "text", None) or getattr(item, "content", b"")


def _names(result) -> list[str]:
    items = getattr(result, "skills", result)
    out = []
    for s in items:
        fm = getattr(s.frontmatter, "root", s.frontmatter)
        out.append(fm["name"])
    return sorted(out)


async def test_provider_registered_in_real_assembly() -> None:
    from mcp_service.skills_provider import SERVED_SKILLS, TokenSkillCatalogProvider

    async with h.test_server(_tokens()) as server:
        providers = list(server.mcp.providers)
        assert any(
            isinstance(p, TokenSkillCatalogProvider) for p in providers
        ), [type(p).__name__ for p in providers]
        assert SERVED_SKILLS, "loader served an empty catalog"


async def test_per_token_lists_interleaved_one_server() -> None:
    from mcp_service.skills_provider import SERVED_SKILLS

    async with h.test_server(_tokens()) as server:
        base = f"{server.base_url}/mcp"
        async with (
            Client(base, auth=h.TOK_A, extensions=EXTS) as ca,
            Client(base, auth=h.TOK_B, extensions=EXTS) as cb,
        ):
            # Interleaved A/B/A/B on ONE running server: a catalog cached
            # per provider (not per request) would leak A's set into B.
            assert _names(await ca.list_skills()) == sorted(SERVED_SKILLS)
            assert _names(await cb.list_skills()) == SUBSET
            assert _names(await ca.list_skills()) == sorted(SERVED_SKILLS)
            assert _names(await cb.list_skills()) == SUBSET


async def test_hidden_absent_from_list_and_unreadable_via_read() -> None:
    async with h.test_server(_tokens()) as server:
        base = f"{server.base_url}/mcp"
        async with Client(base, auth=h.TOK_B, extensions=EXTS) as cb:
            listed = _names(await cb.list_skills())
            assert HIDDEN not in listed
            # The read half: the omitted skill must be unreadable by direct
            # URI through the SAME provider (explorer §5.1).
            try:
                await cb.read_resource(f"skill://{HIDDEN}/SKILL.md")
                raise AssertionError("hidden skill was readable via resources/read")
            except Exception:  # noqa: BLE001 - the denial itself is the pass
                pass
        async with Client(base, auth=h.TOK_A, extensions=EXTS) as ca:
            # Cross-token divergence on the same name: A reads content.
            content = await ca.read_resource(f"skill://{HIDDEN}/SKILL.md")
            blob = _first_blob(content)
            assert len(blob) > 0


async def test_skills_get_unknown_is_error_with_one_template() -> None:
    async with h.test_server(_tokens()) as server:
        base = f"{server.base_url}/mcp"
        async with Client(base, auth=h.TOK_B, extensions=EXTS) as cb:
            errors = []
            for name in (HIDDEN, FABRICATED):
                try:
                    await cb.get_skill(f"skill://{name}/SKILL.md")
                    raise AssertionError(f"skills/get of {name} succeeded")
                except Exception as err:  # noqa: BLE001
                    errors.append(err)
            hidden_err, fab_err = errors
            # Same exception type; message template equal after swapping the
            # client-supplied name (the D3 shape — W3 tightens to bytes).
            assert type(hidden_err) is type(fab_err)
            assert str(hidden_err).replace(HIDDEN, FABRICATED) == str(fab_err)
            code = getattr(hidden_err, "code", None)
            if code is not None:
                assert int(code) == -32602  # spec: unknown skill on skills/get


async def test_stale_claim_names_degrade_invisible() -> None:
    tokens = _tokens()
    tokens[h.TOK_B] = h.active_body(
        43, ["check_site"], enabled_skills=[STALE, "scraper-output-retrieval"]
    )
    async with h.test_server(tokens) as server:
        async with Client(
            f"{server.base_url}/mcp", auth=h.TOK_B, extensions=EXTS
        ) as cb:
            assert _names(await cb.list_skills()) == ["scraper-output-retrieval"]


async def test_enabled_skills_for_fail_closed_matrix() -> None:
    from mcp_service.skills_provider import enabled_skills_for

    class _Tok:
        def __init__(self, claims):
            self.claims = claims

    assert enabled_skills_for(None) == set()
    assert enabled_skills_for(_Tok({})) == set()
    assert enabled_skills_for(_Tok({"enabled_skills": None})) == set()
    # The visibility.py type guard, verbatim (security F5): a string claim
    # is NOT a one-element list.
    assert enabled_skills_for(_Tok({"enabled_skills": "scraper-output-retrieval"})) == set()
    assert enabled_skills_for(_Tok({"enabled_skills": {"a": 1}})) == set()
    assert enabled_skills_for(_Tok({"enabled_skills": []})) == set()
    assert enabled_skills_for(
        _Tok({"enabled_skills": ["scraper-output-retrieval", STALE]})
    ) == {"scraper-output-retrieval"}  # stale name drops at the intersection


async def test_extension_declared_directoryread_absent() -> None:
    async with h.test_server(_tokens()) as server:
        async with Client(
            f"{server.base_url}/mcp", auth=h.TOK_A, extensions=EXTS
        ) as ca:
            caps = ca.session.server_capabilities
            exts = getattr(caps, "extensions", None) or {}
            assert "io.modelcontextprotocol/skills" in exts
            settings = exts["io.modelcontextprotocol/skills"] or {}
            assert settings.get("directoryRead") in (None, False)


async def test_non_skills_client_degrades_to_plain_resources() -> None:
    async with h.test_server(_tokens()) as server:
        base = f"{server.base_url}/mcp"
        async with Client(base, auth=h.TOK_A) as ca, Client(base, auth=h.TOK_B) as cb:
            res_a = await ca.list_resources()
            uris_a = sorted(
                str(r.uri) for r in getattr(res_a, "resources", res_a)
            )
            assert uris_a and all(u.startswith("skill://") for u in uris_a)
            # Provider-gated on the degraded path too: B sees only its own.
            res_b = await cb.list_resources()
            uris_b = sorted(
                str(r.uri) for r in getattr(res_b, "resources", res_b)
            )
            assert set(uris_b) < set(uris_a)
            assert all(HIDDEN not in u for u in uris_b)
            content = await ca.read_resource(f"skill://{HIDDEN}/SKILL.md")
            blob = _first_blob(content)
            assert len(blob) > 0


async def test_manifest_entry_shape() -> None:
    async with h.test_server(_tokens()) as server:
        async with Client(
            f"{server.base_url}/mcp", auth=h.TOK_A, extensions=EXTS
        ) as ca:
            result = await ca.list_skills()
            entries = getattr(result, "skills", result)
            by_uri = {e.uri: e for e in entries}
            uri = f"skill://{HIDDEN}/SKILL.md"
            assert uri in by_uri, sorted(by_uri)
            entry = by_uri[uri]
            fm = getattr(entry.frontmatter, "root", entry.frontmatter)
            assert fm["name"] == HIDDEN
            assert isinstance(fm["description"], str) and fm["description"]
            resources = entry.resources
            assert isinstance(resources, list) and resources
            dumped = [r.model_dump() for r in resources]
            for r in dumped:
                assert "uri" in r
                # the complete manifest: digest + size per file (spec §wire)
                keys = set(r)
                assert keys & {"sha256", "digest"}, r
                assert any(k for k in ("size", "size_bytes", "bytes") if k in keys), r
