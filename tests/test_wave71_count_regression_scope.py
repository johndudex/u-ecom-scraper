"""[wave-71 W1(ii)] Count-regression scope: query-narrowed runs are not
discovery regressions (714 class).

Local 714 (briscoes, search_term "outdoor furniture"): three clean tester
PASSes (0.93/0.95/0.95) were each killed by the count-regression gate
comparing a NARROW query run (20 rows) against the site's ALL-TIME-BEST
full-catalog prior (9,845) — zero execution on three working scrapers.
The ``_narrowed`` guard already exempts url_list/list_page/firstn/filter/
scope_value; it does not exempt ``search_term``, whose whole point is a
subset of the catalog.

Contract:
- ``_narrowed`` gains ``search_term`` in the input_mode tuple — a
  query-narrowed run is never judged against a full-catalog prior;
- ``navigation`` (no query — full-catalog enumeration) keeps the gate:
  a true discovery regression still bounces;
- the regression arithmetic itself is untouched (prior ≥20 rows,
  tested_n > 5, <10% band).

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_count_regression_scope.py -q"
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

SLUG = "briscoes-co-nz"
PRIOR_N = 9845
TESTED_N = 20  # 714's actual numbers: 20 extracted vs 9,845 prior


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


def _rows(n):
    return [
        {
            "title": f"Outdoor Setting {i}",
            "price": f"{299 + i}.00",
            "availability": "in stock",
            "currency": "NZD",
            "url": f"https://briscoes.co.nz/product/p{i}",
            "src_url": "https://briscoes.co.nz/search?q=outdoor+furniture",
        }
        for i in range(1, n + 1)
    ]


def _stage_output(tmp_path, rows):
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "output_sample.json").write_text(
        json.dumps({"metadata": {}, "products": rows}), encoding="utf-8"
    )


def _pass_report(**over):
    rep = {
        "overall_assessment": "PASS",
        "confidence_score": 0.95,
        "ready_for_execution": True,
        "issues": [],
        "results": {"successful_extractions": TESTED_N},
        "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
    }
    rep.update(over)
    return rep


def _state(report=None, **over):
    state = {
        "job_id": 0,
        "site_slug": SLUG,
        "page_type": "product",
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "input_mode": "search_term",
        "search_criteria": "outdoor furniture",
        "test_report": report if report is not None else _pass_report(),
        "skip_approvals": True,
        "test_retry_count": 0,
        "forced_retest_count": 0,
    }
    state.update(over)
    return state


@pytest.fixture()
def prior_run(db):
    """A completed full-catalog prior (the all-time-best the gate compares)."""
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url=f"https://{SLUG}/",
        status=ScrapeJob.STATUS_COMPLETED,
        product_count=PRIOR_N,
        site_folder=SLUG,
    )


class TestSearchTermExemption:
    @pytest.mark.django_db
    def test_query_narrowed_pass_is_not_a_regression(
        self, tmp_path, monkeypatch, prior_run
    ):
        """714 shape: search_term 20-vs-9845 with a certified PASS ships —
        today all three clean PASSes died on this comparison."""
        _stage_output(tmp_path, _rows(TESTED_N))
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(_state()) == "field_confirmation"

    @pytest.mark.django_db
    def test_navigation_full_catalog_regression_still_gated(
        self, tmp_path, monkeypatch, prior_run
    ):
        """True regression catch: navigation (full-catalog enumeration,
        no query) extracting 20 of a 9,845 prior is still a discovery
        regression — the gate must keep firing."""
        _stage_output(tmp_path, _rows(TESTED_N))
        st = _state(input_mode="navigation", search_criteria=None)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) != "field_confirmation"

    @pytest.mark.django_db
    def test_url_list_exemption_unchanged(self, tmp_path, monkeypatch, prior_run):
        """Pin: the existing url_list/list_page scope exemption survives D2
        byte-identically."""
        _stage_output(tmp_path, _rows(TESTED_N))
        st = _state(input_mode="url_list", search_criteria=None)
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"


class TestScopePins:
    def test_narrowed_tuple_includes_search_term(self):
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        assert re.search(
            r'_narrowed = \(\s*'
            r'_scope_cr in \("firstn", "filter"\)\s*'
            r'or bool\(\(state\.get\("scope_value"\) or ""\)\.strip\(\)\)\s*'
            r'or \(state\.get\("input_mode"\) or ""\)\.strip\(\)\s*'
            r'in \("url_list", "list_page", "search_term"\)\s*'
            r"\)",
            src,
        ), "_narrowed must exempt search_term (query-narrowed ≠ discovery "
        "regression); navigation (no query) deliberately stays gated"

    def test_regression_arithmetic_untouched(self):
        """The band math is not relaxed — only the scope set changes."""
        src = open(
            os.path.join(ROOT, "webapp/agents/nodes/route_after_testing.py")
        ).read()
        assert "_prior_n >= 20" in src
        assert re.search(r"_tested_n > 5 and _tested_n < \(_prior_n \* 0\.10\)", src)
