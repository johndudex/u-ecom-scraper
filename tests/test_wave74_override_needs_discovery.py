"""[wave-74 task 2 / job 1832] The ground-truth override and its four sibling
rescue arms require phase-1 discovery evidence.

Prod 1832 (allyfashion, ``list_page``, product-URL seed): code_tester said
NEEDS_FIXES / ready=False, but the GROUND-TRUTH OVERRIDE arm fired on the one
seed-extracted row — ``_scraper_has_real_items`` is a pure row-quality/count
check that cannot tell rows pulled from ``--input`` seeds from rows found by a
real phase-1 discovery walk. Execution then ran the discovery path, found 0
items, and the job shipped empty. The same hole exists on the four sibling
ground-truth rescue arms (access-wall, final-attempt, exhausted-partial,
exhausted-cascade), none of which had a discovery gate.

The fix adds ``_discovery_evidence_ok(report)`` — fail-closed on a missing
``discovery_coverage`` block, threshold ``found`` (post-filter real items,
contract §1) — as one extra conjunct on all five arms; ``url_list`` is exempt
at every site (seeds ARE its input contract). No tester-LLM attestation
fallback: seed rows satisfy ``_scraper_has_real_items``, so an
attestation-only gate re-opens the 1832 hole (REJECTED by the guardian gate).

RED-masking notes (fixture rationale):
- The report bakes ``sample_products`` rows (the seed-extracted rows
  ``_scraper_has_real_items`` counts — that IS the 1832 shape), NEEDS_FIXES
  verdict and ``ready_for_execution: False``. NEEDS_FIXES (unlike FAIL) does
  not trip the wave-55 confident-fail veto, so pre-fix the override fires on
  every suppression fixture — the expected RED reason.
- The exhausted-cascade yield pin routes at ``test_retry_count ==
  MAX_TEST_RETRIES`` under ``skip_approvals`` with confidence below
  MIN_CONFIDENCE_PARTIAL and a ``navigate_error`` coverage block: retry 99 is
  FINAL_RETRY_SENTINEL (the final-attempt arm owns that lane), conf >= 0.5
  lets the exhausted-partial arm pre-empt, and without the override's own
  pre-existing veto (``_cov_reason`` — which pre-fix code reads, and which
  the evidence gate deliberately does NOT) the override intercepts upstream in
  both phases. The gate reads ``found``, never the stop reason, so the pin
  stays green before AND after the fix.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import importlib  # noqa: E402

import pytest  # noqa: E402

# The nodes package re-exports a NODE FUNCTION named route_after_testing, so a
# plain `from ... import route_after_testing` binds the function, not the module
# (same seam as tests/test_wave55_pdp_shape_tier.py).
_rat = importlib.import_module("agents.nodes.route_after_testing")


# ── fixtures: the 1832 clause profile ────────────────────────────────────────


def _row(i: int) -> dict:
    """A real PDP row (title + product core field) — the seed row the tester
    extracted from ``--input``, TestOverrideArm idiom."""
    return {
        "title": f"Seed Product {i}",
        "price": 40.0 + i,
        "currency": "USD",
        "url": f"https://allyfashion.com/products/seed-{i}",
    }


def _needs_fixes_report(*, items, coverage, phases, confidence=0.8):
    """NEEDS_FIXES / ready=False with ``items`` seed-extracted rows, an
    optional ``discovery_coverage`` block, and the phases the tester ran."""
    report = {
        "overall_assessment": "NEEDS_FIXES",
        "confidence_score": confidence,
        "ready_for_execution": False,
        "issues": [],
        "results": {"successful_extractions": items},
        "phases_tested": dict(phases),
        "sample_products": [_row(i) for i in range(items)],
    }
    if coverage is not None:
        report["discovery_coverage"] = dict(coverage)
    return report


def _fail_report(*, items, coverage):
    """FAIL verdict on the same body — the wave-55 confident-fail veto's input."""
    report = _needs_fixes_report(
        items=items, coverage=coverage, phases={"phase1_discovery": True}
    )
    report["overall_assessment"] = "FAIL"
    return report


def _state(input_mode, report):
    """Router state for a product/list_page job; the report carries the only
    ground truth (no workspace artifacts for this slug on disk)."""
    return {
        "job_id": 0,
        "site_slug": "wave74-override-discovery",
        "page_type": "product",
        "input_mode": input_mode,
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "test_report": report,
        "test_retry_count": 0,
    }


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


# ── the override arm ─────────────────────────────────────────────────────────


def test_override_suppressed_without_discovery_evidence():
    # job 1832 shape: list_page, seed-only phase-2 rows, no discovery walk
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    assert _rat.route_after_testing(_state("list_page", report)) != "field_confirmation"
    assert not _cascade_has_action("ground-truth-override")


def test_override_suppressed_when_discovery_ran_but_found_zero():
    report = _needs_fixes_report(items=1,
                                 coverage={"ran_phase1": True, "found": 0},
                                 phases={"phase1_discovery": True})
    assert _rat.route_after_testing(_state("list_page", report)) != "field_confirmation"


def test_override_fires_with_real_discovery_yield():
    # today's good case must survive: discovery walked and post-filter found > 0
    report = _needs_fixes_report(items=5,
                                 coverage={"ran_phase1": True, "found": 37},
                                 phases={"phase1_discovery": True})
    assert _rat.route_after_testing(_state("list_page", report)) == "field_confirmation"


def test_url_list_override_unchanged_without_coverage():
    # seeds ARE the contract for url_list — no discovery requirement
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    assert _rat.route_after_testing(_state("url_list", report)) == "field_confirmation"


def test_confident_fail_veto_still_outranks_discovery_evidence():
    # FAIL + ready=False with retries left → veto wins regardless of evidence
    report = _fail_report(items=5, coverage={"ran_phase1": True, "found": 37})
    assert _rat.route_after_testing(_state("list_page", report)) != "field_confirmation"


# ── the four sibling rescue arms ─────────────────────────────────────────────


def test_exhausted_rescues_suppressed_without_discovery_evidence():
    # 1832's exact exhaustion shape: seed-only rows must not ship via the
    # rescue arms either (this is the lane that actually served prod 1832)
    # [wave-74 C1] destination strengthened: this shape is a FINAL-sentinel
    # attempt without skip_approvals, so the honest terminal is human_approval
    # (the supervised escalation — cleanup is the intake lane's honest twin,
    # pinned by test_exhausted_cascade_rescue_suppressed_... below).
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    state = _state("list_page", report)
    state["test_retry_count"] = 99
    dest = _rat.route_after_testing(state)
    assert not _cascade_has_action("cascade-exhausted-rescue")
    assert not _cascade_has_action("ground-truth-override")
    assert dest == "human_approval"


def test_exhausted_cascade_rescue_suppressed_without_discovery_evidence():
    # 1832's literal lane: intake (skip_approvals) at budget exhaustion with
    # seed-only rows — the exhausted-cascade rescue arm must not ship them.
    # retry = MAX_TEST_RETRIES (99 is the FINAL sentinel, owned by the
    # final-attempt arm) and confidence below MIN_CONFIDENCE_PARTIAL so the
    # exhausted-partial arm does not pre-empt the cascade arm.
    # [wave-74 C1] destination strengthened: with the evidence conjunct on the
    # terminal-cleanup invariant too, the suppression holds all the way down —
    # the honest exhausted-fail destination is cleanup, NOT a redirect that
    # converts cleanup → run_execution on seed rows (the 1832 doomed run).
    report = _needs_fixes_report(items=1, coverage=None, phases={}, confidence=0.35)
    state = _state("list_page", report)
    state["test_retry_count"] = _rat.MAX_TEST_RETRIES
    state["skip_approvals"] = True
    dest = _rat.route_after_testing(state)
    assert not _cascade_has_action("cascade-exhausted-rescue")
    assert not _cascade_has_action("ground-truth-override")
    assert dest == "cleanup"


def test_final_attempt_suppression_row_names_the_evidence_reason():
    # review fix: the FINAL arm's fall-through row claimed "no real items" —
    # false in the 1832 shape (a real seed row IS present; the rescue was
    # suppressed for lack of phase-1 discovery evidence). The row must say why
    # the rescue did not fire — and must not claim a terminal the
    # terminal-cleanup invariant below may still convert.
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    state = _state("list_page", report)
    state["test_retry_count"] = 99  # FINAL_RETRY_SENTINEL — the final-attempt arm
    state["skip_approvals"] = True
    _rat.route_after_testing(state)
    rows = [r for a, r in _SEEN_CASCADES if a == "final-attempt-cleanup"]
    assert rows, "the suppressed FINAL arm must still leave its cleanup row"
    assert any(
        "no phase-1 discovery evidence" in r and "override suppressed" in r
        for r in rows
    ), rows
    assert not any("no real items" in r for r in rows), rows
    assert not _cascade_has_action("final-attempt-rescue")


def test_exhausted_cascade_rescue_still_fires_with_discovery_yield():
    # pin: gating must not kill the healthy exhausted rescue
    report = _needs_fixes_report(items=5,
                                 coverage={"ran_phase1": True, "found": 37,
                                           "stop_reason": "navigate_error"},
                                 phases={"phase1_discovery": True},
                                 confidence=0.35)
    state = _state("list_page", report)
    state["test_retry_count"] = _rat.MAX_TEST_RETRIES
    state["skip_approvals"] = True
    assert _rat.route_after_testing(state) == "field_confirmation"
    assert _cascade_has_action("cascade-exhausted-rescue")


# ── [wave-74 C1] the terminal-cleanup invariant carries the evidence gate ────
#
# C1 (final review, verified on 1832): the exhausted arms suppress the seed-row
# rescues (the conjuncts above) but the fall-through hands a CLEAN cov_reason
# to `_exhausted_cleanup_redirect` — which checks the seven vetoes +
# `_scraper_has_real_items(min_count=1)` and converts cleanup → run_execution.
# `_discovery_coverage_failure` is a deliberate no-op on a missing block, so
# the 1832 shape (seed-only, no `discovery_coverage`) sails through and the
# doomed execution the wave exists to prevent runs anyway on the intake lane.


def test_exhausted_intake_seed_only_lands_honest_cleanup_not_execution():
    """C1 RED: intake-lane navigation job at exhaustion, seed-only rows, no
    discovery evidence → the destination must be the honest cleanup, NOT the
    redirect's run_execution, and the truthful suppression row must still be
    on the record."""
    report = _needs_fixes_report(items=1, coverage=None, phases={}, confidence=0.35)
    state = _state("navigation", report)
    state["test_retry_count"] = _rat.MAX_TEST_RETRIES
    state["skip_approvals"] = True
    dest = _rat.route_after_testing(state)
    assert dest == "cleanup", (
        f"seed-only exhaustion must land the honest cleanup, got {dest}"
    )
    assert _cascade_has_action("cascade-exhausted-cleanup")


def test_redirect_url_list_still_converts_with_seed_rows():
    """C1 companion pin (a): url_list seeds ARE the input contract — the
    redirect's legitimate lane for them is unchanged. Exercised at the
    invariant directly: no exhausted arm reaches it for a url_list job with
    clean vetoes (the rescue legs run the same min_count floor and pre-empt),
    so the graph-level conversion for this lane is unreachable by
    construction; the invariant's url_list exemption is what the fix must
    preserve."""
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    dest = _rat._exhausted_cleanup_redirect(_state("url_list", report), "cleanup")
    assert dest == "run_execution"
    assert _cascade_has_action("working-scraper-rescue")


def test_redirect_prod410_shape_with_discovery_yield_still_converts():
    """C1 companion pin (b): the redirect's prod-410 purpose survives — a
    navigation job whose run had a REAL phase-1 walk with post-filter yield
    (ran_phase1 + found > 0) still converts cleanup → run_execution at
    exhaustion. Row count sits between the invariant's min_count=1 floor and
    the rescue arms' min_count=3 navigation floor, so the invariant (not a
    rescue leg) is what serves it."""
    report = _needs_fixes_report(
        items=2,
        coverage={"ran_phase1": True, "discovered_urls": 48, "found": 25},
        phases={"phase1_discovery": True},
        confidence=0.35,
    )
    state = _state("navigation", report)
    state["test_retry_count"] = _rat.MAX_TEST_RETRIES
    state["skip_approvals"] = True
    dest = _rat.route_after_testing(state)
    assert dest == "run_execution", (
        f"prod-410 shape must still convert to execution, got {dest}"
    )
    assert _cascade_has_action("working-scraper-rescue")


def test_final_attempt_null_core_suppression_row_is_truthful():
    """C1 text fix: the FINAL arm's honest-text repair covers only the
    evidence-suppression shape — a real-items + missing_core_gate-only
    suppression (url_list here, so evidence is not the suppressor) still fell
    through to the false "no real items → cleanup" row. The row must name the
    actual reason (the null core column), never claim items are missing."""
    report = _needs_fixes_report(items=1, coverage=None, phases={})
    report["results"]["field_coverage"] = {
        "price": {"status": "MISSING", "coverage": "0%"},
    }
    state = _state("url_list", report)
    state["test_retry_count"] = 99  # FINAL_RETRY_SENTINEL — the final-attempt arm
    state["skip_approvals"] = True
    _rat.route_after_testing(state)
    rows = [r for a, r in _SEEN_CASCADES if a == "final-attempt-cleanup"]
    assert rows, "the suppressed FINAL arm must still leave its cleanup row"
    assert not any("no real items" in r for r in rows), rows
    assert any("price" in r for r in rows), rows
