"""[wave-71 W1(i)] Documented-unavailable core-field exemption (1637 class).

Prod 1637 (truesociety-com): the product-analyzer PROVED the site publishes
no price (3 sampled PDPs named in ``content_analysis.fields.price.notes``,
no anchor — the analyzer DECLINED to map). The tester then PASSed 0.95 with
``ready_for_execution: true`` — and the router still chased the null price
through 2 refine cycles + a grace 4th window to a 0-row cleanup: 185 writer
calls, ~9.6M input tokens, zero execution.

The evidence contract (.opencode/agents/product-analyzer.md:120-137):
``tested: false`` + notes is the UNPROVEN marker ("do NOT write 'not
available'"); PROVEN not-available = ≥3 probed samples named in notes with
NO anchor (selector/api_path/jsonld_key/attribute all empty). The live
render's string verdicts ("verified"/"empty"/"skipped" — field_verification
overwrites ``tested``) always disqualify: they outrank analyzer prose.

Contract:
- ``_field_documented_unavailable(state, field)`` — anchor-free + notes +
  no live-render verdict + env ``SCRAPER_FIELD_UNAVAIL_EXEMPT`` on
  (default-OFF allow-set: unset ⇒ byte-identical router);
- the effective gate is ``missing_core_gate``: None only when EVERY dead
  core column is exempt (fail-closed on the first non-exempt dead column —
  the R1 kill: no first-dead-column order dependence);
- exempt ⇒ severity escalation (:2364) and the veto sites (:2650-2658
  override, :2709+:2717 access-wall pair, :3033 exhausted-partial,
  :3073 intake rescue) read the gate; the redirect kwargs keep the RAW
  ``missing_core`` so terminal logs stay truthful;
- exempt remediations do not re-arm the grace (D1-grace, wave22 file pins);
- kill switch ``SCRAPER_FIELD_UNAVAIL_EXEMPT=0`` ⇒ today's routes.

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_field_unavail_exempt.py -q"
"""
from __future__ import annotations

import importlib
import json
import os
import re
import sys
import contextlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402

ENV = "SCRAPER_FIELD_UNAVAIL_EXEMPT"

# The truesociety shape: ONLY price is dead — title/availability/currency
# populated (plus src_url, the plumbing field every two-phase run carries).
# (All-three-null would make the exemption fail closed unless the
# analyzer documented availability+currency too — pinned in TestFailClosed.)
_NULL_PRICE_ROWS = [
    {
        "title": f"Bridal Look {i}",
        "price": None,
        "availability": "in stock",
        "currency": "USD",
        "url": f"https://truesociety.com/products/look-{i}",
        "src_url": "https://truesociety.com/collections/bridal",
    }
    for i in range(1, 5)
]

# Contract-shaped documented-unavailable entry: NO anchor keys, notes naming
# the ≥3 probed samples, ``tested`` absent (analyzer prose, not the live
# render's verdict vocabulary).
_UNAVAIL_PRICE = {
    "notes": (
        "Probed 3 sample PDPs (https://truesociety.com/products/look-1, "
        "look-2, look-3): no price element in DOM, no JSON-LD offers block, "
        "no price field in the embedded state — this bridal catalog does "
        "not publish prices."
    ),
}


@contextlib.contextmanager
def mock_project_root(tmp_path):
    old = os.environ.get("PROJECT_ROOT")
    os.environ["PROJECT_ROOT"] = str(tmp_path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("PROJECT_ROOT", None)
        else:
            os.environ["PROJECT_ROOT"] = old


def _stage_output(tmp_path, slug, rows, name="output_sample.json"):
    ws = tmp_path / "workspace" / slug
    ws.mkdir(parents=True, exist_ok=True)
    (ws / name).write_text(
        json.dumps({"metadata": {}, "products": rows}), encoding="utf-8"
    )
    return ws / name


def _pass_report(**over):
    rep = {
        "overall_assessment": "PASS",
        "confidence_score": 0.95,
        "ready_for_execution": True,
        "issues": [],
        "results": {"successful_extractions": 4},
        "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
    }
    rep.update(over)
    return rep


def _state(tmp_path=None, report=None, **over):
    state = {
        "job_id": 0,
        "site_slug": "truesociety-com",
        "page_type": "product",
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "input_mode": "url_list",
        "test_report": report if report is not None else _pass_report(),
        "content_analysis": {"fields": {"price": dict(_UNAVAIL_PRICE)}},
        "skip_approvals": True,
        "test_retry_count": 0,
        "forced_retest_count": 0,
    }
    if tmp_path is not None:
        _stage_output(tmp_path, "truesociety-com", _NULL_PRICE_ROWS)
    state.update(over)
    return state


# ── the evidence-contract helper ────────────────────────────────────────────


class TestDocumentedUnavailableHelper:
    """``_field_documented_unavailable`` truth table (the evidence contract)."""

    def test_contract_shaped_entry_is_exempt(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        assert rat._field_documented_unavailable(_state(), "price") is True

    def test_env_unset_is_byte_identical_router(self, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        assert rat._field_documented_unavailable(_state(), "price") is False

    def test_env_off_disables(self, monkeypatch):
        for val in ("0", "false", "no", "off"):
            monkeypatch.setenv(ENV, val)
            assert rat._field_documented_unavailable(_state(), "price") is False, (
                f"{ENV}={val!r} must keep the router byte-identical"
            )

    def test_anchor_disqualifies(self, monkeypatch):
        """A MAPPED field never exempts — the analyzer mapped a source, so a
        null column is a mapping bug the writer can fix (1219/1227 shape)."""
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"]["selector"] = "span.price"
        assert rat._field_documented_unavailable(st, "price") is False

    def test_resolved_value_disqualifies(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"]["resolved_value"] = "Free"
        assert rat._field_documented_unavailable(st, "price") is False

    def test_empty_notes_disqualify(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"]["notes"] = ""
        assert rat._field_documented_unavailable(st, "price") is False

    def test_missing_notes_key_disqualifies(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"] = {"tested": None}
        assert rat._field_documented_unavailable(st, "price") is False

    def test_live_render_string_verdicts_disqualify(self, monkeypatch):
        """field_verification overwrites ``tested`` with a string verdict —
        the render outranks the analyzer prose."""
        monkeypatch.setenv(ENV, "1")
        for verdict in ("verified", "empty", "skipped"):
            st = _state()
            st["content_analysis"]["fields"]["price"]["tested"] = verdict
            assert rat._field_documented_unavailable(st, "price") is False, (
                f"tested={verdict!r} is a live-render verdict — it must "
                "outrank analyzer prose"
            )

    def test_boolean_false_is_the_unproven_marker(self, monkeypatch):
        """``tested: false`` + notes is the analyzer's UNPROVEN marker
        (product-analyzer.md:120-137: "do NOT write 'not available'") —
        it must NEVER fire the exemption."""
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"]["tested"] = False
        assert rat._field_documented_unavailable(st, "price") is False

    def test_string_false_is_accepted(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"]["price"]["tested"] = "false"
        assert rat._field_documented_unavailable(st, "price") is True

    def test_missing_field_entry_disqualifies(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"]["fields"] = {}
        assert rat._field_documented_unavailable(st, "price") is False

    def test_no_content_analysis_disqualifies(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st["content_analysis"] = {}
        assert rat._field_documented_unavailable(st, "price") is False

    def test_product_analysis_fallback_reads(self, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state()
        st.pop("content_analysis")
        st["product_analysis"] = {"fields": {"price": dict(_UNAVAIL_PRICE)}}
        assert rat._field_documented_unavailable(st, "price") is True


# ── the 1637 route ──────────────────────────────────────────────────────────


class TestPassRouteWithExemption:
    def test_pass_with_documented_unavailable_price_routes_gap_ack(
        self, tmp_path, monkeypatch
    ):
        """1637 shape: analyzer-documented no-price + null price column +
        tester PASS 0.95 ready=true → field_confirmation (the gap rides the
        existing honest payload). Today the null column forces high_severity
        and the verdict dies in the refine-fix ladder."""
        monkeypatch.setenv(ENV, "1")
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(tmp_path)) == "field_confirmation"

    def test_kill_switch_restores_today_route(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "0")
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(tmp_path)) != "field_confirmation"


class TestFailClosed:
    """The exemption needs the FULL evidence contract, and EVERY dead column."""

    def test_partial_evidence_keeps_the_veto(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state(tmp_path)
        st["content_analysis"]["fields"]["price"]["tested"] = "verified"
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) != "field_confirmation"

    def test_second_dead_column_not_documented_fails_closed(
        self, tmp_path, monkeypatch
    ):
        """R1 kill: availability ALSO dead (null on every row) but only price
        documented → exemption must NOT fire (no order dependence — the
        first dead column being documented is not enough)."""
        monkeypatch.setenv(ENV, "1")
        rows = [
            {"title": f"Bridal Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        _stage_output(tmp_path, "truesociety-com", rows)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state()) != "field_confirmation"

    def test_all_dead_columns_documented_passes(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rows = [
            {"title": f"Bridal Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        _stage_output(tmp_path, "truesociety-com", rows)
        st = _state()
        st["content_analysis"]["fields"]["availability"] = {
            "notes": (
                "Probed look-1, look-2, look-3: no stock/availability "
                "indicator anywhere on the PDP."
            ),
        }
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"


# ── veto-site swaps (behavioral) ────────────────────────────────────────────


class TestVetoSitesWithExemption:
    def test_access_wall_rescue_fires_when_exempt(self, tmp_path, monkeypatch):
        """The :2709+:2717 pair: with price documented-unavailable, real
        items beat the wall (today the missing-core veto keeps the pair
        silent and the job cleans up)."""
        monkeypatch.setenv(ENV, "1")
        st = _state(tmp_path)
        st["access_wall_cycles"] = 2
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"

    def test_exhausted_partial_arm_ships_when_exempt(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        st = _state(tmp_path)
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        st["test_report"] = _pass_report(confidence_score=0.7)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"

    def test_exhausted_partial_veto_holds_without_exemption(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(ENV, "0")
        st = _state(tmp_path)
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        st["test_report"] = _pass_report(confidence_score=0.7)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) != "field_confirmation"


# ── source pins (wiring is the contract for the swap set) ──────────────────


_SRC = open(os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")).read()


class TestSourcePins:
    def test_gate_is_defined_next_to_the_escalation(self):
        assert "missing_core_gate" in _SRC, (
            "the effective gate (missing_core_gate) must exist — D1 swaps the "
            "veto-driving variable, not the evidence rule"
        )
        assert "_field_documented_unavailable" in _SRC
        assert "_field_unavail_exempt_enabled" in _SRC, (
            "the env helper must exist (default-OFF allow-set idiom)"
        )

    def test_severity_escalation_reads_the_gate(self):
        assert re.search(
            r"if missing_core_gate and not high_severity:", _SRC
        ), "severity escalation must read missing_core_gate (exempt ⇒ no force)"

    def test_override_veto_reads_the_gate(self):
        assert re.search(
            r"not _cov_reason\s*"
            r"and not missing_core_gate\s*"
            r"and not _contract_bad\s*",
            _SRC,
        ), "ground-truth override veto must read the gate (see test_f15 pin)"

    def test_access_wall_pair_reads_the_gate(self):
        """BOTH sides of the pair swap together — swapping only the veto arm
        would create a silent POSITIVE arm (critique #3)."""
        assert not re.search(
            r"if not _contract_bad and not missing_core and "
            r"_scraper_has_real_items\(",
            _SRC,
        ), "access-wall positive arm (:2709) must read the gate"
        assert not re.search(
            r"if not _contract_bad and missing_core and _scraper_has_real_items\(",
            _SRC,
        ), "access-wall veto arm (:2717) must read the gate"

    def test_exhausted_vetoes_read_the_gate(self):
        assert re.search(
            r"if missing_core_gate:\s*"
            r"# \[wave-55 GAP-1\]",
            _SRC,
        ), "exhausted-partial veto (:3033) must read the gate"
        assert re.search(
            r"if missing_core_gate and _rescue_items:", _SRC
        ), "intake rescue veto (:3073) must read the gate"

    def test_redirect_kwargs_keep_raw_missing_core(self):
        """Terminal logs stay truthful: the cleanup redirect still receives
        the RAW missing_core (critique #3 — do not log an exemption the run
        did not grant)."""
        assert re.search(
            r"cov_reason=_cov_reason, missing_core=missing_core,",
            _SRC,
        ), "redirect kwargs must keep the raw missing_core"

    def test_no_report_veto_sites_read_the_gate(self):
        """The no-report rescue sites (:2226/:2263) read the gate too —
        a documented-unavailable field must not veto a no-report rescue."""
        assert _SRC.count("missing_core_gate") >= 6, (
            "every swapped site (:2226, :2263, :2364, :2650, :2709, :2717, "
            ":2865, :3033, :3073) reads the gate — at least 6 uses expected"
        )
