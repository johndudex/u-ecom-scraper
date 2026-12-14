"""[wave-94] Same-site listing-reuse lane — eligibility helper + drift-arm
refusals (plan_impl_reuse.md §3 tests 2/3/4/5/6/16/17/18/22; §1.1a-c).

The DRIFT arm (listing_reuse_eligible) is the NEW comparison: same site, a
NEW URL-shaped listing, fields/page_type unchanged vs the prior completed
job, evidence of a passing generation. Identity resubmissions are the
SEPARATE wave-55 comparator (config_unchanged_since_prior, untouched) —
Resolution A ORs the two at the create surfaces.

Consent-dependent halves (tasks._reuse_eligible OR-arm, partner helper,
intake wrapper) are Lane 2's — those tests skip until the consent lane's
surfaces exist (model column + the OR'd _reuse_eligible).

Run: docker compose exec -T django bash -c 'cd /app && python -m pytest tests/test_wave94_reuse_lane.py -q'
"""
from __future__ import annotations

import inspect
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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


CHECK_TRACKER_PY = os.path.join(
    ROOT, "webapp", "agents", "nodes", "check_tracker.py"
)

SITE_URL = "https://reuse-lane.example"
URL_OLD = "https://reuse-lane.example/collections/old-listing"
URL_NEW = "https://reuse-lane.example/collections/new-listing"
SLUG = "reuse-lane-example"

PASS_REPORT = {"overall_assessment": "PASS", "confidence_score": 0.97}
FAIL_REPORT = {"overall_assessment": "FAIL", "confidence_score": 0.90}


def _mute_resume_log(monkeypatch):
    import agents.graph as _graph

    monkeypatch.setattr(_graph, "_log_event_row", lambda *a, **k: None)
    try:
        import webapp.agents.graph as _graph_wa

        monkeypatch.setattr(_graph_wa, "_log_event_row", lambda *a, **k: None)
    except ImportError:
        pass


def _consent_lane_ready() -> bool:
    """True once Lane 2's consent surfaces exist: the model column AND the
    OR'd tasks._reuse_eligible (consent plan §1.9a)."""
    try:
        from scraper.models import ScrapeJob

        if not any(f.name == "reuse_consent" for f in ScrapeJob._meta.fields):
            return False
        import scraper.tasks as _tasks

        return "listing_reuse_eligible" in inspect.getsource(_tasks._reuse_eligible)
    except Exception:
        return False


_consent_needed = pytest.mark.skipif(
    not _consent_lane_ready(),
    reason="CONSENT-LANE dependent: Lane 2 owns tasks._reuse_eligible / "
    "_partner_reuse_eligible / _intake_reuse_eligible (§6 Phase B)",
)


def _site(status="complete", **kw):
    from scraper import models

    defaults = {
        "url": SITE_URL,
        "name": SLUG,
        "slug": SLUG,
        "status": status,
        "has_scraper": False,
    }
    defaults.update(kw)
    return models.Site.objects.create(**defaults)


def _prior_job(url=URL_OLD, search_criteria=URL_OLD, **kw):
    """The source generation: a COMPLETED prior run on this site."""
    from scraper import models

    defaults = {
        "url": url,
        "status": models.ScrapeJob.STATUS_COMPLETED,
        "input_mode": "list_page",
        "search_criteria": search_criteria,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "product_count": 100,
    }
    defaults.update(kw)
    return models.ScrapeJob.objects.create(**defaults)


def _plant_archive_report(tmp_path, report, slug=SLUG):
    arch = tmp_path / "scrapers" / slug / "analysis"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


def _plant_workspace_report(tmp_path, report, slug=SLUG):
    ws = tmp_path / "workspace" / slug
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


def _state(**extra):
    """The drift shape: consented list_page job against the NEW listing."""
    base = {
        "job_id": 4411,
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


def _eligible(url=URL_NEW, input_mode="list_page", search_criteria=URL_NEW,
              target_fields=None, page_type="product", site=None):
    from agents.nodes.check_tracker import listing_reuse_eligible

    return listing_reuse_eligible(
        url,
        input_mode,
        search_criteria,
        target_fields if target_fields is not None else ["title", "price"],
        page_type,
        site,
    )


# ─────────────── Test 2: no passing generation → honest full run ────────────


class TestNoPassingGeneration:
    def test_helper_refuses_without_evidence(self, tmp_path):
        """No archive report PASS, no workspace PASS, no promoted scraper →
        refused with the machine vocabulary reason (prod-2647 class)."""
        site = _site(status="complete")
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("PROJECT_ROOT", str(tmp_path))
            from django.test.utils import override_settings

            with override_settings(PROJECT_ROOT=str(tmp_path)):
                ok, reason = _eligible(site=site)
        assert ok is False
        assert reason == "no_passing_generation"

    def test_check_tracker_drift_shape_falls_open_to_full_run(
        self, tmp_path, monkeypatch
    ):
        """Consented + drifted + NO passing generation → the drift arm
        refuses and the run is an honest FULL run: all flags False/absent
        and NO reuse stamp (update carries reuse_listing=None)."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="complete")
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.goto == "setup_workspace"
        assert cmd.update.get("skip_code_generation") is False
        assert cmd.update.get("skip_product_analysis") is False
        assert cmd.update.get("skip_site_analysis") is False
        # [wave-94] the single-writer rule: a refusal clears the stamp —
        # the key must EXIST and be None (declared-key write, inert for
        # every == "baseline" gate).
        assert "reuse_listing" in cmd.update
        assert cmd.update["reuse_listing"] is None


# ─────────────── Test 3: field change refused ───────────────────────────────


class TestFieldChangeRefused:
    def test_helper_refuses_field_superset(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(target_fields=["title", "price", "brand"], site=site)
        assert ok is False
        assert reason == "fields_changed"

    def test_graph_arm_refuses_and_falls_to_diff(self, tmp_path, monkeypatch):
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        # fields differ → the diff path itself computes nav_changed=True
        # (criteria differs) → honest partial rebuild, no stamp.
        st = _state(target_fields=["title", "price", "brand"])
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(st)
        assert cmd.update.get("skip_site_analysis") is True
        assert cmd.update.get("skip_product_analysis") is False
        assert cmd.update["reuse_listing"] is None

    @_consent_needed
    def test_tasks_reuse_eligible_refuses_field_change(self, tmp_path):
        """[consent plan §1.9a] the OR'd re-dispatch gate refuses a changed
        field contract (drift leg refuses; identity leg refuses too)."""
        from django.test.utils import override_settings

        from scraper.tasks import _reuse_eligible

        _site(status="complete")
        prior = _prior_job()
        job = _prior_job(
            url=URL_NEW,
            search_criteria=URL_NEW,
            target_fields=["title", "price", "brand"],
            status="pending",
        )
        job.refresh_from_db()
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            assert _reuse_eligible(job) is False
        assert prior.pk  # keeps the row alive for the assertion block

    @_consent_needed
    def test_partner_helper_refuses_field_change(self, tmp_path):
        """[consent plan §1.4b] the partner OR-arm refuses (tuple shape)."""
        from django.test.utils import override_settings

        from scraper.api.writers import _partner_reuse_eligible

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            res = _partner_reuse_eligible(
                URL_NEW, "list_page", URL_NEW, ["title", "price", "brand"],
                "product", site,
            )
        eligible, evidence = res
        assert eligible is False


# ─────────────── Test 15: partner-API parity (M1) ───────────────────────────


class TestPartnerParity:
    @_consent_needed
    def test_partner_eligible_drift_shape_returns_evidence(self, tmp_path):
        """[M1] The partner OR-arm's drift leg returns (True, evidence) with
        the SEAM v2 #9 evidence string."""
        from django.test.utils import override_settings

        from scraper.api.writers import _partner_reuse_eligible

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            eligible, evidence = _partner_reuse_eligible(
                URL_NEW, "list_page", URL_NEW, ["title", "price"],
                "product", site,
            )
        assert eligible is True
        assert evidence in ("passing test report", "promoted scraper")

    @_consent_needed
    def test_partner_identity_shape_returns_identical_configuration(self, tmp_path):
        """[M1/Resolution A] An identity shape (identical config resubmission)
        returns the "identical configuration" evidence string."""
        from django.test.utils import override_settings

        from scraper.api.writers import _partner_reuse_eligible

        site = _site(status="complete")
        _prior_job()
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            eligible, evidence = _partner_reuse_eligible(
                URL_OLD, "list_page", URL_OLD, ["title", "price"],
                "product", site,
            )
        assert eligible is True
        assert evidence == "identical configuration"

    @_consent_needed
    def test_partner_gate_errored_fail_open(self, tmp_path, monkeypatch):
        """[M1] Error fail-open preserved: the gate errored → (False, 'gate
        errored') — a broken reuse gate costs pipeline time, never a job."""
        from django.test.utils import override_settings

        import scraper.api.writers as writers_mod

        def boom(*a, **k):
            raise RuntimeError("db gone")

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            # monkeypatch the drift comparator import inside the helper's module
            import agents.nodes.check_tracker as ct

            monkeypatch.setattr(ct, "listing_reuse_eligible", boom)
            eligible, evidence = writers_mod._partner_reuse_eligible(
                URL_NEW, "list_page", URL_NEW, ["title", "price"],
                "product", site,
            )
        assert eligible is False
        assert evidence == "gate errored"


# ─────────────── Test 4: page-type change refused ───────────────────────────


class TestPageTypeChangeRefused:
    def test_helper_refuses_page_type_change(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(page_type="jobs", site=site)
        assert ok is False
        assert reason == "page_type_changed"

    def test_identity_comparator_still_ignores_page_type(self, tmp_path):
        """[D12/F-1] The wave-55 identity comparator is NOT extended: it
        stays raw-4-field and keeps ignoring page_type (byte-compat)."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import config_unchanged_since_prior

        site = _site(status="complete")
        _prior_job()
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            unchanged = config_unchanged_since_prior(
                URL_OLD, "list_page", URL_OLD, ["title", "price"]
            )
        assert unchanged is True, (
            "config_unchanged_since_prior must keep its wave-55 behavior — "
            "page_type is NOT part of the identity comparison (Resolution A "
            "keeps the identity arm byte-identical)"
        )


# ─────────────── Test 5: archived site refused ──────────────────────────────


class TestArchivedSiteRefused:
    def test_helper_refuses_archived_site(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete", archived_at="2026-12-01T00:00:00Z")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(site=site)
        assert ok is False
        assert reason == "site_archived"


# ─────────────── Tests 6/22: in-progress site + re-drive ────────────────────


class TestInProgressSiteRefused:
    def test_drift_arm_refuses_site_not_complete(self, tmp_path):
        """The arm re-derives condition 2 itself: an in_progress site (sibling
        live workspace, watchdog re-drive) refuses — sibling-live workspaces
        must not be reused over (§2.b, the SAFE direction)."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import _listing_drift_reuse_arm

        site = _site(status="in_progress")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason, meta = _listing_drift_reuse_arm(_state(), URL_NEW, site)
        assert ok is False
        assert reason == "site_not_complete"
        assert meta is None

    def test_re_drive_shape_takes_nav_changed_diff_path(self, tmp_path, monkeypatch):
        """[D11] Watchdog re-drive: rescrape=True + site in_progress → honest
        full-ish build — NO reuse stamp, nav-changed diff path (T,F,F,True)."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="in_progress")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update.get("skip_site_analysis") is True
        assert cmd.update.get("skip_product_analysis") is False
        assert cmd.update.get("skip_code_generation") is False
        assert cmd.update.get("nav_changed") is True
        assert cmd.update["reuse_listing"] is None

    def test_reuse_eligible_parity_refuses_in_progress_site(self):
        """[D11 parity] The re-dispatch gate re-derives the same refusal —
        an in_progress site is never reuse-eligible at dispatch either
        (consent-INDEPENDENT: the identity-only gate refuses it today, and
        the consent lane's OR'd rework refuses it too)."""
        from scraper.models import ScrapeJob
        from scraper.tasks import _reuse_eligible

        site = _site(status="in_progress")
        _prior_job()
        job = ScrapeJob.objects.create(
            url=URL_NEW,
            status=ScrapeJob.STATUS_PENDING,
            input_mode="list_page",
            search_criteria=URL_NEW,
            target_fields=["title", "price"],
        )
        assert _reuse_eligible(job) is False
        assert site.status == "in_progress"


# ─────────────── Test 16: TOCTOU — archive report FAIL at graph time ────────


class TestArchiveReportToctou:
    def test_arm_refuses_archive_report_not_passing(self, tmp_path):
        """[D5/M5-b] The graph arm's evidence tier is the artifact
        setup_workspace actually restores — the FM archive copy. has_scraper
        alone (a promotion from a DIFFERENT generation) is NOT enough."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import (
            _listing_drift_reuse_arm,
            _passing_generation_tier,
        )

        site = _site(status="complete", has_scraper=True)
        _prior_job()
        _plant_archive_report(tmp_path, FAIL_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            # helper level: has_scraper is a tier (create surfaces may prompt)
            tier = _passing_generation_tier(SLUG, str(tmp_path), site=site)
            assert tier == "promoted scraper"
            ok, reason = _eligible(site=site)
            assert ok is True
            assert reason == "promoted scraper"
            # graph arm level: the ARCHIVE report FAILs → refuse.
            ok2, reason2, meta2 = _listing_drift_reuse_arm(_state(), URL_NEW, site)
        assert ok2 is False
        assert reason2 == "archive_report_not_passing"
        assert meta2 is None

    def test_check_tracker_toctou_falls_open_no_stamp(self, tmp_path, monkeypatch):
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="complete", has_scraper=True)
        _prior_job()
        _plant_archive_report(tmp_path, FAIL_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.update["reuse_listing"] is None
        # nav-changed diff path (the drift shape, refused): honest rebuild.
        assert cmd.update.get("nav_changed") is True


# ─────────────── Test 17: raw-vs-resolved parity (M6) ───────────────────────


class TestRawVsResolvedParity:
    def test_resolved_differs_raw_equal_stays_eligible(self, tmp_path, monkeypatch):
        """[M6] The reuse gate judges RAW-vs-RAW only: a resolved_fields
        difference (alias-table evolution) must not invalidate the reuse."""
        from django.test.utils import override_settings

        import agents.nodes.check_tracker as ct

        site = _site(status="complete")
        _prior_job(
            field_mapping={"resolved_fields": ["title", "price", "legacy_alias"]}
        )
        _plant_archive_report(tmp_path, PASS_REPORT)
        calls = []
        monkeypatch.setattr(
            ct, "_fields_changed", lambda *a, **k: calls.append(1) or False
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(site=site)
        assert ok is True
        assert reason == "passing test report"
        assert calls == [], (
            "_fields_changed (resolved-vs-resolved) must NOT be consulted "
            "by the reuse gate"
        )

    def test_raw_differs_refused_even_if_resolved_equal(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete")
        _prior_job(
            target_fields=["title", "price", "brand"],
            field_mapping={"resolved_fields": ["title", "price"]},
        )
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(site=site)
        assert ok is False
        assert reason == "fields_changed"


# ─────────────── Test 18: URL-shape refusal (D14) ───────────────────────────


class TestUrlShapeRefused:
    def test_empty_criteria_refused(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(search_criteria="", site=site)
        assert ok is False
        assert reason == "criteria_not_url_shaped"

    def test_non_url_criteria_refused(self, tmp_path):
        from django.test.utils import override_settings

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason = _eligible(search_criteria="kitchen chairs under 50", site=site)
        assert ok is False
        assert reason == "criteria_not_url_shaped"

    def test_graph_arm_refuses_non_url_criteria(self, tmp_path):
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import _listing_drift_reuse_arm

        site = _site(status="complete")
        _prior_job()
        _plant_archive_report(tmp_path, PASS_REPORT)
        st = _state(search_criteria="kitchen chairs under 50")
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            ok, reason, meta = _listing_drift_reuse_arm(st, URL_NEW, site)
        assert ok is False
        assert reason == "criteria_not_url_shaped"


# ─────────────── Identity arm must stay byte-identical (test 12 graph half) ─


class TestIdentityArmByteCompat:
    def test_identical_criteria_refused_not_drifted(self, tmp_path, monkeypatch):
        """[Resolution A / test 12] An IDENTICAL-config resubmission is the
        IDENTITY arm's business: the drift arm refuses `not_drifted` and the
        body must land on the EXISTING config-diff path with NO stamp."""
        from django.test.utils import override_settings

        from agents.nodes.check_tracker import check_tracker

        _mute_resume_log(monkeypatch)
        _site(status="complete")
        _prior_job(url=URL_OLD, search_criteria=URL_OLD)
        _plant_archive_report(tmp_path, PASS_REPORT)
        # identical resubmission of the OLD listing: identity-eligible shape
        st = _state(url=URL_OLD, search_criteria=URL_OLD)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(st)
        # identity + consent=True → EXISTING config-diff arm: (T,T,T,False)
        assert cmd.update.get("skip_site_analysis") is True
        assert cmd.update.get("skip_product_analysis") is True
        assert cmd.update.get("skip_code_generation") is True
        assert cmd.update.get("nav_changed") is False
        assert cmd.update["reuse_listing"] is None, (
            "the identity case rides the wave-55 selective path — NO "
            "reuse_listing stamp (Resolution A)"
        )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
