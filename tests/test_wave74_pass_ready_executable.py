"""[wave-74 task 1 / job 1823] A tester-certified PASS is executable below the
0.85 bar.

Prod 1823: code_tester returned ``overall_assessment: "PASS"`` at confidence
0.60 with ``ready_for_execution: true`` — the tester CERTIFIED the run — but
the PASS arm at ``route_after_testing`` requires ``confidence >= 0.85``
(MIN_CONFIDENCE_PASS), so the certified verdict fell through to
``classify_test_failure``, whose timeout arm regex-matches the word "timed
out" anywhere in tester prose, strategy-switched an already-failed strategy,
and the job died in the cascade. ``ready_for_execution`` was read NOWHERE on
the PASS path.

The fix widens the PASS arm: inside the fix budget (``test_retry_count <
MAX_TEST_RETRIES``), a PASS the tester itself certified (ready=true, conf >=
MIN_CONFIDENCE_PARTIAL) with items on the table and none of the existing
vetoes (high severity, contract, count-regression, volume, deterministic
blockers) routes to execution. Documented asymmetry: at retry EXHAUSTION the
wave-71 terminal certified-pass rescue keeps its 0.85 floor ("exhaustion
demands a higher bar", tests/test_wave71_terminal_pass_rescue.py:169) — the
companion pin here locks that the widened leg is not what serves the
exhausted path.

RED-masking rule (critic-verified): the fixture deliberately mirrors the 1823
clause profile — confidence 0.60, ready_for_execution=true,
``results.successful_extractions`` >= 1, ``phases_tested.phase1_discovery``
true, NO ``sample_products``/``sample_output`` keys, empty workspace
(PROJECT_ROOT → a fresh tmp_path) — so the ONLY route to field_confirmation
is the widened PASS arm. The wave-55 ``_state()`` helper bakes
``sample_products`` into the report, which would route the below-bar case via
the ground-truth-OVERRIDE arm and turn the flagship GREEN before the fix.
"""
from __future__ import annotations

import os
import sys
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import importlib  # noqa: E402

import pytest  # noqa: E402

# The nodes package re-exports a NODE FUNCTION named route_after_testing, so a
# plain `from ... import route_after_testing` binds the function, not the
# module (same seam as tests/test_wave55_pdp_shape_tier.py).
_rat = importlib.import_module("agents.nodes.route_after_testing")


# ── fixtures: the 1823 clause profile ────────────────────────────────────────


def _pass_report(*, confidence, ready, items, phases):
    """PASS shape mirroring tests/test_cli_contract.py:249 — verdict,
    confidence_score, ready_for_execution, an extraction count under
    ``results``, and the phases the tester exercised. Deliberately NO
    ``sample_products``/``sample_output`` (see RED-masking rule above)."""
    return {
        "overall_assessment": "PASS",
        "confidence_score": confidence,
        "ready_for_execution": ready,
        "issues": [],
        "results": {"successful_extractions": items},
        "phases_tested": dict(phases),
    }


def _state(input_mode, report):
    """Router state WITHOUT ground-truth rows: the verdict's extraction count
    is the only yield evidence, exactly as in the 1823 report."""
    return {
        "job_id": 0,
        "site_slug": "wave74-certified-pass",
        "page_type": "product",
        "input_mode": input_mode,
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "test_report": report,
        "test_retry_count": 0,
    }


def _route(state, tmp_path):
    """Direct router call with PROJECT_ROOT pinned to an EMPTY tmp_path —
    no workspace output files, so no disk-tier ground truth can masquerade."""
    with mock.patch.dict(os.environ, {"PROJECT_ROOT": str(tmp_path)}):
        return _rat.route_after_testing(state)


_SEEN_CASCADES: list[tuple[str, str]] = []


@pytest.fixture(autouse=True)
def _cascade_spy(monkeypatch):
    """_log_cascade spy (wave-55 TestOverrideArm idiom); autouse so the brief's
    zero-parameter test signatures stay verbatim."""
    _SEEN_CASCADES.clear()

    def _spy(state, action, reason):
        _SEEN_CASCADES.append((action, reason))

    monkeypatch.setattr(_rat, "_log_cascade", _spy)


def _cascade_has_action(action: str) -> bool:
    return any(a == action for a, _ in _SEEN_CASCADES)


# ── the widened PASS arm ─────────────────────────────────────────────────────


def test_pass_at_060_with_ready_true_routes_to_execution(tmp_path):
    # job 1823 shape: PASS 0.60, ready_for_execution=True, phase1 tested, items>0
    report = _pass_report(confidence=0.60, ready=True, items=305,
                          phases={"phase1_discovery": True})
    state = _state("list_page", report)
    assert _route(state, tmp_path) == "field_confirmation"
    assert not _cascade_has_action("strategy-ladder")


def test_pass_at_030_with_ready_true_still_ladders(tmp_path):
    # below MIN_CONFIDENCE_PARTIAL: wave-71 precedent — low confidence does not rescue
    report = _pass_report(confidence=0.30, ready=True, items=10,
                          phases={"phase1_discovery": True})
    dest = _route(_state("list_page", report), tmp_path)
    assert dest != "field_confirmation"


def test_ready_true_but_phase1_untested_still_goes_to_analyzer(tmp_path):
    # the existing inner gate must survive the widening (1832 defense)
    report = _pass_report(confidence=0.60, ready=True, items=5,
                          phases={"phase1_discovery": False})
    assert _route(_state("list_page", report), tmp_path) == "scraper_analyzer"


def test_high_confidence_pass_behavior_unchanged(tmp_path):
    # canonical path pin: PASS 0.90 routes field_confirmation exactly as before
    report = _pass_report(confidence=0.90, ready=True, items=7,
                          phases={"phase1_discovery": True})
    assert _route(_state("list_page", report), tmp_path) == "field_confirmation"


def test_pass_below_bar_logs_certified_pass_below_bar_cascade(tmp_path):
    # wave-55 C3 invariant: the widened leg leaves a durable cascade row
    report = _pass_report(confidence=0.60, ready=True, items=1,
                          phases={"phase1_discovery": True})
    _route(_state("list_page", report), tmp_path)
    assert _cascade_has_action("certified-pass-below-bar")


def test_below_bar_row_does_not_claim_routing_to_execution(tmp_path):
    # [wave-74 C1 text fix] the widened leg fires BEFORE the phase-coverage
    # gate and the field-quality gate, either of which may still divert the
    # route (phase1-untested → scraper_analyzer, cov reason → downgrade). The
    # durable row must describe what actually happens — a below-bar certified
    # PASS being routed on, diversion still possible — and must not promise
    # "routing to execution".
    report = _pass_report(confidence=0.60, ready=True, items=1,
                          phases={"phase1_discovery": True})
    _route(_state("list_page", report), tmp_path)
    rows = [r for a, r in _SEEN_CASCADES if a == "certified-pass-below-bar"]
    assert rows, "the widened leg must leave its durable cascade row"
    assert not any("routing to execution" in r for r in rows), rows


def test_exhausted_pass_060_ready_true_never_takes_the_widened_leg(tmp_path):
    # exhaustion pin (asymmetry doc): wave-71's terminal rescue keeps its 0.85
    # floor; this asserts only that the widened IN-BUDGET leg is not what
    # served the exhausted path — the exhausted destination is owned by the
    # rescue arms (Task 2 legitimately gates them; do not pin its destination
    # here, only the absence of the widened-leg cascade row)
    report = _pass_report(confidence=0.60, ready=True, items=1,
                          phases={"phase1_discovery": True})
    state = _state("list_page", report)
    state["test_retry_count"] = 99  # exhausted
    _route(state, tmp_path)
    assert not _cascade_has_action("certified-pass-below-bar")
