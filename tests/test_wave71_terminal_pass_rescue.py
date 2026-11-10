"""[wave-71 W1(iv)] Terminal certified-PASS rescue (712 class).

Local 712 (briscoes navigation): cycle-4 verdict was PASS 0.90 with
``ready_for_execution: true`` and 4 priced NZD rows — living in the
tester's PROSE, invisible to ``_scraper_has_real_items`` (which reads
sample_products/sample_output/output files only). Budget exhausted →
cleanup. Zero execution on a certified verdict.

Contract (plan D4, critique-verified):
- env ``SCRAPER_TERMINAL_PASS_RESCUE`` — default-OFF allow-set, byte-
  identical router when unset;
- arm sits immediately BEFORE the exhausted gate (after absent-draft and
  park-unhealthy; the volume/det bounces' exhausted fall-through reaches
  it): ``retry_count >= MAX_TEST_RETRIES and assessment == "PASS" and
  ready_for_execution is True and confidence >= MIN_CONFIDENCE_PASS and
  not _contract_bad and not missing_core_gate and not _det_blockers``;
- destination: ``field_confirmation`` under skip_approvals (auto-approves
  → run_execution — prod jobs EXECUTE, they do not park), else
  ``human_approval``;
- the rescue reads the VERDICT, not the disk (that is the point — 712's
  yield was prose-only);
- deliberately NOT vetoes: high_severity-only issues, _count_regression,
  _volume_reason, _cov_reason (all consumed their fix attempts by
  exhaustion; blocking on them reproduces 712/714);
- returned through the retest/grace wrappers like every terminal arm;
- composes with D1: a documented-unavailable field does not block it.

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_terminal_pass_rescue.py -q"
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

ENV = "SCRAPER_TERMINAL_PASS_RESCUE"

# 712's verdict: certified PASS with NO structured samples and NO rescuable
# output file — the yield lived in tester PROSE. No ``results.successful_
# extractions`` claim either: today's exhausted-partial arm already ships a
# certified PASS whose validity is provable on disk; D4 exists for the
# verdict-only shape. Route tests mock PROJECT_ROOT to an EMPTY workspace so
# no real job's leftovers on disk can masquerade as ground truth.
_CERT_PASS = {
    "overall_assessment": "PASS",
    "confidence_score": 0.90,
    "ready_for_execution": True,
    "issues": [],
    "results": {},
    "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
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


def _state(report=None, **over):
    state = {
        "job_id": 0,
        "site_slug": "briscoes-co-nz",
        "page_type": "product",
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "input_mode": "navigation",
        "test_report": report if report is not None else dict(_CERT_PASS),
        "skip_approvals": True,
        "test_retry_count": rat.MAX_TEST_RETRIES,
        "forced_retest_count": 0,
    }
    state.update(over)
    return state


class TestEnvHelper:
    def test_default_off(self, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        assert rat._terminal_pass_rescue_enabled() is False

    def test_allow_set(self, monkeypatch):
        for val in ("1", "true", "yes", "on"):
            monkeypatch.setenv(ENV, val)
            assert rat._terminal_pass_rescue_enabled() is True, val

    def test_deny_values(self, monkeypatch):
        for val in ("0", "false", "no", "off", "", "junk"):
            monkeypatch.setenv(ENV, val)
            assert rat._terminal_pass_rescue_enabled() is False, val


class TestRescueFires:
    def test_certified_pass_at_exhaustion_executes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(ENV, "1")
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state()) == "field_confirmation"

    def test_without_skip_approvals_goes_to_human(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(ENV, "1")
        st = _state(skip_approvals=False)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "human_approval"

    @pytest.mark.django_db
    def test_count_regression_is_not_a_veto(
        self, tmp_path, monkeypatch
    ):
        """R13 accepted-risk pin: a regressed-but-certified PASS still
        rescues (the regression consumed its fix attempts; blocking here
        reproduces 714). Uses navigation input_mode — post-D2 a search_term
        job cannot set _count_regression at all."""
        from scraper.models import ScrapeJob

        ScrapeJob.objects.create(
            url="https://briscoes-co-nz.example/",
            status=ScrapeJob.STATUS_COMPLETED,
            product_count=9845,
            site_folder="briscoes-co-nz",
        )
        monkeypatch.setenv(ENV, "1")
        st = _state(input_mode="navigation", search_criteria=None)
        st["test_report"] = dict(_CERT_PASS)
        st["test_report"]["results"] = {"successful_extractions": 20}
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"


class TestHardVetoes:
    def test_env_unset_is_byte_identical(self, tmp_path, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state()) == "cleanup"

    def test_not_ready_does_not_rescue(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rep = dict(_CERT_PASS)
        rep["ready_for_execution"] = False
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(report=rep)) == "cleanup"

    def test_low_confidence_does_not_rescue(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rep = dict(_CERT_PASS)
        rep["confidence_score"] = 0.6
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(report=rep)) == "cleanup"

    def test_fail_verdict_does_not_rescue(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rep = dict(_CERT_PASS)
        rep["overall_assessment"] = "FAIL"
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(report=rep)) != "field_confirmation"

    def test_contract_bad_vetoes(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        ws = tmp_path / "workspace" / "briscoes-co-nz"
        ws.mkdir(parents=True)
        (ws / "scraper_draft.py").write_text("print('hi')\n", encoding="utf-8")
        rep = dict(_CERT_PASS)
        rep["deterministic_gate"] = "cli_contract"  # legacy string stamp
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(report=rep)) == "cleanup"

    def test_det_blockers_veto(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ENV, "1")
        rep = dict(_CERT_PASS)
        rep["issues"] = [{
            "issue_type": "WRONG_VALUE",
            "field": "price",
            "severity": "high",
            "suggested_fix": "parse the sale-price node, not the struck one",
        }]
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state(report=rep)) == "cleanup"

    def test_missing_core_vetoes_without_d1_exemption(
        self, tmp_path, monkeypatch
    ):
        rows = [
            {"title": f"Look {i}", "price": None, "availability": "in stock",
             "currency": "USD",
             "url": f"https://briscoes.co.nz/product/p{i}",
             "src_url": "https://briscoes.co.nz/search?q=outdoor"}
            for i in range(1, 4)
        ]
        ws = tmp_path / "workspace" / "briscoes-co-nz"
        ws.mkdir(parents=True)
        (ws / "output_sample.json").write_text(
            json.dumps({"metadata": {}, "products": rows}), encoding="utf-8"
        )
        monkeypatch.setenv(ENV, "1")
        monkeypatch.delenv("SCRAPER_FIELD_UNAVAIL_EXEMPT", raising=False)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state()) == "cleanup"

    @pytest.mark.django_db
    def test_composes_with_d1_exemption(self, tmp_path, monkeypatch):
        """D1×D4: the same state WITH the documented-unavailable evidence
        and D1's env on → the rescue fires."""
        rows = [
            {"title": f"Look {i}", "price": None, "availability": "in stock",
             "currency": "USD",
             "url": f"https://briscoes.co.nz/product/p{i}",
             "src_url": "https://briscoes.co.nz/search?q=outdoor"}
            for i in range(1, 4)
        ]
        ws = tmp_path / "workspace" / "briscoes-co-nz"
        ws.mkdir(parents=True)
        (ws / "output_sample.json").write_text(
            json.dumps({"metadata": {}, "products": rows}), encoding="utf-8"
        )
        monkeypatch.setenv(ENV, "1")
        monkeypatch.setenv("SCRAPER_FIELD_UNAVAIL_EXEMPT", "1")
        st = _state()
        st["content_analysis"] = {"fields": {"price": {
            "notes": "Probed p1, p2, p3: no price node, no JSON-LD offers, "
            "no API field — catalog publishes no prices.",
        }}}
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"


class TestSourcePins:
    _SRC = open(
        os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
    ).read()

    # The rescue arm = comment marker up to the exhausted gate.
    _START = _SRC.find("TERMINAL CERTIFIED-PASS RESCUE")
    _END = _SRC.find("if retry_count >= MAX_TEST_RETRIES:")
    _SEG = _SRC[_START:_END] if _START != -1 and _END != -1 else ""

    def test_arm_exists_and_sits_before_the_exhausted_gate(self):
        assert self._START != -1 and self._END != -1
        assert self._START < self._END, (
            "the rescue must fire BEFORE the exhausted gate (the bounces' "
            "fall-through reaches it; the gate's cleanup arms must not)"
        )

    def test_wraps_retest_and_grace_checks(self):
        assert "_terminal_after_retest_check(" in self._SEG
        assert "_terminal_after_grace_check(" in self._SEG, (
            "the rescue returns through the same terminal wrappers as every "
            "other arm (wave-22 forced-retest latch + grace)"
        )

    def test_destination_mapping(self):
        assert re.search(
            r'"field_confirmation"\s*'
            r'if state\.get\("skip_approvals", False\)\s*'
            r'else "human_approval"',
            self._SEG,
        ), (
            "skip_approvals ⇒ field_confirmation (auto-approve → "
            "run_execution); otherwise human_approval"
        )

    def test_reads_verdict_not_disk(self):
        code = "\n".join(
            ln for ln in self._SEG.splitlines() if not ln.lstrip().startswith("#")
        )
        assert "_scraper_has_real_items" not in code, (
            "the rescue reads the certified verdict, NOT the disk (712's "
            "yield was prose-only)"
        )

    def test_veto_conjuncts(self):
        for conjunct in (
            'assessment == "PASS"',
            '(report or {}).get("ready_for_execution") is True',
            "confidence >= MIN_CONFIDENCE_PASS",
            "not _contract_bad",
            "not missing_core_gate",
            "not _det_blockers",
            "_terminal_pass_rescue_enabled()",
        ):
            assert conjunct in self._SEG, f"missing veto conjunct: {conjunct}"
