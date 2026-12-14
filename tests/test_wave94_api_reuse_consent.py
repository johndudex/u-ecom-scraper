"""[wave-94 consent] Partner API consent contract — POST /api/v1/jobs.

Covers plan_impl_consent.md §3 tests 26 / 30(api half) / 31:

- 26  eligible + flag ABSENT → 422 ``reuse_consent_required`` BEFORE row
      creation (recon R8: the wave-55 gate sat inside the on_commit dispatch
      callback, after the row existed — that position can never 422
      honestly); strict-parse non-bool → 422 validation_failed; true/false →
      the tri-state stored + the Authorization formula at dispatch.
- 30  consent x TOCTOU lapse — the demand passes on the prompt round, the
      eligibility lapses on the consuming round: no 422 on a payload that
      carries a choice, consent stored as provenance, honest full build.
- 31  docs/spec parity — sync_api.yaml + async_api.yaml + the partner guide
      must document the flag and the code (test_api_docs_views.py idiom).

Run: docker compose exec -T django bash -c 'cd /app && python -m pytest tests/test_wave94_api_reuse_consent.py -q'
"""
from __future__ import annotations

import json
import os
import sys
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from model_bakery import baker  # noqa: E402
from scraper import models  # noqa: E402

rf = RequestFactory()

URL = "https://consent-api.example.com/catalogue/some-item"
PRIOR_LISTING = "https://consent-api.example.com/collections/prior"
NEW_LISTING = "https://consent-api.example.com/collections/new"
SLUG = "consent-api-example-com"

_EVIDENCE = "passing test report"


@pytest.fixture
def partner(db):
    u = User.objects.create_user(username="_t_w94_consent", password="x")
    raw = "pk_test_" + os.urandom(16).hex()
    key = models.ApiKey.objects.create(
        user=u, prefix=raw[:8], key_hash=models.ApiKey.hash_key(raw)
    )
    return u, raw, key


def _req(raw, body):
    return rf.post(
        "/api/v1/jobs", data=json.dumps(body), content_type="application/json",
        HTTP_X_API_KEY=raw,
    )


def _patch_fm(stack) -> None:
    """Point BOTH ``src.artifacts`` binding sites at a stub (the
    test_api_create_persist.py::_patch_fm idiom — bpo-30024 means either
    binding can win)."""
    from types import ModuleType

    import src

    fake = ModuleType("src.artifacts")
    fake.scrapers_key = lambda slug, *parts: "/".join(["scrapers", slug, *parts])
    fake.write_json = MagicMock()
    stack.enter_context(patch.dict(sys.modules, {"src.artifacts": fake}))
    stack.enter_context(patch.object(src, "artifacts", fake, create=True))


def _site(**kw) -> models.Site:
    kw.setdefault("url", URL)
    kw.setdefault("slug", SLUG)
    kw.setdefault("status", "complete")
    return baker.make(models.Site, **kw)


def _prior(**kw) -> models.ScrapeJob:
    kw.setdefault("url", URL)
    kw.setdefault("status", models.ScrapeJob.STATUS_COMPLETED)
    kw.setdefault("input_mode", "list_page")
    kw.setdefault("search_criteria", PRIOR_LISTING)
    kw.setdefault("target_fields", ["title"])
    return baker.make(models.ScrapeJob, **kw)


def _post(raw, body_overrides=None, eligible=(True, _EVIDENCE), patch_helper=True):
    """POST /api/v1/jobs with the drift helper patched; on_commit fires
    inline (the wave-55 idiom) so the test reads what got published."""
    body = {
        "url": URL,
        "input_mode": "list_page",
        "listing_urls": [NEW_LISTING],
        "target_fields": ["title"],
        "force": True,
    }
    body.update(body_overrides or {})
    request = _req(raw, body)
    dispatch = MagicMock()
    with ExitStack() as st:
        _patch_fm(st)
        st.enter_context(patch("scraper.tasks.run_scrape_task", dispatch))
        st.enter_context(
            patch("django.db.transaction.on_commit", side_effect=lambda fn: fn())
        )
        cm = (
            patch(
                "scraper.api.writers._partner_reuse_eligible",
                return_value=eligible,
            )
            if patch_helper
            else ExitStack()
        )
        with cm:
            from scraper.api.writers import create_job

            response = create_job(request)
    return response, dispatch


# ─── 26: the API consent contract ────────────────────────────────────────────


class TestApiReuseConsent:
    @pytest.mark.django_db
    def test_26a_eligible_absent_flag_422_before_row(self, partner):
        """[26a] eligible + flag absent → 422 reuse_consent_required, NO row,
        NO outbox event (recon R8: the gate moved ABOVE the create)."""
        u, raw, _key = partner
        _site()
        prior = _prior()

        response, dispatch = _post(raw)

        assert response.status_code == 422, response.content
        body = json.loads(response.content)
        assert body["code"] == "reuse_consent_required"
        assert "re_use_scraper_if_exists" in body["message"]
        details = body["details"]
        assert details["flag"] == "re_use_scraper_if_exists"
        assert details["prior_job"]["job_id"] == prior.id
        assert details["evidence"] == _EVIDENCE
        assert models.ScrapeJob.objects.count() == 1  # the prior fixture only
        assert not models.ScrapeJob.objects.filter(
            search_criteria=NEW_LISTING
        ).exists()
        assert not models.EventOutbox.objects.filter(event_type="job.created").exists()
        dispatch.apply_async.assert_not_called()

    @pytest.mark.django_db
    def test_26a2_identity_eligible_also_prompts(self, partner):
        """[26a corollary, Resolution A] an IDENTICAL-config re-post prompts
        too — with the identity wording (NO baseline-fallback clause)."""
        u, raw, _key = partner
        _site()
        _prior(input_mode="list_page", search_criteria=NEW_LISTING)

        response, _dispatch = _post(
            raw,
            body_overrides={"listing_urls": [NEW_LISTING]},
            eligible=(True, "identical configuration"),
        )

        assert response.status_code == 422
        body = json.loads(response.content)
        assert body["code"] == "reuse_consent_required"
        assert body["details"]["evidence"] == "identical configuration"
        assert "falls back to a full build" not in body["message"]

    @pytest.mark.django_db
    def test_26b_non_bool_flag_is_422_validation_failed(self, partner):
        """[26b] strict parse (partner contract): wrong shapes are 422s,
        never silent drops."""
        u, raw, _key = partner
        _site()
        _prior()

        for bad in ("yes", "false", 1):
            response, _dispatch = _post(
                raw,
                body_overrides={"re_use_scraper_if_exists": bad},
                eligible=(True, _EVIDENCE),
            )
            assert response.status_code == 422, (bad, response.content)
            body = json.loads(response.content)
            assert body["code"] == "validation_failed"
            assert body["details"]["flag"] == "re_use_scraper_if_exists"

    @pytest.mark.django_db
    def test_26c_true_consents_and_reuses(self, partner):
        """[26c] true → 202; row consent True; dispatch rescrape True."""
        u, raw, _key = partner
        _site()
        _prior()

        response, dispatch = _post(
            raw, body_overrides={"re_use_scraper_if_exists": True}
        )

        assert response.status_code == 202, response.content
        row = models.ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is True
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    @pytest.mark.django_db
    def test_26d_false_builds_fresh(self, partner):
        """[26d] false → 202; row consent False; dispatch rescrape False."""
        u, raw, _key = partner
        _site()
        _prior()

        response, dispatch = _post(
            raw, body_overrides={"re_use_scraper_if_exists": False}
        )

        assert response.status_code == 202, response.content
        row = models.ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is False
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_26e_non_eligible_absent_flag_normal_create(self, partner):
        """[26e] regression PIN (passes pre-change): non-eligible + absent →
        202, no consent demanded, rescrape False (risk-3: existing partner
        clients not sending the flag on non-eligible sites stay 2xx)."""
        u, raw, _key = partner
        _site()
        _prior()

        response, dispatch = _post(raw, eligible=(False, "no passing generation"))

        assert response.status_code == 202, response.content
        row = models.ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is None
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_26f_no_site_row_never_422s(self, partner):
        """[26e corollary] no Site row → site_not_complete → never eligible:
        today's byte-identical create even with no flag."""
        u, raw, _key = partner
        _prior()

        response, dispatch = _post(raw, patch_helper=False)

        assert response.status_code == 202, response.content
        row = models.ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is None
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_30_toctou_lapse_between_demand_and_consuming_post(self, partner):
        """[30-api] demand round eligible → 422; consuming round lapses → the
        choice is recorded as provenance and the run is an honest full build;
        NO 422 on a payload that carries a choice."""
        u, raw, _key = partner
        _site()
        _prior()
        helper = MagicMock(
            side_effect=[
                (True, _EVIDENCE),
                (False, "no passing generation"),
            ]
        )

        body1 = {
            "url": URL,
            "input_mode": "list_page",
            "listing_urls": [NEW_LISTING],
            "target_fields": ["title"],
            "force": True,
        }
        body2 = dict(body1, re_use_scraper_if_exists=True)
        dispatch = MagicMock()
        with ExitStack() as st:
            _patch_fm(st)
            st.enter_context(patch("scraper.tasks.run_scrape_task", dispatch))
            st.enter_context(
                patch(
                    "django.db.transaction.on_commit",
                    side_effect=lambda fn: fn(),
                )
            )
            st.enter_context(
                patch(
                    "scraper.api.writers._partner_reuse_eligible", helper
                )
            )
            from scraper.api.writers import create_job

            r1 = create_job(_req(raw, body1))
            assert r1.status_code == 422
            assert json.loads(r1.content)["code"] == "reuse_consent_required"

            r2 = create_job(_req(raw, body2))

        assert r2.status_code == 202, r2.content
        row = models.ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is True  # provenance, not authorization
        # the dispatch closed over the LAPSED eligibility → full build
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {
            "rescrape": False
        }


# ─── 31: docs/spec parity ────────────────────────────────────────────────────


def _iter_example_values(content):
    if "example" in content:
        yield content["example"]
    for ex in (content.get("examples") or {}).values():
        yield ex.get("value", ex)


class TestSpecParity:
    """[31] the 422/flag contract must be IN the specs + the partner guide,
    not folklore (test_api_docs_views.py idiom)."""

    def test_create_job_request_has_the_flag(self):
        import yaml

        sync = yaml.safe_load(
            open(os.path.join(ROOT, "docs/specs/sync_api.yaml"), encoding="utf-8")
        )
        props = sync["components"]["schemas"]["CreateJobRequest"]["properties"]
        assert "re_use_scraper_if_exists" in props, "CreateJobRequest flag missing"
        assert props["re_use_scraper_if_exists"]["type"] == "boolean"

    def test_post_jobs_422_documents_reuse_consent_required(self):
        import yaml

        sync = yaml.safe_load(
            open(os.path.join(ROOT, "docs/specs/sync_api.yaml"), encoding="utf-8")
        )
        r422 = sync["paths"]["/api/v1/jobs"]["post"]["responses"]["422"]
        assert "reuse_consent_required" in r422["description"]
        # the ONE gate-ordering sentence [R17 minor 7]
        assert "reuse_consent_required" in r422["description"]
        desc = r422["description"]
        for gate in (
            "duplicate_running_job",
            "site_already_processed",
            "admission_parked",
        ):
            assert gate in desc, gate
        content = r422["content"]["application/json"]
        ex = [
            e
            for e in _iter_example_values(content)
            if e.get("code") == "reuse_consent_required"
        ]
        assert ex, "a reuse_consent_required example is missing"
        assert ex[0]["details"]["flag"] == "re_use_scraper_if_exists"
        assert "prior_job" in ex[0]["details"]
        assert ex[0]["details"].get("evidence")

    def test_error_code_registry_includes_reuse_consent_required(self):
        import yaml

        sync = yaml.safe_load(
            open(os.path.join(ROOT, "docs/specs/sync_api.yaml"), encoding="utf-8")
        )
        code_desc = sync["components"]["schemas"]["Error"]["properties"]["code"][
            "description"
        ]
        assert "reuse_consent_required" in code_desc

    def test_async_refused_create_emits_no_event_names_422(self):
        import yaml

        asyncs = yaml.safe_load(
            open(os.path.join(ROOT, "docs/specs/async_api.yaml"), encoding="utf-8")
        )
        desc = asyncs["components"]["schemas"]["JobCreatedData"]["description"]
        assert "reuse_consent_required" in desc
        assert "no event" in desc

    def test_partner_guide_documents_flag_and_code(self):
        guide = open(
            os.path.join(ROOT, "docs/extractor-builder-api-guide.md"),
            encoding="utf-8",
        ).read()
        assert "re_use_scraper_if_exists" in guide, "POST /jobs row must name the flag"
        assert "reuse_consent_required" in guide, "4xx code list must include the code"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
