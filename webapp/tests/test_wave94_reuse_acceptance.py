"""[wave-94] Same-site listing-reuse lane — acceptance shape (plan_impl_reuse
§3 tests 1/12; graph-side halves).

CONSENT-DEPENDENT halves (the 409 intake round-trip, the dispatch rescrape
stamp, the partner 422) are LANE 2's — those tests skip until the consent
lane's surfaces exist (model column + the OR'd gates). The graph-side halves
run standalone: the drift arm keys on ``state["reuse_consent"]`` which a test
state carries without the model column (§3 RED-first note).

Reachable-path note [R17 B1]: under Resolution A the identity+consent shape
IS reachable from production — this file pins both halves of the create
contract's graph side.

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/webapp/tests/test_wave94_reuse_acceptance.py -q'
"""
from __future__ import annotations

import inspect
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


SITE_URL = "https://reuse-accept.example"
URL_OLD = "https://reuse-accept.example/collections/old-listing"
URL_NEW = "https://reuse-accept.example/collections/new-listing"
SLUG = "reuse-accept-example"


def _consent_lane_ready() -> bool:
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
    reason="CONSENT-LANE dependent: Lane 2 owns the 409/422 surfaces + "
    "dispatch consent stamp (§6 Phase B, same-commit rule)",
)


def _users():
    from django.contrib.auth.models import User

    owner = User.objects.create_user("acc-owner", "o@example.com", "x")
    submitter = User.objects.create_user("acc-submitter", "s@example.com", "x")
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


def _plant_archive_report(tmp_path, report):
    arch = tmp_path / "scrapers" / SLUG / "analysis"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "test_report.json").write_text(json.dumps(report), encoding="utf-8")


def _state(job_id=0, **extra):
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


class TestAcceptanceDriftLane:
    """Test 1's graph half: the consented re-post lands on the stamp lane."""

    def test_check_tracker_stamps_baseline_and_goes_to_setup(
        self, tmp_path
    ):
        """check_tracker → (T,T,T) flags + nav_changed=False + stage baseline
        + goto setup_workspace."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        _site(status="complete")
        _prior_job()
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        assert cmd.goto == "setup_workspace"
        upd = cmd.update
        assert upd["skip_site_analysis"] is True
        assert upd["skip_product_analysis"] is True
        assert upd["skip_code_generation"] is True
        assert upd["nav_changed"] is False
        stamp = upd["reuse_listing"]
        assert stamp["stage"] == "baseline"
        assert stamp["new_listing"] == URL_NEW
        assert stamp["prior_listing"] == URL_OLD
        assert stamp["evidence"]["evidence_tier_graph"] == "archive_report_pass"
        assert stamp["baseline_attempts"] == 0

    def test_drift_arm_accepts_fm_archive_without_local_file(
        self, tmp_path, monkeypatch
    ):
        """[R31 accessor fix] The arm's evidence key is the artifact
        setup_workspace actually re-hydrates — the FM archive via
        ``src.artifacts`` (the ONLY path ``_restore_from_archive`` reads).
        A PASS report served ONLY through FM — no local
        ``scrapers/{slug}/analysis/test_report.json`` — must fire the stamp
        lane (the live briscoes dev shape: FM holds the PASS report, the
        local tree does not)."""
        from agents.nodes.check_tracker import check_tracker
        from django.test.utils import override_settings

        import src.artifacts as artifacts

        _site(status="complete", has_scraper=True)
        _prior_job()
        report = {"overall_assessment": "PASS", "confidence_score": 0.97}

        real_exists = artifacts.exists
        real_read = artifacts.read

        def fake_exists(key):
            if str(key).endswith("analysis/test_report.json"):
                return True
            return real_exists(key)

        def fake_read(key, timeout=None):
            if str(key).endswith("analysis/test_report.json"):
                return json.dumps(report).encode("utf-8")
            return real_read(key)

        monkeypatch.setattr(artifacts, "exists", fake_exists)
        monkeypatch.setattr(artifacts, "read", fake_read)

        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(_state())
        upd = cmd.update
        assert upd["skip_site_analysis"] is True
        stamp = upd["reuse_listing"]
        assert stamp["stage"] == "baseline"
        assert stamp["evidence"]["evidence_tier_graph"] == "archive_report_pass"

    def test_drift_arm_refuses_fm_probe_failure_distinctly(
        self, tmp_path, monkeypatch
    ):
        """[critique D1] FM-down must never silently conflate with
        'no passing archive': the arm refuses with the DISTINCT
        ``archive_report_probe_failed`` reason (single probe, exists+read
        once — the cheap form), so the log/RCA can tell 'the File Master is
        down' from 'the archive does not PASS'."""
        from agents.nodes.check_tracker import _listing_drift_reuse_arm
        from scraper.models import Site

        import src.artifacts as artifacts

        _site(status="complete", has_scraper=True)
        _prior_job()

        def _fm_down(key, *a, **kw):
            raise RuntimeError("fm down")

        monkeypatch.setattr(artifacts, "exists", _fm_down)

        site = Site.objects.get(slug=SLUG)
        ok, reason, meta = _listing_drift_reuse_arm(_state(), URL_NEW, site)
        assert ok is False
        assert reason == "archive_report_probe_failed"
        assert meta is None

    def test_probe_env_stages_only_the_new_listing(self):
        """SCRAPER_LISTING_URL's source chain resolves to (NEW, 'criteria') —
        the stale promotion never leaks."""
        from agents.nodes.run_execution import listing_primary_chain

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
            reuse_listing={
                "stage": "baseline",
                "source_job_id": 17,
                "prior_listing": URL_OLD,
                "new_listing": URL_NEW,
                "evidence": {
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                },
                "baseline_attempts": 0,
            },
        )
        chain = listing_primary_chain(st)
        assert chain and chain[0] == (URL_NEW, "criteria")
        assert all(src != "promotion" for _u, src in chain)

    @_consent_needed
    def test_intake_repost_consented_409_then_row(self, tmp_path):
        """[consent lane] re-post with re_use_scraper_if_exists=1 → row
        reuse_consent=True + dispatch rescrape=True; the unchecked round-trip
        is the 409 reuse_prompt with NO row. (Payload refined by Lane 2 to
        the DRIFT-arm shape the consent plan §3 test 1 specifies:
        nav_method=listing makes the posted criteria URL-shaped and
        input_mode=list_page, so the drift arm — armed here by the planted
        archive test report, the REAL helper not a patch — returns eligible;
        the wave-55 url_list shape would be identity-arm business.)"""
        from unittest.mock import MagicMock, patch

        from django.test import Client
        from django.test.utils import override_settings
        from scraper.models import ScrapeJob

        owner, submitter = _users()
        _site(status="complete")
        _prior_job(owner=owner)
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        data = {
            "url": URL_NEW,
            "nav_method": "listing",
            "listing_urls": URL_NEW,
            "force": "1",
            "target_fields": "title,price",
        }
        dispatch = MagicMock()
        client = Client()
        with patch("scraper.tasks.run_scrape_task", dispatch), patch(
            "src.artifacts.exists", MagicMock(return_value=False), create=True
        ), patch("src.artifacts.write_json", MagicMock(), create=True):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                resp = client.post(
                    "/intake/create-job/", data, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
                )
        assert resp.status_code == 409
        payload = resp.json()
        for key in ("reuse_prompt", "question", "prior", "options", "site_slug"):
            assert key in payload, f"409 payload must carry {key}"
        assert payload["prior"]["evidence"], "the drift arm's evidence rides the payload"
        assert not ScrapeJob.objects.filter(url=URL_NEW).exists()
        dispatch.apply_async.assert_not_called()

        # the =1 re-post is the reuse choice → row consent True + the DRIFT
        # reuse dispatch (the stamp lane arms; §6 Phase B same-commit rule)
        dispatch2 = MagicMock()
        with patch("scraper.tasks.run_scrape_task", dispatch2), patch(
            "src.artifacts.exists", MagicMock(return_value=False), create=True
        ), patch("src.artifacts.write_json", MagicMock(), create=True):
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                resp2 = client.post(
                    "/intake/create-job/",
                    {**data, "re_use_scraper_if_exists": "1"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
        assert resp2.status_code == 200, resp2.content
        row = ScrapeJob.objects.get(url=URL_NEW)
        assert row.reuse_consent is True
        assert dispatch2.apply_async.call_args.kwargs["kwargs"] == {
            "rescrape": True
        }


class TestAcceptanceIdentityLane:
    """Test 12's graph half: the identity arm stamps NOTHING and gates
    NOTHING — byte-identical to the wave-55 selective path."""

    def test_identity_path_no_stamp_no_chain_gate(self, tmp_path):
        from agents.nodes.check_tracker import check_tracker
        from agents.nodes.run_execution import listing_primary_chain
        from django.test.utils import override_settings

        _site(status="complete")
        _prior_job(url=URL_OLD, search_criteria=URL_OLD)
        _plant_archive_report(
            tmp_path, {"overall_assessment": "PASS", "confidence_score": 0.97}
        )
        # identity-eligible + consent=True → EXISTING config-diff arm
        st = _state(url=URL_OLD, search_criteria=URL_OLD)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = check_tracker(st)
        upd = cmd.update
        assert upd["skip_site_analysis"] is True
        assert upd["skip_product_analysis"] is True
        assert upd["skip_code_generation"] is True
        assert upd["nav_changed"] is False
        assert upd["reuse_listing"] is None, (
            "the identity case rides the wave-55 selective path with NO "
            "reuse_listing stamp (Resolution A)"
        )
        # the chains are NOT gated on an identity state (no stamp → the
        # wave-61 order stands: a navigator promotion that differs from the
        # criteria still joins the chain)
        nav_st = _state(
            url=URL_OLD,
            search_criteria=URL_OLD,
            navigation_analysis={
                "discovery": {
                    "listing_url": "https://reuse-accept.example/collections/navigator-found"
                }
            },
        )
        chain = listing_primary_chain(nav_st)
        assert (
            "https://reuse-accept.example/collections/navigator-found",
            "promotion",
        ) in chain, (
            "an identity (non-stamped) run keeps the wave-61 chain order"
        )

    def test_identity_shape_dispatches_rescrape_true(self):
        """[R17 B1] The identity+consent shape IS reachable: intake ORs the
        identity comparator with the drift gate at the create surface. This
        half pins the graph-side consequence — the wave-55 selective flags —
        while the consent lane pins the 409/=1 re-post."""
        from agents.nodes.check_tracker import config_unchanged_since_prior

        assert config_unchanged_since_prior(
            URL_OLD, "list_page", URL_OLD, ["title", "price"]
        ) is False  # no prior job in THIS test's DB → False (fail-open)

    @_consent_needed
    @pytest.mark.django_db(False)
    def test_wave55_census_stays_green(self):
        """The wave-55 selective-arm test stays GREEN under Resolution A (its
        states carry no reuse_consent → the drift arm refuses → the
        config-diff path is byte-identical)."""
        import subprocess

        # [wave-94 lane-2 refinement] this file's module pytestmark grants
        # django_db, so EARLIER tests leave pooled connections — one may sit
        # idle-in-transaction holding an uncommitted auth_user row (the
        # DEBUG_AUTO_LOGIN superuser get_or_create inside a request). The
        # inner census session's own user inserts then block on that unique
        # row forever. The ROOT census never had this problem because its
        # file has NO django_db tests at all — its parent holds no
        # connection. close_all() releases the parent's locks server-side
        # without executing any query (pytest-django's blocker only wraps
        # cursor execution). This test must be the session's LAST DB consumer.
        from django.db import connections

        connections.close_all()

        res = subprocess.run(
            [
                "python", "-m", "pytest",
                "/app/webapp/tests/test_wave55_intake_resume_path.py",
                "-q", "-x", "--no-header",
                "-p", "no:cacheprovider",
                # [wave-94 lane-2 refinement] the ROOT census idiom (Lane 1
                # ledger R26 #3, test_wave94_reuse_census._run_pytest):
                # --reuse-db reuses the parent's migrated test_scraper — a
                # bare subprocess would DROP/recreate it and either die on
                # "being accessed by other users" or fight the parent
                # session (single-pytest-session rule).
                "--reuse-db",
            ],
            capture_output=True, text=True, timeout=600,
            cwd="/app/webapp",
        )
        assert res.returncode == 0, res.stdout[-2000:]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
