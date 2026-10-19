"""[w6h W1] execute-after-FAIL seam — telemetry row on the skip_approvals arm.

Job 690 (golde.co) executed a known-failed draft (tester FAIL, 3 high issues,
mapping remediation remap-DENIED) through ``field_confirmation``'s
``skip_approvals`` arm with nothing naming the moment — the denial existed only
as one ``route_after_testing`` cascade row, so the RCA needed SessionLog
archaeology to even find the seam. The plan (scratch/w6h_w1_plan.md,
GUARDIAN-APPROVED) lands TELEMETRY ONLY: ``_execute_after_fail_row(state)``
builds one grep-friendly ``[EXECUTE-AFTER-FAIL]`` row and the skip_approvals
arm persists it (agent=field_confirmation, via ``graph._log_event_row``,
best-effort). No routing change, no state change, no interrupt — job 680 is
the counterfactual: the same shape executed and PASSED (pc=6 substantive,
price 3/6 — OOS truth, PRICE-GATE-disclosed), so a veto here would have been
a false one (observed false-veto rate 50%, n=2).

Plan-gate revision (a): if the golde e2e re-drive PASSES without ever
reaching the arm (the 692 outcome — zero ``mapping-remap-denied`` rows, hence
zero ``[EXECUTE-AFTER-FAIL]`` rows), this R1-R8 behavioral matrix IS the
arm's evidence and the arm is recorded NOT-LIVE-TRIGGERABLE. Do not force a
killed shape to fire just to see the row live.

Harness pattern: tests/test_wave68_690_rca_fixes.py (sys.path shim +
django.setup + importlib); routing pins replicate
tests/test_wave32_remap_denial.py verbatim (R8).
"""

from __future__ import annotations

import importlib
import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

fc = importlib.import_module("webapp.agents.nodes.field_confirmation")
rat = importlib.import_module("webapp.agents.nodes.route_after_testing")

from webapp.agents.constants import MAX_TEST_RETRIES  # noqa: E402


# ─── Fixtures: the two fleet shapes (690 golde / 680 nordstrom) ┴─────────────


def _proven_dead(name: str) -> dict:
    return {
        "selector": f".{name}",
        "tested": "empty",
        "render_provenance": "full",
    }


def _state_690() -> dict:
    """The golde.co shape: tester FAIL, 4 issues (3 high), mapping remediation
    over three fields whose mappings are all PROVEN dead on full renders."""
    return {
        "job_id": 0,
        "site_slug": "no-such-workspace-slug",
        "input_mode": "list_page",
        "skip_approvals": True,
        "test_retry_count": 0,
        "remap_count": 0,
        "test_report": {
            "overall_assessment": "FAIL",
            "confidence_score": 0.85,
            "issues": [
                {"severity": "high", "description": "price missing"},
                {"severity": "high", "description": "currency missing"},
                {"severity": "high", "description": "availability missing"},
                {"severity": "medium", "description": "image slow"},
            ],
            "remediation": {
                "target": "mapping",
                "fields": ["price", "currency", "availability"],
            },
        },
        "content_analysis": {
            "fields": {
                "price": _proven_dead("price"),
                "currency": _proven_dead("currency"),
                "availability": _proven_dead("availability"),
            }
        },
    }


def _state_680() -> dict:
    """The nordstrom shape that PASSED at execution — the helper must fire a
    truthful row for it too (remap_denied=false: only price named, and the
    same helper must never become the excuse to veto it)."""
    st = _state_690()
    st["test_report"] = {
        "overall_assessment": "FAIL",
        "confidence_score": 0.8,
        "issues": [
            {"severity": "high", "description": "price missing"},
            {"severity": "medium", "description": "a"},
            {"severity": "low", "description": "b"},
        ],
        "remediation": {"target": "mapping", "fields": ["price"]},
    }
    st["content_analysis"] = {"fields": {"price": _proven_dead("price")}}
    return st


# ─── R1-R5: the row builder ──────────────────────────────────────────────────


class TestExecuteAfterFailRow:
    def test_row_fires_on_690_shape(self):
        """R1: FAIL + 3 high + remap-proven-dead → the full truthful row."""
        row = fc._execute_after_fail_row(_state_690())
        assert row is not None
        assert "[EXECUTE-AFTER-FAIL]" in row
        assert "verdict=FAIL" in row
        assert "high=3" in row
        assert "issues=4" in row
        assert "confidence=0.85" in row
        assert f"retry=0/{MAX_TEST_RETRIES}" in row
        assert "remap_denied=true" in row
        for field in ("price", "currency", "availability"):
            assert field in row, f"remediation field {field} missing from row"

    def test_row_rederives_denial_without_state_marker(self):
        """R2: the denial itself is NOT in state (it only ever existed as a
        SessionLog row) — the helper must RE-DERIVE it from content_analysis
        provenance. Strip every denial-ish key and the verdict must hold."""
        st = _state_690()
        assert st.get("remap_denied") is None
        st = {k: v for k, v in st.items() if "denied" not in k.lower()}
        row = fc._execute_after_fail_row(st)
        assert row is not None and "remap_denied=true" in row

    def test_silent_on_clean_pass(self):
        """R3: the clean-PASS arm shape (retry < MAX) must stay noise-free."""
        st = _state_690()
        st["test_report"] = {
            "overall_assessment": "PASS",
            "confidence_score": 0.95,
            "issues": [],
        }
        assert fc._execute_after_fail_row(st) is None

    def test_silent_without_report(self):
        """R4: no test_report → nothing to name → None."""
        st = _state_690()
        del st["test_report"]
        assert fc._execute_after_fail_row(st) is None
        assert fc._execute_after_fail_row({}) is None
        assert fc._execute_after_fail_row(None) is None

    def test_degraded_not_crashing(self):
        """R5: malformed / partial shapes return a row or None — never raise.
        A non-mapping remediation or an unprovable field list still yields a
        truthful row with remap_denied=false; a verdict-less report still
        fires (fire unless assessment == PASS)."""
        # 680 shape: price proven dead but listed alone → remap_denied=true
        row = fc._execute_after_fail_row(_state_680())
        assert row is not None
        assert "verdict=FAIL" in row and "high=1" in row
        assert "remap_denied=true" in row

        # remediation fields the analysis can't speak for → not provable
        st = _state_690()
        st["content_analysis"] = {"fields": {}}
        row = fc._execute_after_fail_row(st)
        assert row is not None and "remap_denied=false" in row

        # non-mapping remediation → remap cannot even be denied
        st = _state_690()
        st["test_report"]["remediation"] = {"target": "scraper", "fields": []}
        row = fc._execute_after_fail_row(st)
        assert row is not None and "remap_denied=false" in row

        # malformed report bits: issues not a list, confidence a string,
        # remediation not a dict, verdict missing — degraded but truthful
        st = {
            "job_id": 0,
            "test_retry_count": "x",
            "test_report": {
                "issues": "nope",
                "confidence_score": "high",
                "remediation": "nope",
            },
        }
        row = fc._execute_after_fail_row(st)
        assert row is None or (
            "[EXECUTE-AFTER-FAIL]" in row and "verdict=UNKNOWN" in row
        )

    def test_row_builds_via_remap_proven_dead(self):
        """The re-derivation must go through the wave-32 guard itself (not a
        re-implementation that can drift from it)."""
        source = inspect.getsource(fc._execute_after_fail_row)
        assert "_remap_proven_dead" in source


# ─── R6-R8: wiring + non-regression pins ─────────────────────────────────────


class TestWiringPins:
    def test_skip_approvals_arm_wires_the_row(self):
        """R6: the call lives INSIDE the skip_approvals branch, BEFORE its
        goto="run_execution", and persists a SessionLog row via
        _log_event_row — logger lines alone were the reason this shape stayed
        invisible through 690's RCA."""
        src = inspect.getsource(fc.field_confirmation)
        assert src.count("_execute_after_fail_row") == 1, (
            "exactly ONE call site — the skip_approvals arm (plan §3: the "
            "sample_only arm stays untouched in this landing)"
        )
        skip_idx = src.index('state.get("skip_approvals"')
        region = src[skip_idx:]
        arm_goto = region.index('goto="run_execution"')
        arm = region[:arm_goto]
        assert "_execute_after_fail_row" in arm
        assert "_log_event_row" in arm, (
            "the row must reach SessionLog (graph._log_event_row), not just "
            "the logger"
        )
        assert "try:" in arm, "best-effort: telemetry failure must never route"

    def test_attended_path_untouched(self):
        """R7: the helper call must not appear anywhere in the interrupt /
        approve / reject section (MUST-NOT 1: byte-identical attended path,
        no new interrupt)."""
        src = inspect.getsource(fc.field_confirmation)
        interrupt_idx = src.index("human_response = interrupt(")
        tail = src[interrupt_idx:]
        assert "_execute_after_fail_row" not in tail
        assert "EXECUTE-AFTER-FAIL" not in tail
        assert src.count("interrupt(") == 1, "no new interrupt introduced"
        # the helper itself must not interrupt either
        assert "interrupt(" not in inspect.getsource(fc._execute_after_fail_row)

    def test_helper_does_not_mutate_state_or_route(self):
        """Telemetry-only: the helper returns a string (or None) — it takes no
        Command, writes no state key."""
        assert fc._execute_after_fail_row(_state_690()) is None or isinstance(
            fc._execute_after_fail_row(_state_690()), str
        )
        st = _state_690()
        fc._execute_after_fail_row(st)
        assert st == _state_690(), "the helper must not mutate state"


class TestDenialArmRoutingUnchanged:
    """R8: the four test_wave32_remap_denial.py asserts, verbatim, plus the
    skip_approvals denial shape (MUST-NOT 2: the denial arm keeps routing to
    field_confirmation — a cleanup deny here would have failed job 680's
    real pass)."""

    def _state(self, fields: dict) -> dict:
        return {
            "job_id": 0,
            "site_slug": "no-such-workspace-slug",
            "input_mode": "url_list",
            "test_retry_count": 0,
            "remap_count": 0,
            "test_report": {
                "overall_assessment": "FAIL",
                "confidence_score": 0.6,
                "successful_extractions": 5,
                "issues": [],
                "remediation": {"target": "mapping", "fields": ["price"]},
            },
            "content_analysis": {"fields": fields},
        }

    def test_dead_source_full_provenance_denies_remap(self):
        st = self._state({
            "price": {"selector": ".price", "tested": "empty",
                      "render_provenance": "full"},
        })
        assert rat.route_after_testing(st) == "field_confirmation"

    def test_empty_without_full_provenance_still_remaps(self):
        st = self._state({
            "price": {"selector": ".price", "tested": "empty",
                      "render_provenance": "truncated"},
        })
        assert rat.route_after_testing(st) == "product_analyzer"

    def test_untested_mapping_still_remaps(self):
        st = self._state({"price": {"selector": ".price"}})
        assert rat.route_after_testing(st) == "product_analyzer"

    def test_partially_dead_mapping_still_remaps(self):
        st = self._state({
            "price": {"selector": ".price", "tested": "empty",
                      "render_provenance": "full"},
            "title": {"selector": "h1"},
        })
        st["test_report"]["remediation"]["fields"] = ["price", "title"]
        assert rat.route_after_testing(st) == "product_analyzer"

    def test_denial_shape_with_skip_approvals_still_routes_to_field_confirmation(self):
        st = self._state({
            "price": {"selector": ".price", "tested": "empty",
                      "render_provenance": "full"},
        })
        st["skip_approvals"] = True
        assert rat.route_after_testing(st) == "field_confirmation"
        assert st.get("skip_approvals") is True
