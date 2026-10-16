"""[wave-66 F1] The fingerprint tier's proxy exit is parametrized + staged.

Prod 1419 (replacements.com baccarat, ledger row 19): the probe WON on
curl_cffi chrome-TLS × DATACENTER (fingerprint_chrome_datacenter, 19s) but
the generated scraper's ladder hard-wires the fingerprint rung to the
RESIDENTIAL proxy (src/http_fetch.py both branches). The site is
path-sensitive — /p/ PDPs pass at residential, the /b/ listing challenges —
so discovery died 403×N while extraction was proven fine.

Fix faces pinned here:
- CLOSURE: the fingerprint branch reads the exit per call —
  SCRAPER_FINGERPRINT_TIER_EXIT → SCRAPER_PROXY_TIER → "residential",
  whitelisted to {"datacenter", "residential"} (an unknown value must NEVER
  reach get_proxy_dict — src/proxy.py:98 silently falls back to datacenter
  credentials).
- STAGING: the staging layer sets the explicit var from the access recipe,
  PER PHASE — discovery tier for navigation-class jobs (the S17 split-tier
  class: listing residential, PDP datacenter), PDP tier otherwise. Two MUSTs:
  omit the key when the recipe tier is unset (test_wave15:645 is an
  exact-dict assert), and DEFER to a pre-set process env (the execution lane
  merges env_overrides over ambient env — scraper_runner.py env.update —
  so a staged value would clobber the operator's kill switch).
- BRIEF: the writer transport brief keeps its pinned tokens and becomes
  conditional on the draft actually using the shared ladder (shopify
  platform drafts' phase-1 fetch_with_retry has no fingerprint rung).

Fakes are cross-imported from test_http_fetch_module (no tests/__init__.py;
pytest's rootless import makes the module importable — precedent:
test_skills_guards.py).
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import src.http_fetch as http_fetch  # noqa: E402
from src.http_fetch import create_fetch_json, create_fetch_page, resolve_tiers  # noqa: E402
from test_http_fetch_module import _FakeConfig, _FakeResponse, _FakeSession  # noqa: E402


class _RecordingConfig(_FakeConfig):
    """Records the tier arg of every proxy accessor — the base fake returns
    constants, so same-tier retries/cooldown staging is unobservable without
    the recording."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.proxy_tier_calls: list[str] = []
        self.retry_calls: list[str] = []
        self.cooldown_calls: list[str] = []

    def get_proxy_dict(self, tier):
        self.proxy_tier_calls.append(tier)
        return super().get_proxy_dict(tier)

    def get_max_retries(self, tier):
        self.retry_calls.append(tier)
        return super().get_max_retries(tier)

    def get_cooldown(self, tier):
        self.cooldown_calls.append(tier)
        return super().get_cooldown(tier)


def _factory_fp_exit(monkeypatch, requests_responses, curl_responses, *,
                     exit_env=None, proxy_env=None):
    """Wire http_fetch to fakes with both env knobs under test.

    Mirrors TestFingerprintTier._factory_fp (curl_cffi enabled + available)
    and sets/deletes SCRAPER_FINGERPRINT_TIER_EXIT / SCRAPER_PROXY_TIER.
    Returns (fetch_page, session, curl_session, cfg).
    """
    cfg = _RecordingConfig()
    cfg.config["strategy"]["curl_cffi_tier"] = True
    session = _FakeSession(requests_responses)
    curl_session = _FakeSession(curl_responses)
    monkeypatch.setattr(http_fetch, "ProxyConfig", type(
        "P", (), {"get_instance": staticmethod(lambda *a, **k: cfg)}
    ))
    monkeypatch.setattr(
        http_fetch, "should_warn_residential", lambda tier, config=None: False
    )
    monkeypatch.setattr(
        http_fetch, "warn_residential_usage", lambda url, config=None: None
    )
    monkeypatch.setattr(http_fetch.requests, "Session", lambda: session)
    monkeypatch.setattr(http_fetch, "_CURL_CFFI_AVAILABLE", True)
    monkeypatch.setattr(http_fetch, "curl_requests", type(
        "C", (), {"Session": staticmethod(lambda **k: curl_session)}
    ))
    for var, val in (
        ("SCRAPER_FINGERPRINT_TIER_EXIT", exit_env),
        ("SCRAPER_PROXY_TIER", proxy_env),
    ):
        if val is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, val)
    fetch_page = create_fetch_page(delay_s=0, headers={"User-Agent": "ua/1"})
    return fetch_page, session, curl_session, cfg


def _floor_fp(monkeypatch, curl_responses, *, exit_env=None, proxy_env=None):
    """Floor-locked factory: min_tier_floor=3 slices the ladder to the
    fingerprint rung only — every recorded tier call is the exit under test."""
    fetch_page, session, curl_session, cfg = _factory_fp_exit(
        monkeypatch, [], curl_responses, exit_env=exit_env, proxy_env=proxy_env,
    )
    fetch_page.min_tier_floor = 3
    return fetch_page, session, curl_session, cfg


# ─── transport: the closure reads the staged exit ────────────────────────────


class TestFingerprintExitTier:
    def test_exit_defaults_residential_when_env_unset(self, monkeypatch):
        """GREEN-lock: byte-identical legacy behavior when nothing is staged
        (the floor under the refactor — prod 1419's exact today-shape)."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")],
        )
        result = fetch_page("https://site.test/p/1")
        assert result is not None
        assert cfg.proxy_tier_calls == ["residential"]
        assert "residential" in curl_session.calls[0]["proxies"]["https"]
        assert cfg.retry_calls == ["residential"]
        assert cfg.cooldown_calls == ["residential"]

    def test_staged_datacenter_exit_moves_the_fingerprint_rung(self, monkeypatch):
        """THE 1419 fix: recipe-staged datacenter exit — the curl_cffi rung
        re-issues over the DATACENTER proxy with same-tier retries/cooldown."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")], exit_env="datacenter",
        )
        result = fetch_page("https://site.test/b/listing")
        assert result is not None
        assert cfg.proxy_tier_calls == ["datacenter"]
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]
        assert cfg.retry_calls == ["datacenter"]
        assert cfg.cooldown_calls == ["datacenter"]

    def test_unstaged_scraper_proxy_tier_is_the_fallback(self, monkeypatch):
        """A site staged with the PDP tier only (SCRAPER_PROXY_TIER, the
        wave-15 var) moves the rung too — the closure fallback chain."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")], proxy_env="datacenter",
        )
        result = fetch_page("https://site.test/p/1")
        assert result is not None
        assert cfg.proxy_tier_calls == ["datacenter"]
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]

    def test_explicit_exit_beats_proxy_tier_fallback(self, monkeypatch):
        """Precedence: SCRAPER_FINGERPRINT_TIER_EXIT wins over the
        SCRAPER_PROXY_TIER fallback."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")],
            exit_env="residential", proxy_env="datacenter",
        )
        fetch_page("https://site.test/p/1")
        assert cfg.proxy_tier_calls == ["residential"]
        assert "residential" in curl_session.calls[0]["proxies"]["https"]

    @pytest.mark.parametrize("bad", ["socks5", "fingerprint", "residential x"])
    def test_unknown_exit_value_never_reaches_get_proxy_dict(
        self, monkeypatch, bad,
    ):
        """MUST-NOT 6: an unknown exit value is whitelisted DOWN to
        residential — never passed raw (src/proxy.py:98 would hand out
        datacenter credentials for a tier name it does not know)."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")], exit_env=bad,
        )
        fetch_page("https://site.test/p/1")
        assert cfg.proxy_tier_calls == ["residential"]
        assert "residential" in curl_session.calls[0]["proxies"]["https"]

    def test_empty_exit_value_falls_through_the_chain(self, monkeypatch):
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")],
            exit_env="", proxy_env="datacenter",
        )
        fetch_page("https://site.test/p/1")
        assert cfg.proxy_tier_calls == ["datacenter"]

    def test_exit_is_read_per_call_not_at_factory_time(self, monkeypatch):
        """C1-A8 discriminator: the env read lives INSIDE the closure —
        flipping the var between two calls on the SAME factory flips the
        exit. A factory-time read freezes the first value and fails here."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>"), _FakeResponse(200, "<html/>")],
            exit_env="datacenter",
        )
        fetch_page("https://site.test/p/1")
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]
        monkeypatch.setenv("SCRAPER_FINGERPRINT_TIER_EXIT", "residential")
        fetch_page("https://site.test/p/2")
        assert cfg.proxy_tier_calls[-1] == "residential"
        assert "residential" in curl_session.calls[1]["proxies"]["https"]

    def test_ladder_composition_and_tiers_total_unchanged_under_staging(
        self, monkeypatch,
    ):
        """Zero ladder-index changes: resolve_tiers composition, tiers_total,
        and the floor lock are untouched by the exit parametrization."""
        fetch_page, *_ = _floor_fp(monkeypatch, [], exit_env="datacenter")
        assert fetch_page.tiers_total == 4
        assert resolve_tiers(0, ["datacenter", "residential"], fingerprint_tier=True) == [
            "none", "datacenter", "residential", "fingerprint",
        ]
        assert resolve_tiers(3, ["datacenter", "residential"], fingerprint_tier=True) == [
            "fingerprint",
        ]
        assert resolve_tiers(99, ["datacenter"], fingerprint_tier=True) == []

    def test_floor_lock_phase2_lands_on_the_staged_exit(self, monkeypatch):
        """Floor-locked phase-2 fetches land on the fingerprint rung riding
        the STAGED exit (mirrors the :249-259 pin at datacenter)."""
        fetch_page, session, curl_session, cfg = _floor_fp(
            monkeypatch, [_FakeResponse(200, "<html/>")], exit_env="datacenter",
        )
        result = fetch_page("https://site.test/p/1")
        assert result is not None
        assert session.calls == []
        assert len(curl_session.calls) == 1
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]

    def test_hard_walk_escalates_to_the_staged_exit(self, monkeypatch):
        """The re-pin sibling for :234-247: none→datacenter→residential all
        403, then the fingerprint rung serves the page — over the STAGED
        exit (1419's /b/ listing shape)."""
        fetch_page, session, curl_session, cfg = _factory_fp_exit(
            monkeypatch, [_FakeResponse(403)] * 3, [_FakeResponse(200, "<html/>")],
            exit_env="datacenter",
        )
        result = fetch_page("https://site.test/b/listing")
        assert result is not None
        assert len(session.calls) == 3
        assert len(curl_session.calls) == 1
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]

    def test_fetch_json_inherits_the_staged_exit(self, monkeypatch):
        """fetch_json → create_fetch_text inherits the exit end-to-end (the
        API-family templates' per-item fetches). Walks 403s because
        fetch_json's min_tier_floor does not propagate to the inner
        fetch_text ladder (observed, deliberately untouched)."""
        sessions: dict = {}

        class _SessionWithParams(_FakeSession):
            def get(self, url, params=None, proxies=None, timeout=None, verify=None):
                self.calls.append({"url": url, "params": params, "proxies": proxies})
                if self._responses:
                    return self._responses.pop(0)
                return self._last_response

        cfg = _RecordingConfig()
        cfg.config["strategy"]["curl_cffi_tier"] = True
        session = _SessionWithParams([_FakeResponse(403)] * 3)
        curl_session = _SessionWithParams([_FakeResponse(200, '{"a": 1}')])
        sessions["s"], sessions["c"] = session, curl_session
        monkeypatch.setattr(http_fetch, "ProxyConfig", type(
            "P", (), {"get_instance": staticmethod(lambda *a, **k: cfg)}
        ))
        monkeypatch.setattr(
            http_fetch, "should_warn_residential", lambda tier, config=None: False
        )
        monkeypatch.setattr(
            http_fetch, "warn_residential_usage", lambda url, config=None: None
        )
        monkeypatch.setattr(http_fetch.requests, "Session", lambda: session)
        monkeypatch.setattr(http_fetch, "_CURL_CFFI_AVAILABLE", True)
        monkeypatch.setattr(http_fetch, "curl_requests", type(
            "C", (), {"Session": staticmethod(lambda **k: curl_session)}
        ))
        monkeypatch.setenv("SCRAPER_FINGERPRINT_TIER_EXIT", "datacenter")
        monkeypatch.delenv("SCRAPER_PROXY_TIER", raising=False)
        fetch_json = create_fetch_json(delay_s=0, headers={"User-Agent": "ua/1"})
        result = fetch_json("https://site.test/api/p/1.json")
        assert result == ({"a": 1}, 200)
        assert "datacenter" in curl_session.calls[0]["proxies"]["https"]


# ─── staging: the recipe exit is staged per phase ────────────────────────────


def _recipe_state(input_mode="list_page", pdp_tier="datacenter",
                  discovery_tier="residential", stealth="cloak"):
    """The 1419/crocs split-tier shape: PDP datacenter, listing residential."""
    return {
        "url": "https://www.replacements.com/b/crystal-baccarat/b/002-800087",
        "site_slug": "replacements-com",
        "input_mode": input_mode,
        "search_criteria": "https://www.replacements.com/b/crystal-baccarat/b/002-800087",
        "probe_result": {},
        "scraper_analysis": {
            "access_recipe": {
                "stealth": stealth,
                "proxy_tier": pdp_tier,
                "discovery_proxy_tier": discovery_tier,
            },
        },
    }


class TestFingerprintExitStaging:
    def test_navigation_class_stages_discovery_tier_as_exit(self):
        """THE C2-B1 case: a split-tier navigation job stages the LISTING's
        tier (residential) — discovery faces the listing, not the PDP."""
        from agents.nodes.run_execution import _staged_fingerprint_exit_env

        env = _staged_fingerprint_exit_env(_recipe_state())
        assert env["SCRAPER_FINGERPRINT_TIER_EXIT"] == "residential"

    @pytest.mark.parametrize("mode", ["navigation", "list_page", "search_term"])
    def test_navigation_class_parametrized_over_input_modes(self, mode):
        from agents.nodes.run_execution import _staged_fingerprint_exit_env

        env = _staged_fingerprint_exit_env(_recipe_state(input_mode=mode))
        assert env["SCRAPER_FINGERPRINT_TIER_EXIT"] == "residential"

    def test_pdp_class_job_stages_pdp_tier(self):
        """url_list has no discovery phase — the exit is the PDP's tier, and
        the discovery tier is deliberately ignored."""
        from agents.nodes.run_execution import _staged_fingerprint_exit_env

        env = _staged_fingerprint_exit_env(
            _recipe_state(input_mode="url_list", pdp_tier="datacenter",
                          discovery_tier="residential"),
        )
        assert env["SCRAPER_FINGERPRINT_TIER_EXIT"] == "datacenter"

    def test_unset_tiers_omit_the_var(self):
        """MUST: an unset recipe tier contributes NOTHING — never an empty
        string, never a guessed value (test_wave15:645 exact-dict)."""
        from agents.nodes.run_execution import _staged_fingerprint_exit_env

        assert _staged_fingerprint_exit_env({}) == {}
        state = _recipe_state(pdp_tier="", discovery_tier="")
        assert _staged_fingerprint_exit_env(state) == {}

    def test_operator_kill_switch_beats_recipe_staging(self, monkeypatch):
        """MUST: a pre-set process env (the operator's container-env kill
        switch) defers staging — env.update(env_overrides) in
        scraper_runner would otherwise CLOBBER the operator's value and
        break the rollback contract."""
        from agents.nodes.run_execution import _staged_fingerprint_exit_env

        monkeypatch.setenv("SCRAPER_FINGERPRINT_TIER_EXIT", "residential")
        assert _staged_fingerprint_exit_env(_recipe_state()) == {}

    def test_stealth_env_carries_the_staged_exit(self):
        """The shared helper's output reaches the execution lanes through
        _stealth_env (which feeds run payloads at :1734/:1746/:1856)."""
        from agents.nodes.run_execution import _stealth_env

        env = _stealth_env(_recipe_state())
        assert env["SCRAPER_FINGERPRINT_TIER_EXIT"] == "residential"
        assert env["SCRAPER_PROXY_TIER"] == "datacenter"
        assert env["STEALTH_BROWSER"] == "cloak"

    def test_legacy_staging_keys_untouched(self):
        """The new key is ADDITIVE: the wave-17 pins on the existing vars
        hold on a state whose shape predates wave-66."""
        from agents.nodes.run_execution import _stealth_env

        state = _recipe_state()
        state["probe_result"] = {
            "connectivity": {"method_that_worked": "playwright_datacenter"},
            "listing_connectivity": {"method_that_worked": "cloak_residential"},
        }
        env = _stealth_env(state)
        assert env["STEALTH_BROWSER"] == "cloak"
        assert env["SCRAPER_PROXY_TIER"] == "datacenter"
        assert env["SCRAPER_DISCOVERY_PROXY_TIER"] == "residential"


class TestShellToolsFingerprintExitStaging:
    def test_run_scraper_stages_fingerprint_exit(self):
        """Tester parity (wave-15 3.5 contract): the tester's runs stage the
        SAME fingerprint exit execution will — via the shared helper."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "tools", "shell_tools.py"),
            encoding="utf-8",
        ).read()
        assert "SCRAPER_FINGERPRINT_TIER_EXIT" in src
        assert "_staged_fingerprint_exit_env" in src


# ─── writer brief: tokens survive, shopify is conditional ────────────────────


def _brief_state(platform=None):
    """The wave-28 TestWriterTransportBrief shape, platform-parametrized."""
    return {
        "site_slug": "revolve",
        "url": "https://www.revolve.com/c/shoes",
        "input_mode": "list_page",
        "probe_result": {
            "connectivity": {"method_that_worked": "fingerprint_chrome_none"},
            "anti_bot": {"detected": False},
        },
        "site_analysis": {"platform": platform} if platform else {},
        "scraper_analysis": {
            "strategy": "http_requests",
            "proxy_tier": "none",
            "method_that_worked": "fingerprint_chrome_none",
            "access_recipe": {
                "stealth": "none",
                "proxy_tier": "none",
                "discovery_proxy_tier": "none",
                "needs_browser": False,
                "fingerprint_profile": "chrome",
                "evidence": "pdp_method=fingerprint_chrome_none; listing_method=not_probed",
            },
        },
        "navigation_analysis": {"rendering_verified": "browser"},
    }


def _brief_text(state):
    from webapp.agents.subagents import build_code_writer_message

    msgs = build_code_writer_message(state)
    return "\n".join(str(getattr(m, "content", m)) for m in msgs)


class TestWriterBriefConditional:
    def test_brief_tokens_survive_reword(self):
        """GREEN-guard for the wave-28 pin (test_wave28:193-200): the
        re-worded brief keeps every pinned token."""
        text = _brief_text(_brief_state())
        assert "TLS-impersonated" in text
        assert "curl_cffi" in text
        assert "src/http_fetch" in text

    def test_brief_names_the_staged_exit(self):
        """The brief tells the writer the fingerprint exit is env-staged
        (the probe's measured exit travels as SCRAPER_FINGERPRINT_TIER_EXIT)."""
        text = _brief_text(_brief_state())
        assert "SCRAPER_FINGERPRINT_TIER_EXIT" in text

    def test_brief_conditional_for_shopify_platform_drafts(self):
        """C2-A1: shopify drafts' phase-1 fetch_with_retry has NO fingerprint
        rung — the unconditional 'build every page fetch on src/http_fetch'
        command would steer the writer into machinery the template overrides.
        The unconditional sentence must be absent for shopify."""
        text = _brief_text(_brief_state(platform="shopify"))
        assert "Build every page fetch on" not in text


# ─── F3: the data-href skill pin (conditional trigger + render safety) ───────


class TestNavigationPatternsDataHrefPin:
    _SKILL = os.path.join(
        ROOT, ".opencode", "skills", "navigation-patterns", "SKILL.md",
    )

    def _learned_section(self):
        from src.skills_store import _split_learned_sections

        text = open(self._SKILL, encoding="utf-8").read()
        for sec in _split_learned_sections(text):
            if "data-href" in sec:
                return sec
        pytest.fail(
            "no Learned section about data-href/expansion tiles in "
            "navigation-patterns SKILL.md — the wave-66 F3 seed is missing"
        )

    def test_trigger_is_strictly_conditional(self):
        """The guardrail is the phrasing: the hint applies ONLY when a[href]
        yields zero matching anchors — an unconditional data-* hint would
        steer writers on every healthy site away from hrefs."""
        sec = self._learned_section()
        assert "a[href]" in sec
        assert "zero matching anchors" in sec

    def test_section_fits_the_render_cap(self):
        """src/skills_store.py render_learned_sections(cap=1500): a section
        over the cap is silently dropped from the writer's view — append
        enforces nothing, so the content must self-discipline."""
        sec = self._learned_section()
        assert len(sec) <= 1500

    def test_section_renders_into_the_writer_view(self):
        from src.skills_store import render_learned_sections

        text = open(self._SKILL, encoding="utf-8").read()
        rendered = render_learned_sections("navigation-patterns", _text=text)
        assert "data-product-url" in rendered or "data-href" in rendered, (
            "the new section must actually reach the writer's platform "
            "distillation (newest-2 render contract)"
        )


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
