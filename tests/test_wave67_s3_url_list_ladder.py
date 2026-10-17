"""[wave-67 S3] url_list jobs skip the http_navigation rung.

Prod proof: 1285 (discogs, 100min) — the CASCADE laddered
http_requests → http_navigation for a url_list job with ONE seed PDP.
http_navigation is a discovery-phase strategy; with user-supplied item URLs
there is nothing to discover — the rung can only replay the same PDP fetches
(``remaps=0`` seq 161, phase-2 "suspiciously fast (3.9s)" seq 262) — and it
burned a full second writer window (32.3min) before the ladder reached
playwright, which passed on its first draft.

The fix: the escalation ladder for ``input_mode=url_list`` goes
http_requests → playwright directly. Discovery-ladder rungs only apply when
a discovery phase exists. Navigation modes are untouched (default
``input_mode=""`` keeps today's ladder verbatim).

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_s3_url_list_ladder.py -q'
"""
from __future__ import annotations

import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

graph = importlib.import_module("agents.graph")  # noqa: E402

SLUG = "s3-url-list-example-com"


def _pick(strategy, tier="none"):
    return {
        "strategy": strategy,
        "proxy_tier": tier,
        "strategy_justification": "test fixture pick",
    }


class TestEscalateSkipsNavigationRung:
    def test_url_list_ladders_straight_to_playwright(self):
        analysis, goto = graph._escalate_strategy(
            _pick("http_requests"), {"http_requests"}, input_mode="url_list"
        )
        assert analysis["strategy"] == "playwright", (
            "url_list has no discovery phase — http_navigation can only "
            "replay the same PDP fetches (1285: a 32.3min vacuous window)"
        )
        assert goto is None

    def test_navigation_modes_keep_the_navigation_rung(self):
        for mode in ("", "navigation", "list_page", "search_term"):
            analysis, goto = graph._escalate_strategy(
                _pick("http_requests"), {"http_requests"}, input_mode=mode
            )
            assert analysis["strategy"] == "http_navigation", (
                f"input_mode={mode!r} keeps today's ladder verbatim"
            )

    def test_internal_api_still_never_picked_by_escalation(self):
        analysis, _ = graph._escalate_strategy(
            _pick("playwright"), {"http_requests", "http_navigation", "playwright"},
            input_mode="navigation",
        )
        assert analysis["strategy"] == "playwright", (
            "exhaustion routing, never a manufactured internal_api rung"
        )

    def test_url_list_from_navigation_still_reaches_playwright(self):
        """The skip must not strand the walk: chosen=http_navigation (an old
        pick) + url_list → the next rung is playwright."""
        analysis, goto = graph._escalate_strategy(
            _pick("http_navigation"), {"http_navigation"}, input_mode="url_list"
        )
        assert analysis["strategy"] == "playwright"
        assert goto is None

    def test_exhaustion_still_routes_out_for_url_list(self):
        analysis, goto = graph._escalate_strategy(
            _pick("playwright"),
            {"http_requests", "http_navigation", "playwright"},
            input_mode="url_list",
            skip_approvals=True,
        )
        assert goto == "cleanup", "exhaustion routing is unchanged"
        assert analysis["strategy"] == "playwright"


class TestNextRungHelper:
    def test_url_list_next_rung_skips_navigation(self):
        assert (
            graph._next_strategy_rung("http_requests", set(), input_mode="url_list")
            == "playwright"
        )

    def test_default_next_rung_unchanged(self):
        assert graph._next_strategy_rung("http_requests", set()) == "http_navigation"


class TestNodeLevelUrlList:
    def test_url_list_reentry_never_commits_a_navigation_window(self, monkeypatch, tmp_path):
        """Node-level: a url_list re-entry whose deterministic pick was the
        failed http_requests lands on playwright — no http_navigation window
        is committed (the 1285 shape), and no ladder entry mentions it."""
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True)
        monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
        monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
        monkeypatch.setattr(
            graph,
            "_enforce_anti_bot_strategy",
            lambda analysis, slug, filename: analysis,
        )
        monkeypatch.setattr(
            graph, "_apply_listing_seed_strategy", lambda analysis, state: analysis
        )
        monkeypatch.setattr(
            graph,
            "_derive_strategy",
            lambda state: {
                "strategy": "http_requests",
                "proxy_tier": "none",
                "connectivity": {"method_that_worked": "direct_http"},
            },
        )
        state = {
            "job_id": 0,  # S1 hook inert — S3 is about the ladder, not probes
            "site_slug": SLUG,
            "input_mode": "url_list",
            "skip_approvals": True,
            "scraper_analysis": {"strategy": "http_requests"},
            "test_report": {
                "overall_assessment": "FAIL",
                "crash_error": "403 Forbidden on rung 1",
            },
            "strategies_tried": [],
        }
        out = graph._decide_strategy(state)
        update = getattr(out, "update", {}) or {}
        assert (update.get("scraper_analysis") or {}).get("strategy") == "playwright"
        for t in update.get("strategies_tried") or []:
            assert (t.get("strategy") if isinstance(t, dict) else t) != (
                "http_navigation"
            )
        assert getattr(out, "goto", None) == "code_writer"


class TestStrike1BounceHonorsUrlList:
    def test_bounce_passes_input_mode_through(self):
        """The strike-1 no-op bounce walks the same ladder when it NAMES the
        next axis (the rung itself is spent by scraper_analyzer) — a
        url_list job's bounce must not name the vacuous rung."""
        state = {
            "job_id": 0,
            "site_slug": SLUG,
            "input_mode": "url_list",
            "scraper_analysis": {"strategy": "http_requests", "proxy_tier": "none"},
            "strategies_tried": [],
        }
        out = graph._noop_strike1_ladder_bounce(state, {"noop_fix_cycles": 1})
        assert out is not None, "the bounce still fires for a fresh rung"
        assert "playwright" in (out.get("feedback_for_writer") or ""), (
            "the bounce names playwright — url_list skips http_navigation"
        )
        assert "http_navigation" not in (out.get("feedback_for_writer") or "")


class TestS3SourcePins:
    def test_skip_lives_in_the_escalate_walk(self):
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            src = fh.read()
        esc = src[
            src.index("def _escalate_strategy(") : src.index("_EXECUTION_RECYCLE_MAX")
        ]
        i_skip = esc.index('if _skip_nav and nxt == "http_navigation":')
        i_ladder = esc.index("_STRATEGY_ESCALATION[idx + 1:]")
        assert i_ladder < i_skip < esc.index("return analysis, (", i_ladder), (
            "the url_list skip sits inside the ladder walk itself"
        )
