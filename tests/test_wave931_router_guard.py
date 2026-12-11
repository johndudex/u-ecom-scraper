"""[wave-93.1 W93.1-4] Router guard — never commit a same-cycle BLOCKED lane.

RCA evidence (scratch/rca_yeti_dec, SessionLog sequences 2481:431-434,
2482:463-464, 2647:657-658): within ONE cycle, ``_transport_reverify``
measured a rung BLOCKED, advanced the ladder, and the standing pick the
reverify returned WAS a lane whose transport maps to that just-measured
blocked rung — committed (writer window or terminal CASCADE "strategy-switch"
row) as if it were fresh evidence:

    431-433  [TRANSPORT-REVERIFY] rung playwright_{none,dc,res} BLOCKED
    434      [CASCADE] action=strategy-switch http_navigation→playwright

The second defect (2482 round 3, seq 451→462): the tester extracted 12/12
rows, diagnosed the draft's discovery truncation and wrote an EXPLICIT
``remediation.target: "scraper"`` (fields + reason — "do NOT switch
strategy") — and ``classify_test_failure``'s navigate_error coverage
heuristic overrode it into a strategy switch. One discovery-retry from PASS.

FIX:
  (a) ``_reverify_transport`` records the rungs whose LATEST this-cycle
      verdict is a measured BLOCK; a CLEAN re-measure of the same rung clears
      it (fresh evidence overrides — the wave-67 "re-verify the advanced
      pick" rescue stays intact), and the budget-spent COMMIT path never
      stands on a lane whose mapped rung (``_reverify_probe_rung``) is in
      that set — it advances to the next ladder lane instead, exhausting
      honestly when nothing unblocked remains. The set travels on the
      analysis (``reverify_blocked_rungs``) for RCA. Same-cycle only: the
      existing ``strategies_tried`` recording already keeps later cycles off
      the blocked lanes, and routing functions cannot mutate state.
  (b) ``_remediation_scraper_diagnosis`` recognizes the yeti-class testers'
      concrete PLURAL shape — ``fields`` (non-empty list) and ``reason``
      (non-empty) — so the wave-20 precedence contract ("an explicit scraper
      diagnosis outranks the zero-item and discovery-coverage verdicts")
      actually fires on the reports production writes. Bare
      ``{"target": "scraper"}`` still changes nothing; every unproven-run
      guard keeps precedence.

Harness: mirrors tests/test_wave67_s1_transport_reverify.py's ``s1_env`` for
``_decide_strategy``/``_reverify_transport`` and
tests/test_wave20_router_remediation.py for the classifier contract.

Run (SERIALIZED — never two concurrent pytest runs):
  docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp \\
    PYTEST_TIMEOUT=240 python -m pytest tests/test_wave931_router_guard.py -q'
"""

from __future__ import annotations

import importlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = importlib.import_module("agents.graph")  # noqa: E402
probe_tools = importlib.import_module("agents.tools.probe_tools")  # noqa: E402
route = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402

SLUG = "w931-router-guard-example-com"
SAMPLE_URL = "https://example.com/p/sample-1"

BLOCK_403 = {"success": False, "status_code": 403, "blocked": True}
CLEAN = {"success": True, "status_code": 200, "title": "Sample Product"}


# ═══════════════════════════════════════════════════════════════════════════
# (a) the blocked-rung guard inside _reverify_transport
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def guard_env(monkeypatch):
    """Deterministic tier axis: every tier counts as configured so the
    guard's advances are environment-independent (prod would consult real
    proxy config)."""
    monkeypatch.setattr(graph, "_tier_configured", lambda tier: True)


class TestBlockedRungGuard:
    """The wave-67 S1 shapes, replayed with the guard's expectations."""

    def test_budget_spent_commit_never_stands_on_a_blocked_rung(
        self, guard_env, monkeypatch
    ):
        """RED (the 2482 seq 463→464 shape): budget 1, the pick's rung
        (playwright_none) measures BLOCKED, the block-advance lands on
        playwright@none — the SAME blocked rung. Today the budget-spent
        return commits playwright@none (a same-cycle measured-block lane) to
        a writer window; post-fix the guard advances the tier axis so the
        standing pick's rung was never measured blocked this cycle."""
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
        assert exhausted is None, "never routes out on probe evidence alone"
        assert out["strategy"] == "playwright"
        assert out["proxy_tier"] == "datacenter", (
            f"RED: the standing pick is playwright@{out.get('proxy_tier')} — "
            "the lane whose rung (playwright_none) was measured BLOCKED this "
            "cycle, committed exactly as seq 464 committed it; the guard "
            "must advance to a lane whose rung is unmeasured"
        )
        assert graph._reverify_probe_rung(
            out, out.get("connectivity", {}).get("method_that_worked", "")
        ) not in ("playwright_none",), (
            "the committed pick's mapped rung is not this cycle's blocked rung"
        )
        # the skip is recorded honestly
        assert any(
            "BLOCKED this cycle" in str(t.get("reason") or "") for t in new_tried
        ), f"the blocked-lane skip must be recorded (got {new_tried})"

    def test_clean_remeasure_of_a_blocked_rung_clears_the_block(
        self, guard_env, monkeypatch
    ):
        """PIN (the refined guard's override rule): a block-advance that
        lands back on a lane mapping to the SAME rung re-probes it (the
        wave-67 "re-verify the advanced pick" contract), and a CLEAN verdict
        is fresh evidence — the this-cycle block no longer stands and the
        pick commits with nothing blocked behind it. A measured block must be
        overridable by a measured clean, never by silence."""
        calls: list[str] = []
        responses = [dict(BLOCK_403), dict(CLEAN)]

        def fake_probe(url, method, job_id=0, timeout_s=90):
            calls.append(method)
            return dict(responses.pop(0))

        monkeypatch.setattr(probe_tools, "probe_single_rung", fake_probe)
        analysis = {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        }
        out, _new_tried, exhausted = graph._reverify_transport(
            analysis,
            url=SAMPLE_URL,
            method_that_worked="browser_none",
            all_tried=set(),
            new_tried=[],
            job_id=431,
            skip_approvals=True,
        )
        assert calls == ["playwright_none", "playwright_none"], (
            "the advanced pick is re-verified on its own rung (wave-67)"
        )
        assert out["strategy"] == "playwright"
        assert exhausted is None, "a clean re-measure commits the pick"
        assert "reverify_blocked_rungs" not in out, (
            "the fresh clean verdict cleared this cycle's block — no blocked "
            "rung stands behind the committed pick"
        )

    def test_inconclusive_remeasure_does_not_clear_the_block(
        self, guard_env, monkeypatch
    ):
        """PIN: a transport ERROR is not evidence — it must not un-block a
        rung this cycle measured BLOCKED (the commit guard stays armed)."""
        monkeypatch.setattr(graph, "_TRANSPORT_REVERIFY_MAX_PROBES", 1)
        responses = [
            dict(BLOCK_403),
            {"success": False, "transport_error": "probe died"},
        ]
        calls: list[str] = []

        def fake_probe(url, method, job_id=0, timeout_s=90):
            calls.append(method)
            return dict(responses.pop(0))

        monkeypatch.setattr(probe_tools, "probe_single_rung", fake_probe)
        analysis = {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        }
        out, _new_tried, exhausted = graph._reverify_transport(
            analysis,
            url=SAMPLE_URL,
            method_that_worked="browser_none",
            all_tried=set(),
            new_tried=[],
            job_id=431,
            skip_approvals=True,
        )
        assert calls == ["playwright_none"]
        assert exhausted is None, "never routes out on probe evidence alone"
        assert out.get("reverify_blocked_rungs") == ["playwright_none"], (
            "an error is not fresh evidence — the measured block stands on the analysis"
        )

    def test_block_verdict_stamps_the_blocked_rungs_on_the_analysis(
        self, guard_env, monkeypatch
    ):
        """The measured-block set travels on the analysis for RCA (the seq
        431-434 shapes show only the terminal CASCADE row today)."""
        monkeypatch.setattr(graph, "_TRANSPORT_REVERIFY_MAX_PROBES", 1)

        def fake_probe(url, method, job_id=0, timeout_s=90):
            return dict(BLOCK_403)

        monkeypatch.setattr(probe_tools, "probe_single_rung", fake_probe)
        analysis = {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        }
        out, _new_tried, _exhausted = graph._reverify_transport(
            analysis,
            url=SAMPLE_URL,
            method_that_worked="browser_none",
            all_tried=set(),
            new_tried=[],
            job_id=431,
            skip_approvals=True,
        )
        assert out.get("reverify_blocked_rungs") == ["playwright_none"], (
            "RED: the analysis carries no record of which rungs THIS cycle "
            "measured blocked"
        )

    def test_clean_probe_carries_no_blocked_rungs_key(self, monkeypatch):
        """Byte-identity control: a clean/inconclusive reverify adds NO key
        to the analysis (today's shape preserved verbatim)."""
        monkeypatch.setattr(
            probe_tools, "probe_single_rung", lambda *a, **k: dict(CLEAN)
        )
        analysis = {
            "strategy": "http_navigation",
            "proxy_tier": "none",
            "connectivity": {"method_that_worked": "browser_none"},
        }
        out, _new_tried, exhausted = graph._reverify_transport(
            analysis,
            url=SAMPLE_URL,
            method_that_worked="browser_none",
            all_tried=set(),
            new_tried=[],
            job_id=431,
            skip_approvals=True,
        )
        assert exhausted is None
        assert out["strategy"] == "http_navigation", "a clean probe keeps the pick"
        assert "reverify_blocked_rungs" not in out, (
            "no blocked rungs → no new key (byte-identical analysis)"
        )


class TestUcRecipeDispatchPin:
    """The task's (a) scenario at the consumption site: a uc-recipe pick
    whose uc rung measures BLOCKED this cycle must not survive the dispatch
    as the uc strategy."""

    def _reentry(self, **over):
        st = {
            "job_id": 431,
            "site_slug": SLUG,
            "skip_approvals": True,
            "url": SAMPLE_URL,
            "scraper_analysis": {
                "strategy": "http_requests",
                "proxy_tier": "residential",
            },
            "test_report": {
                "overall_assessment": "FAIL",
                "crash_error": "403 Forbidden on the uc rung",
            },
            "probe_result": {"connectivity": {"method_that_worked": "uc_residential"}},
            "strategies_tried": [{"strategy": "http_requests", "reason": "failed"}],
        }
        st.update(over)
        return st

    def _env(self, tmp_path, monkeypatch, responses):
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True)
        monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
        monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_enforce_anti_bot_strategy", lambda a, s, f: a)
        monkeypatch.setattr(graph, "_apply_listing_seed_strategy", lambda a, st: a)

        def fake_derive(state):
            return {
                "strategy": "http_navigation",
                "proxy_tier": "residential",
                "connectivity": {"method_that_worked": "uc_residential"},
                "strategy_justification": "test fixture uc pick",
            }

        monkeypatch.setattr(graph, "_derive_strategy", fake_derive)
        calls: list[str] = []

        def fake_probe(url, method, job_id=0, timeout_s=90):
            calls.append(method)
            if responses:
                return dict(responses.pop(0))
            return dict(CLEAN)

        monkeypatch.setattr(probe_tools, "probe_single_rung", fake_probe)
        return calls, ws

    def test_uc_rung_blocked_dispatch_never_selects_the_uc_recipe(
        self, tmp_path, monkeypatch
    ):
        """The uc-recipe pick's rung (uc_residential) measures BLOCKED this
        cycle → the dispatch advances OFF the uc recipe (ladder: playwright)
        and terminates honestly when the advanced lane is blocked too — the
        committed analysis names the uc recipe NOWHERE."""
        calls, ws = self._env(
            tmp_path,
            monkeypatch,
            [dict(BLOCK_403), dict(BLOCK_403)],  # uc rung, then playwright rung
        )
        out = graph._decide_strategy(self._reentry())
        assert calls[0] == "uc_residential", (
            "the uc recipe maps to the uc rung (re-measured first)"
        )
        assert calls[1] == "playwright_residential", (
            "the uc block advanced the ladder (no uc re-probe)"
        )
        update = getattr(out, "update", {}) or {}
        analysis = update.get("scraper_analysis") or {}
        assert analysis.get("strategy") == "playwright", (
            "the dispatch must NOT select the uc recipe after a measured uc "
            "block (seq 464's shape)"
        )
        assert analysis.get("reverify_blocked_rungs") == [
            "playwright_residential",
            "uc_residential",
        ], "the measured blocks travel on the committed analysis (sorted set)"
        # both blocked lanes are recorded as tried with honest reasons
        tried = update.get("strategies_tried") or []
        assert {
            t.get("strategy")
            for t in tried
            if isinstance(t, dict)
            and "transport re-verification" in str(t.get("reason") or "")
        } >= {"http_navigation", "playwright"}
        # the exhausted ladder terminates honestly — no writer window behind
        # a doubly-blocked lane
        assert getattr(out, "goto", None) in ("cleanup", "human_approval")
        on_disk = json.loads((ws / "scraper_analysis.json").read_text(encoding="utf-8"))
        assert on_disk.get("strategy") == "playwright"


# ═══════════════════════════════════════════════════════════════════════════
# (b) the explicit "scraper" remediation target outranks the navigate_error
# heuristic (the 2482 round-3 shape)
# ═══════════════════════════════════════════════════════════════════════════


def _yeti_round3_report() -> dict:
    """Job 2482 round 3 (seq 451→462): 12/12 rows extracted, discovery
    truncated (load-more 403 → stop_reason=navigate_error), tester verdict
    remediation.target="scraper" with the PLURAL concrete channels the
    production tester writes — fields[] + reason — and NO field/fix/issues."""
    return {
        "overall_assessment": "FAIL",
        "confidence_score": 0.9,
        "ready_for_execution": False,
        "results": {"successful_extractions": 12, "failed_extractions": 0},
        "crash_error": "",
        "discovery_coverage": {
            "ran_phase1": True,
            "stop_reason": "navigate_error",
            "found": 69,
            "discovered_urls": 69,
        },
        "remediation": {
            "target": "scraper",
            "fields": [
                "url",
                "title",
                "price",
                "availability",
                "currency",
                "status_code",
                "src_url",
                "scraped_at",
            ],
            "reason": (
                "The prescribed http_navigation strategy is correct and "
                "measured-working on this site. The fix is in the scraper: "
                "treat the load-more 403 as truncation, not a catalog end. "
                "Do NOT switch strategy."
            ),
        },
        "issues": [],
    }


class TestRemediationPrecedence:
    def test_explicit_scraper_target_outranks_navigate_error(self):
        """RED (2482 round 3, seq 462): an explicit, concrete target=scraper
        verdict must not be overridden by the navigate_error coverage
        heuristic into a strategy switch."""
        report = _yeti_round3_report()
        action, why = route.classify_test_failure(report, "http_navigation")
        assert action == "scraper", (
            f"RED: the navigate_error heuristic overrode the tester's "
            f"explicit scraper diagnosis → ({action!r}, {why!r}) — the exact "
            "seq 462 strategy switch, one discovery-retry from PASS"
        )
        assert "scraper" in why.lower() or "tester" in why.lower()

    def test_bare_scraper_target_still_changes_nothing(self):
        """CONTROL (wave-20 contract): a bare {"target": "scraper"} with no
        concrete channel keeps the heuristic verdict."""
        report = _yeti_round3_report()
        report["remediation"] = {"target": "scraper"}
        action, why = route.classify_test_failure(report, "http_navigation")
        assert action == "strategy", (
            f"the vague-remediation guard must hold (got ({action!r}, {why!r}))"
        )
        assert "navigate_error" in why

    def test_unproven_run_guards_keep_precedence(self):
        """CONTROL (wave-20 contract): 429/throttle/launch guards stay ABOVE
        the promotion."""
        report = _yeti_round3_report()
        report["crash_error"] = "429 Too Many Requests — rate limited"
        action, _why = route.classify_test_failure(report, "http_navigation")
        assert action == "retest", "an explicit 429 is never a scraper verdict"

        report2 = _yeti_round3_report()
        report2["discovery_coverage"]["stop_reason"] = "navigate_throttled"
        action2, _why2 = route.classify_test_failure(report2, "http_navigation")
        assert action2 == "retest", "backpressure is UNPROVEN coverage, not a verdict"

    def test_traceback_report_keeps_scraper_action(self):
        """CONTROL: the 2482 round-2 shape (items 0 + FileNotFoundError
        traceback + concrete target=scraper) routes to the code fix — the
        traceback arm already did; the promotion lands on the same action."""
        report = _yeti_round3_report()
        report["results"] = {"successful_extractions": 0}
        report["crash_error"] = (
            'Traceback (most recent call last):\n  File "scraper_draft.py", '
            "line 543, in load_urls_from_file\nFileNotFoundError: [Errno 2] "
            "No such file or directory: 'input_urls.json'"
        )
        action, _why = route.classify_test_failure(report, "http_navigation")
        assert action == "scraper"

    def test_strategy_target_still_strategies(self):
        """CONTROL: an explicit target=strategy verdict keeps the switch."""
        report = _yeti_round3_report()
        report["remediation"] = {
            "target": "strategy",
            "reason": "the transport cannot reach the listing",
        }
        action, why = route.classify_test_failure(report, "http_navigation")
        assert action == "strategy", f"got ({action!r}, {why!r})"
        assert "navigate_error" in why

    def test_no_remediation_coverage_failure_still_strategies(self):
        """CONTROL (wave-20 legacy pin): no remediation → the navigate_error
        coverage verdict byte-for-byte."""
        report = _yeti_round3_report()
        report.pop("remediation")
        action, why = route.classify_test_failure(report, "http_navigation")
        assert action == "strategy"
        assert "discovery navigate_error (gave up, not exhausted)" in why


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
