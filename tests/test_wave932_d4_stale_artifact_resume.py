"""[wave-93.2 D4] Stale-artifact resume — skip flags must require evidence
of a PASSING generation.

Prod shape (job 2647, the same wave as yeti 2698): check_tracker's
existence arm set skip flags from bare ``os.path.isfile`` over workspace
artifacts that belonged to a FAILED attempt (its phase stamps looked
fresh), so the rerun skipped the writer entirely and cascaded out on the
stale FAIL verdict (overall_assessment FAIL, confidence 0.90) without any
generation. Finalize publishes the analysis archive (test_report.json
included) for EVERY job regardless of outcome, and the production
``scrapers/{slug}/scraper.py`` key is written ONLY from a SUCCESS finalize
— so a passing report or a promoted scraper is the only artifact evidence
that can license reuse.

Contract pinned here (both decision sites):
- existence arm (stuck in_progress site): a draft whose attempt produced a
  FAIL report / no report / no promoted scraper → skip_code_generation
  refused AND skip_product_analysis refused (coupled regeneration);
  skip_site_analysis may stand (passive probe evidence).
- a PASS report (workspace or published archive) or Site.has_scraper →
  today's skip behavior preserved.
- rescrape diff arm: an unchanged config vs a completed twin no longer
  licenses skip_code without passing-generation evidence either.

Run: docker compose exec -T django python -m pytest ../tests/test_wave932_d4_stale_artifact_resume.py -q
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]

URL = "https://stale-resume.example/products/widget"
SLUG = "stale-resume-example"


def _mute_resume_log(monkeypatch):
    import agents.graph as _graph

    monkeypatch.setattr(_graph, "_log_event_row", lambda *a, **k: None)
    try:
        import agents.graph as _graph_wa

        monkeypatch.setattr(_graph_wa, "_log_event_row", lambda *a, **k: None)
    except ImportError:
        pass


def _site(status="in_progress", **kw):
    from scraper import models

    defaults = {"url": URL, "slug": SLUG, "status": status, "has_scraper": False}
    defaults.update(kw)
    return models.Site.objects.create(**defaults)


def _plant_workspace(tmp_path, report=None):
    """The stale-attempt shape: draft + analysis artifacts (+ optional
    test_report verdict) in the workspace."""
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "scraper_draft.py").write_text("# stale draft\n", encoding="utf-8")
    (ws / "site_analysis.json").write_text('{"stale": true}', encoding="utf-8")
    (ws / "product_analysis.json").write_text('{"stale": true}', encoding="utf-8")
    if report is not None:
        (ws / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


def _plant_archive_report(tmp_path, report):
    arch = tmp_path / "scrapers" / SLUG / "analysis"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


FAIL_REPORT = {"overall_assessment": "FAIL", "confidence_score": 0.9}
PASS_REPORT = {"overall_assessment": "PASS", "confidence_score": 0.97}


def _state(**extra):
    base = {
        "job_id": 999,
        "url": URL,
        "site_slug": SLUG,
        "sample_only": True,
        "rescrape": False,
        "input_mode": "url_list",
        "target_fields": ["price", "title"],
        "search_criteria": "",
        "skip_approvals": True,
    }
    base.update(extra)
    return base


class TestExistenceArm:
    def test_failed_attempt_artifacts_trigger_regeneration(
        self, tmp_path, monkeypatch
    ):
        """THE D4 test: draft + FAIL 0.90 report from a failed attempt → NO
        code/content skip; the writer must run again."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _plant_workspace(tmp_path, report=FAIL_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.goto == "setup_workspace"
        assert cmd.update["skip_code_generation"] is False
        assert cmd.update["skip_product_analysis"] is False
        # site analysis is passive probe evidence — may stand
        assert cmd.update["skip_site_analysis"] is True

    def test_missing_report_and_no_promoted_scraper_regenerates(
        self, tmp_path, monkeypatch
    ):
        """Artifacts from a KILLED attempt (no report at all, scraper never
        promoted) → regeneration, never reuse."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _plant_workspace(tmp_path, report=None)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["skip_code_generation"] is False
        assert cmd.update["skip_product_analysis"] is False

    def test_passing_report_preserves_skips(self, tmp_path, monkeypatch):
        """Pinned existing behavior: a PASS workspace report (a watchdog
        re-drive mid-run) keeps every skip."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _plant_workspace(tmp_path, report=PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["skip_code_generation"] is True
        assert cmd.update["skip_product_analysis"] is True
        assert cmd.update["skip_site_analysis"] is True

    def test_published_pass_archive_counts(self, tmp_path, monkeypatch):
        """Evidence source 2: the published archive report PASSes (workspace
        copy absent — e.g. a re-drive on a cleaned workspace)."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _plant_workspace(tmp_path, report=None)
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["skip_code_generation"] is True

    def test_promoted_scraper_counts(self, tmp_path, monkeypatch):
        """Evidence source 3: Site.has_scraper (SUCCESS-only promotion) →
        reuse licensed even with no readable report."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress", has_scraper=True)
        _plant_workspace(tmp_path, report=None)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["skip_code_generation"] is True

    def test_published_fail_archive_does_not_license_reuse(
        self, tmp_path, monkeypatch
    ):
        """A FAIL archive (the last attempt failed) is NOT evidence: the
        guard refuses even though the file exists."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _plant_workspace(tmp_path, report=None)
        _plant_archive_report(tmp_path, FAIL_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["skip_code_generation"] is False


class TestRescrapeDiffArm:
    def _twin(self):
        from scraper import models

        models.ScrapeJob.objects.create(
            url=URL,
            status=models.ScrapeJob.STATUS_COMPLETED,
            input_mode="url_list",
            target_fields=["price", "title"],
        )

    def test_unchanged_twin_with_failed_generation_refuses_skip_code(
        self, tmp_path, monkeypatch
    ):
        """The config diff says 'unchanged', but the artifacts on disk are a
        failed attempt's → skip_code refused, product coupled with it."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="complete")
        self._twin()
        _plant_workspace(tmp_path, report=FAIL_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state(rescrape=True))
        assert cmd.goto == "setup_workspace"
        assert cmd.update["skip_code_generation"] is False
        assert cmd.update["skip_product_analysis"] is False

    def test_unchanged_twin_with_passing_generation_still_skips(
        self, tmp_path, monkeypatch
    ):
        """Pinned existing behavior: unchanged config + a PASS report → the
        selective reuse stands."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="complete")
        self._twin()
        _plant_workspace(tmp_path, report=PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state(rescrape=True))
        assert cmd.update["skip_code_generation"] is True
        assert cmd.update["skip_product_analysis"] is True
