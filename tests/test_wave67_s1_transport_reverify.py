"""[wave-67 S1] Pre-window transport re-verification on cascade re-entries.

Prod proof: 1314 (skroutz, 54.4min on doomed HTTP rungs) + 1285 (discogs,
66.3min) — the deterministic ladder committed FULL writer windows (23-27min
each) + tester cycles to rungs whose transport the probe had already
disproven or could disprove in seconds. The fix (plan S1, verbatim scope):

- Before committing any writer window BEYOND THE FIRST, fire one bounded
  ``/probe-single`` probe of the sample URL with the picked rung's exact
  transport; a block signature advances the rung (same
  ``_escalate_strategy``/tier-axis machinery the tester-driven cascade uses)
  at probe cost instead of a writer window.
- NO change to the first pick — the wave-28 revolve contract
  (fingerprint_* → http_requests on a fresh derivation) stays verbatim.
- Conservative verdicts: only a MEASURED block (akamai signature, blocked
  flag, 401/403/407/429/503) advances a rung. Transport errors, 404/410,
  other 5xx, and successes keep today's pick — the probe is advisory on
  anything inconclusive, and the writer window remains the real verdict.
- Doubles as the guard against 4h-TTL ProbeCache poisoning (job 613)
  reaching the strategy layer: the pick's rung is re-measured live.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_s1_transport_reverify.py -q'
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = importlib.import_module("agents.graph")  # noqa: E402
probe_tools = importlib.import_module("agents.tools.probe_tools")  # noqa: E402

SLUG = "s1-reverify-example-com"
SAMPLE_URL = "https://example.com/p/sample-1"

BLOCK_403 = {"success": False, "status_code": 403, "blocked": True}
BLOCK_AKAMAI = {"success": False, "status_code": 403, "needs_akamai_bypass": True}
CLEAN = {"success": True, "status_code": 200, "title": "Sample Product"}
TRANSPORT_ERROR = {"success": False, "transport_error": "connect timeout after 90s"}
NOT_FOUND = {"success": False, "status_code": 404}


def _fresh_state(**over):
    """A first decision: no prior strategy, no test report — the wave-28
    revolve contract territory the re-verify must never touch."""
    st = {
        "job_id": 431,
        "site_slug": SLUG,
        "skip_approvals": True,
        "url": SAMPLE_URL,
    }
    st.update(over)
    return st


def _reentry_state(**over):
    """A cascade re-entry: http_requests already ran and failed; the next
    decision picks the next rung. Probe evidence: the fingerprint rung
    worked at check_accessibility time."""
    st = _fresh_state(
        scraper_analysis={"strategy": "http_requests", "proxy_tier": "none"},
        test_report={
            "overall_assessment": "FAIL",
            "crash_error": "403 Forbidden on rung 1 (plain requests)",
        },
        probe_result={
            "connectivity": {"method_that_worked": "fingerprint_chrome_residential"}
        },
        strategies_tried=[],
    )
    st.update(over)
    return st


@pytest.fixture()
def s1_env(tmp_path, monkeypatch):
    """Seams for driving ``_decide_strategy`` directly: a fixed derivation
    pick, identity anti-bot/listing-seed authorities, a scripted probe
    client, and a workspace dir for the scraper_analysis.json write."""
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True)
    monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
    events: list[tuple] = []
    monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: events.append(a))
    monkeypatch.setattr(
        graph,
        "_enforce_anti_bot_strategy",
        lambda analysis, slug, filename: analysis,
    )
    monkeypatch.setattr(
        graph, "_apply_listing_seed_strategy", lambda analysis, state: analysis
    )

    # The deterministic derivation's pick for this job: the wave-28
    # fingerprint rule's http_requests... escalated by the ladder below.
    def fake_derive(state):
        return {
            "strategy": "http_navigation",
            "proxy_tier": "residential",
            "connectivity": {"method_that_worked": "fingerprint_chrome_residential"},
            "strategy_justification": "test fixture pick",
        }

    monkeypatch.setattr(graph, "_derive_strategy", fake_derive)

    class FakeProbe:
        """Scripted /probe-single client: pops one response per call."""

        def __init__(self, responses):
            self.responses = list(responses)
            self.calls: list[tuple[str, str]] = []

        def __call__(self, url, method, job_id=0, timeout_s=90):
            self.calls.append((method, url))
            if self.responses:
                return dict(self.responses.pop(0))
            return dict(CLEAN)

    probe = FakeProbe([])
    monkeypatch.setattr(probe_tools, "probe_single_rung", probe)

    from datetime import timedelta

    from django.utils import timezone

    cfg = {
        "configurable": {
            "task_deadline": timezone.now() + timedelta(seconds=20000)
        }
    }
    return {
        "cfg": cfg,
        "probe": probe,
        "events": events,
        "ws": ws,
    }


class TestReverifyScope:
    def test_first_pick_never_probed(self, s1_env, monkeypatch):
        """Wave-28 contract verbatim: a FIRST decision (no prior strategy)
        commits its pick without any probe — the revolve class keeps its
        fingerprint→http_requests pick even if a probe would block it."""
        s1_env["probe"].responses = [BLOCK_403]  # would block, must not matter
        out = graph._decide_strategy(_fresh_state())
        assert s1_env["probe"].calls == [], (
            "the first pick is never re-verified (wave-28 revolve contract)"
        )
        assert getattr(out, "goto", None) == "code_writer"

    def test_reentry_block_advances_the_rung(self, s1_env):
        """The S1 mechanism: the re-entry pick's transport measures BLOCKED →
        the rung advances through the SAME escalation machinery the cascade
        uses, at probe cost — no writer window is committed to a doomed
        transport (1314: 54.4min on rungs a 2s re-check rejected)."""
        s1_env["probe"].responses = [BLOCK_403, CLEAN]
        out = graph._decide_strategy(_reentry_state())
        assert [m for m, _ in s1_env["probe"].calls] == [
            "playwright_residential",
            "playwright_residential",
        ], "probe the pick's exact transport, then re-verify the advanced pick"
        assert getattr(out, "goto", None) == "code_writer"
        update = getattr(out, "update", {}) or {}
        analysis = update.get("scraper_analysis") or {}
        assert analysis.get("strategy") == "playwright", (
            "a measured block must advance the ladder before the window"
        )
        tried = update.get("strategies_tried") or []
        reverify = [
            t
            for t in tried
            if isinstance(t, dict)
            and t.get("strategy") == "http_navigation"
            and "transport re-verification" in str(t.get("reason") or "")
        ]
        assert reverify, (
            "the blocked pick must be recorded as tried with an honest reason"
        )
        # The pick on disk is the advanced one (code_writer reads the artifact).
        on_disk = json.loads(
            (s1_env["ws"] / "scraper_analysis.json").read_text(encoding="utf-8")
        )
        assert on_disk.get("strategy") == "playwright"

    def test_reentry_clean_probe_commits_the_pick(self, s1_env):
        """Healthy re-entry: one probe, pick stands — zero added latency
        beyond the ~seconds probe, zero behavior change."""
        s1_env["probe"].responses = [CLEAN]
        out = graph._decide_strategy(_reentry_state())
        assert len(s1_env["probe"].calls) == 1
        assert getattr(out, "goto", None) == "code_writer"
        update = getattr(out, "update", {}) or {}
        assert (update.get("scraper_analysis") or {}).get(
            "strategy"
        ) == "http_navigation"

    def test_transport_error_never_advances(self, s1_env):
        """A probe that could not run (timeout, connection error) is NOT a
        block — the pick stands and today's behavior is untouched."""
        s1_env["probe"].responses = [TRANSPORT_ERROR]
        out = graph._decide_strategy(_reentry_state())
        assert len(s1_env["probe"].calls) == 1
        update = getattr(out, "update", {}) or {}
        assert (update.get("scraper_analysis") or {}).get(
            "strategy"
        ) == "http_navigation"
        tried = update.get("strategies_tried") or []
        assert not [
            t
            for t in tried
            if isinstance(t, dict)
            and "transport re-verification" in str(t.get("reason") or "")
        ]

    def test_404_never_advances(self, s1_env):
        """404 is a bad URL, not a blocked transport (wave-21 T5 lesson) —
        advancing the rung cannot fix a missing page."""
        s1_env["probe"].responses = [NOT_FOUND]
        out = graph._decide_strategy(_reentry_state())
        update = getattr(out, "update", {}) or {}
        assert (update.get("scraper_analysis") or {}).get(
            "strategy"
        ) == "http_navigation"

    def test_kill_switch_disables_the_reverify(self, s1_env, monkeypatch):
        monkeypatch.setenv("SCRAPER_TRANSPORT_REVERIFY", "0")
        s1_env["probe"].responses = [BLOCK_403]
        out = graph._decide_strategy(_reentry_state())
        assert s1_env["probe"].calls == [], "kill-switch restores today's behavior"
        assert getattr(out, "goto", None) == "code_writer"

    def test_exhausted_pick_skips_the_reverify(self, s1_env):
        """When the ladder already routed out (all rungs tried), the pick is
        doomed-routed — probing it would spend seconds on a decision already
        made; today's exhausted routing must be untouched."""
        st = _reentry_state(
            strategies_tried=[
                {"strategy": "http_requests", "reason": "failed"},
                {"strategy": "http_navigation", "reason": "failed"},
                {"strategy": "playwright", "reason": "failed"},
            ],
            scraper_analysis={"strategy": "playwright", "proxy_tier": "none"},
        )
        out = graph._decide_strategy(st)
        assert s1_env["probe"].calls == []
        assert getattr(out, "goto", None) == "cleanup", (
            "skip_approvals exhaustion routes to cleanup exactly as today"
        )


class TestRungMapping:
    """The picked strategy + its derivation evidence → the /probe-single
    rung whose success the pick presupposes."""

    def test_fingerprint_derived_http_requests_reverifies_the_fingerprint_rung(
        self,
    ):
        rung = graph._reverify_probe_rung(
            {"strategy": "http_requests", "proxy_tier": "residential"},
            "fingerprint_chrome_residential",
        )
        assert rung == "fingerprint_chrome_residential", (
            "the fingerprint rung is the pick's load-bearing evidence — re-"
            "measure IT (plain direct_http would false-block the pick)"
        )

    def test_plain_http_requests_maps_to_direct_http_at_tier(self):
        assert (
            graph._reverify_probe_rung(
                {"strategy": "http_requests", "proxy_tier": "none"}, "direct_http"
            )
            == "direct_http"
        )
        assert (
            graph._reverify_probe_rung(
                {"strategy": "http_requests", "proxy_tier": "datacenter"},
                "direct_http_datacenter",
            )
            == "direct_http_datacenter"
        )

    def test_stealth_derived_http_navigation_maps_to_cloak(self):
        assert (
            graph._reverify_probe_rung(
                {"strategy": "http_navigation", "proxy_tier": "residential"},
                "cloak_residential",
            )
            == "cloak_residential"
        )

    def test_http_navigation_defaults_to_the_playwright_rung(self):
        assert (
            graph._reverify_probe_rung(
                {"strategy": "http_navigation", "proxy_tier": "none"}, "browser_none"
            )
            == "playwright_none"
        )

    def test_playwright_maps_to_playwright_at_tier(self):
        assert (
            graph._reverify_probe_rung(
                {"strategy": "playwright", "proxy_tier": "datacenter"},
                "playwright_datacenter",
            )
            == "playwright_datacenter"
        )

    def test_internal_api_has_no_single_rung(self):
        """internal_api's evidence is count-gated DATA evidence, not a
        transport measurement — no single rung represents it, so no
        re-verification (degrade to today's behavior)."""
        assert (
            graph._reverify_probe_rung(
                {"strategy": "internal_api", "proxy_tier": "none"}, "direct_http"
            )
            == ""
        )

    def test_non_rung_evidence_never_arms_the_probe(self):
        """The re-verify only arms on evidence that NAMES a real probe rung.
        Synthetic/hermetic values ("" — no connectivity in the analysis;
        "browser" — a fixture placeholder) must never trigger a live probe,
        or hermetic neighbor suites would reach browser_service."""
        for meth in ("", "browser", "unknown_transport"):
            assert (
                graph._reverify_probe_rung(
                    {"strategy": "http_navigation", "proxy_tier": "none"}, meth
                )
                == ""
            ), f"meth={meth!r} must not arm the re-verify"


class TestBlockSignature:
    @pytest.mark.parametrize(
        "data,expected",
        [
            (CLEAN, False),
            (TRANSPORT_ERROR, False),
            (NOT_FOUND, False),
            ({"success": False, "status_code": 500}, False),
            ({"success": False, "status_code": 410}, False),
            (BLOCK_403, True),
            (BLOCK_AKAMAI, True),
            ({"success": False, "status_code": 401}, True),
            ({"success": False, "status_code": 407}, True),
            ({"success": False, "status_code": 429}, True),
            ({"success": False, "status_code": 503}, True),
            ({"success": False, "blocked": True, "status_code": 0}, True),
        ],
    )
    def test_only_measured_blocks_advance(self, data, expected):
        assert graph._is_block_signature(data) is expected


class TestProbeClient:
    def test_posts_one_rung_to_probe_single(self, monkeypatch):
        posted = {}

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"success": True, "status_code": 200}

        def fake_post(url, json=None, timeout=None):
            posted["url"] = url
            posted["payload"] = json
            posted["timeout"] = timeout
            return FakeResp()

        monkeypatch.setattr(probe_tools.httpx, "post", fake_post)
        data = probe_tools.probe_single_rung(SAMPLE_URL, "fingerprint_chrome_none")
        assert posted["url"].endswith("/probe-single")
        assert posted["payload"]["url"] == SAMPLE_URL
        assert posted["payload"]["method"] == "fingerprint_chrome_none"
        assert 0 < posted["payload"]["timeout"] <= 120
        assert data["success"] is True
        assert data["_request_url"] == SAMPLE_URL

    def test_transport_failure_returns_an_error_dict_not_a_raise(
        self, monkeypatch
    ):
        def fake_post(*a, **k):
            raise RuntimeError("connection refused")

        monkeypatch.setattr(probe_tools.httpx, "post", fake_post)
        data = probe_tools.probe_single_rung(SAMPLE_URL, "playwright_none")
        assert data["success"] is False
        assert "connection refused" in data["transport_error"]
        # And it is NOT a block signature — advisory, never advances.
        assert graph._is_block_signature(data) is False


class TestBudgetCap:
    def test_probe_budget_bounds_the_loop(self, monkeypatch):
        """When the budget is spent with rungs still standing, the LAST pick
        stands unverified (the writer window remains the real verdict) —
        the re-verify never routes out on probe evidence alone."""
        monkeypatch.setattr(graph, "_TRANSPORT_REVERIFY_MAX_PROBES", 1)

        calls: list[str] = []

        def fake_probe(url, method, job_id=0, timeout_s=90):
            calls.append(method)
            return dict(BLOCK_403)

        monkeypatch.setattr(probe_tools, "probe_single_rung", fake_probe)
        analysis = {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        }
        out, new_tried, exhausted = graph._reverify_transport(
            analysis,
            url=SAMPLE_URL,
            method_that_worked="browser_none",
            all_tried=set(),
            new_tried=[],
            job_id=431,
            skip_approvals=True,
        )
        assert calls == ["playwright_none"], "exactly one probe (the cap)"
        assert out["strategy"] == "playwright", (
            "the blocked pick advanced before the budget ended the loop"
        )
        assert exhausted is None, "never routes out on probe evidence alone"
        assert any(
            "transport re-verification" in str(t.get("reason") or "")
            for t in new_tried
        )


class TestSourcePins:
    def _node_src(self) -> str:
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            src = fh.read()
        start = src.index("def _decide_strategy(")
        end = src.index("_STRATEGY_ESCALATION = [")
        return src[start:end]

    def test_hook_sits_between_tier_axis_and_exhausted_routing(self):
        src = self._node_src()
        i_tier = src.index("escalating")  # the tier-axis arm's warning
        i_hook = src.index("wave-67 S1")  # the hook comment marker
        i_exhausted = src.index("all strategies tried+failed")
        assert i_tier < i_hook < i_exhausted, (
            "the re-verify runs after the node's tier-axis arm (so tier-"
            "escalated picks are verified too) and before exhausted routing"
        )

    def test_reverify_helpers_exist(self):
        for name in (
            "_reverify_transport",
            "_reverify_probe_rung",
            "_is_block_signature",
            "_transport_reverify_enabled",
            "_TRANSPORT_REVERIFY_MAX_PROBES",
        ):
            assert hasattr(graph, name), f"missing S1 helper: {name}"
        assert hasattr(probe_tools, "probe_single_rung")
