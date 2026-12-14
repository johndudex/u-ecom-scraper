"""[wave-94] Same-site listing-reuse lane — honesty artifacts (plan_impl_reuse
§3 tests 13/14; §1.1e confirm-site writers).

The stamp lane is HONEST by construction: a confirmed reuse writes a decision
artifact (workspace mirror + FM analysis/ key) carrying the source job's owner
(cross-user reuse is BY DESIGN and auditable), the job notes carry the
[LISTING-REUSE] stamp, a SessionLog row lands at check_tracker, and NO triage
surface is touched (D13: ``_esc`` and ``_LANE_MAP`` literals unchanged).

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/webapp/tests/test_wave94_reuse_honesty.py -q'
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fm_is_project_root(tmp_path, monkeypatch):
    """[R31 fixture] The wave-94 evidence/decision accessors read the archive
    via src.artifacts (the File Master) — the channel setup_workspace's
    _restore_from_archive hydrates exclusively. In tests FM storage IS the
    tmp PROJECT_ROOT tree: file-planting helpers keep working and no test
    ever touches the real File Master. Only `exists`/`read`/`write` are
    stubbed — read_text/read_json/write_text/write_json resolve the module
    globals at call time, so they route through these; tests that capture FM
    writes (fm_captures) override `write` after this fixture cleanly."""
    import src.artifacts as artifacts

    base = tmp_path

    def _p(key):
        return base / str(key)

    monkeypatch.setattr(artifacts, "exists", lambda key: _p(key).is_file())
    monkeypatch.setattr(
        artifacts, "read", lambda key, timeout=None: _p(key).read_bytes()
    )
    monkeypatch.setattr(
        artifacts, "write", lambda key, data: _p(key).write_bytes(data) or 0
    )


TASKS_PY = os.path.join(ROOT, "webapp", "scraper", "tasks.py")
TRIAGE_PY = os.path.join(ROOT, "webapp", "scraper", "triage.py")

SITE_URL = "https://reuse-honesty.example"
URL_OLD = "https://reuse-honesty.example/collections/old-listing"
URL_NEW = "https://reuse-honesty.example/collections/new-listing"
SLUG = "reuse-honesty-example"


def _users():
    from django.contrib.auth.models import User

    owner = User.objects.create_user("source-owner", "s@example.com", "x")
    submitter = User.objects.create_user("new-submitter", "n@example.com", "x")
    return owner, submitter


def _site(status="complete", **kw):
    from scraper.models import Site

    defaults = {
        "url": SITE_URL,
        "name": SLUG,
        "slug": SLUG,
        "status": status,
        "has_scraper": False,
    }
    defaults.update(kw)
    return Site.objects.create(**defaults)


def _prior_job(owner=None, **kw):
    """The source generation: a COMPLETED prior run owned by ``owner``."""
    from scraper.models import ScrapeJob

    defaults = {
        "url": URL_OLD,
        "status": ScrapeJob.STATUS_COMPLETED,
        "input_mode": "list_page",
        "search_criteria": URL_OLD,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "product_count": 100,
    }
    if owner is not None:
        defaults["user"] = owner
    defaults.update(kw)
    return ScrapeJob.objects.create(**defaults)


def _current_job(submitter=None, **kw):
    from scraper.models import ScrapeJob

    defaults = {
        "url": URL_NEW,
        "status": ScrapeJob.STATUS_PENDING,
        "input_mode": "list_page",
        "search_criteria": URL_NEW,
        "target_fields": ["title", "price"],
        "page_type": "product",
    }
    if submitter is not None:
        defaults["user"] = submitter
    defaults.update(kw)
    return ScrapeJob.objects.create(**defaults)


def _plant_archive_report(tmp_path, report):
    arch = tmp_path / "scrapers" / SLUG / "analysis"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


def _state(job_id, **extra):
    base = {
        "job_id": job_id,
        "url": URL_NEW,
        "site_slug": SLUG,
        "input_mode": "list_page",
        "search_criteria": URL_NEW,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "sample_only": True,
        "rescrape": True,
        "skip_approvals": True,
        "reuse_consent": True,
    }
    base.update(extra)
    return base


@pytest.fixture()
def fm_captures(monkeypatch):
    """Capture the FM-side artifact writes (best-effort writer)."""
    import src.artifacts as artifacts

    captured = {}

    def fake_write(key, data):
        captured[key] = data
        return len(data)

    monkeypatch.setattr(artifacts, "write", fake_write)
    return captured


class TestCrossUserReuse:
    """Test 13 (m3a): cross-user reuse proceeds; owner recorded; D10 visible."""

    def test_reuse_proceeds_and_records_source_owner(
        self, tmp_path, fm_captures, django_capture_on_commit_callbacks
    ):
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings
        from scraper.models import SessionLog

        owner, submitter = _users()
        _site(status="complete")
        prior = _prior_job(owner=owner)
        job = _current_job(submitter=submitter)
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state(job.pk))
        assert cmd.goto == "setup_workspace"
        assert cmd.update["reuse_listing"]["stage"] == "baseline", (
            "reuse proceeds for a DIFFERENT-owner submitter (the source job's "
            "owner is recorded, never consulted as a gate)"
        )
        ws_decision = json.loads(
            (tmp_path / "workspace" / SLUG / "reuse_decision.json").read_text()
        )
        assert ws_decision["source_job_owner"] == owner.username
        assert ws_decision["source_job_id"] == prior.id
        # [D10] the one-shot counter is auditable from the artifact
        assert ws_decision["evidence"]["baseline_attempts"] == 0
        # the FM analysis/ key carries the same decision
        fm_key = f"scrapers/{SLUG}/analysis/reuse_decision.json"
        assert fm_key in fm_captures
        fm_decision = json.loads(fm_captures[fm_key].decode("utf-8"))
        assert fm_decision["source_job_owner"] == owner.username
        # SessionLog honesty row at check_tracker
        rows = list(
            SessionLog.objects.filter(job_id=job.pk, agent="check_tracker").values_list(
                "content", flat=True
            )
        )
        assert any("[LISTING-REUSE]" in c for c in rows)


class TestHonestySurface:
    """Test 14: notes + artifact keys; NO triage_lane; _esc/_LANE_MAP (D13)."""

    def test_notes_stamp_and_artifact_keys(self, tmp_path, fm_captures):
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        owner, submitter = _users()
        _site(status="complete")
        prior = _prior_job(owner=owner)
        job = _current_job(submitter=submitter)
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state(job.pk))
        stamp = cmd.update["reuse_listing"]
        assert stamp["stage"] == "baseline"
        job.refresh_from_db()
        assert "[LISTING-REUSE]" in (job.notes or "")
        assert f"source job #{prior.id}" in (job.notes or ""), (
            "the stamp names the SOURCE job"
        )
        assert URL_OLD in (job.notes or "") and URL_NEW in (job.notes or ""), (
            "the stamp carries both listings"
        )
        assert "falls back to a full build" in (job.notes or ""), (
            "the fallback disclosure is part of the stamp"
        )
        # artifact keys EXACTLY the v2 §2.6 set
        ws_decision = json.loads(
            (tmp_path / "workspace" / SLUG / "reuse_decision.json").read_text()
        )
        assert set(ws_decision.keys()) == {
            "decision", "source_job_id", "source_job_owner", "prior_listing",
            "new_listing", "evidence", "stage", "outcome",
        }
        assert ws_decision["decision"] == "reuse_baseline"
        assert ws_decision["stage"] == "baseline"
        assert ws_decision["outcome"] == "baseline_started"

    def test_no_triage_lane_write(self, tmp_path):
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        owner, submitter = _users()
        _site(status="complete")
        _prior_job(owner=owner)
        job = _current_job(submitter=submitter)
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            check_tracker(_state(job.pk))
        job.refresh_from_db()
        assert (job.triage_lane or "") == "", "the reuse lane is NOT a triage lane"

    def test_refusal_writes_no_decision_artifact(self, tmp_path, fm_captures):
        """A refusal is NOT a reuse: no artifact churn on full runs (§2.c)."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        owner, submitter = _users()
        _site(status="complete")
        _prior_job(owner=owner)
        job = _current_job(submitter=submitter)
        # archive report FAILs at graph time → refuse
        _plant_archive_report(
            tmp_path, {"overall_assessment": "FAIL", "confidence_score": 0.9}
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state(job.pk))
        assert cmd.update["reuse_listing"] is None
        assert not (tmp_path / "workspace" / SLUG / "reuse_decision.json").exists()
        fm_key = f"scrapers/{SLUG}/analysis/reuse_decision.json"
        assert fm_key not in fm_captures

    def test_esc_and_lane_map_literals_untouched(self):
        """[D13] The triage escalation map and the lane map are untouched by
        this wave — the escalated lane-3 job is triage-stamped and therefore
        reuse-ineligible by construction (R9 disposition: NO CHANGE)."""
        tasks_src = open(TASKS_PY, encoding="utf-8").read()
        triage_src = open(TRIAGE_PY, encoding="utf-8").read()
        assert "_LANE_MAP" in triage_src
        # the lane map's three keys survive verbatim
        for lane in ("2_reextract", "3_patch", "4_selective", "5_full"):
            assert lane in triage_src, (
                f"_LANE_MAP must keep its '{lane}' lane — the reuse lane adds "
                "no lanes and removes none"
            )
        assert "_maybe_escalate_lane" in tasks_src
        # the escalation still dispatches with rescrape=True (the triage path,
        # not the reuse lane)
        assert 'dispatch_scrape_job(new.id, rescrape=True)' in tasks_src

    def test_identity_jobs_write_nothing(self, tmp_path, fm_captures):
        """The identity arm writes NONE of the reuse artifacts (e2e row 14):
        no stamp, no artifact, no [LISTING-REUSE] rows."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings
        from scraper.models import SessionLog

        owner, submitter = _users()
        _site(status="complete")
        _prior_job(owner=owner, url=URL_OLD, search_criteria=URL_OLD)
        job = _current_job(
            submitter=submitter,
            url=URL_OLD,
            search_criteria=URL_OLD,
        )
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        st = _state(job.pk, url=URL_OLD, search_criteria=URL_OLD)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(st)
        assert cmd.update["reuse_listing"] is None
        assert cmd.update["skip_code_generation"] is True
        assert not (tmp_path / "workspace" / SLUG / "reuse_decision.json").exists()
        rows = list(
            SessionLog.objects.filter(job_id=job.pk).values_list("content", flat=True)
        )
        assert not any("[LISTING-REUSE]" in c for c in rows)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
