"""[wave-94 consent] Django consent surfaces — the ASK and the STORE.

Covers plan_impl_consent.md §3 tests 24/25/28/29/30/32:

- 24  UI intake 409 ``reuse_prompt`` contract (a-d) + the home-form
      combination matrix (e, R19 #2 / B2-D2 one contract two renderers).
- 25  UI non-eligible pass-through (the flag is ignored-but-recorded).
- 28  consent x fallback — the consent surface never re-asks mid-flight
      (regression PIN, born-side RED not meaningful; plan §3 marks it).
- 29  consent x re-dispatch — the consent-aware ``_reuse_eligible`` at every
      re-dispatch lane (maintenance drain, abandoned sweep, provider park,
      browser park, worker-lost rescue, admission promote) + the two
      disposition pins (29e escalate / 29f auto-scheduler) + the :7552
      pre-graph re-drive parity fix (29d).
- 30  consent x TOCTOU lapse — eligibility lapses between the prompt round
      and the consuming re-post: the demand never fires on a payload that
      carries a choice; the row keeps the consent as provenance; the run is
      an honest full build (rescrape=False).
- 32  state-declaration pin (R17 minor 3): ScrapeState declares BOTH
      ``reuse_consent`` and ``reuse_listing`` exactly once (langgraph strips
      undeclared keys silently — the wave-36 M7 rule).

admin.py:153 note (plan §3 test 29 docstring mandate): the admin re-dispatch
surface calls the SAME ``tasks._reuse_eligible`` helper with no dedicated
test — tests 29a/29b/29g/29h ARE its coverage through the helper.

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest tests/test_wave94_reuse_consent.py -q'
"""
from __future__ import annotations

import os
import sys
from datetime import timedelta
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.test import Client  # noqa: E402
from django.utils import timezone as dj_tz  # noqa: E402
from model_bakery import baker  # noqa: E402
from scraper.models import ScrapeJob, Site  # noqa: E402

URL = "https://consent.example.com/catalogue/some-item"
PRIOR_LISTING = "https://consent.example.com/collections/prior"
NEW_LISTING = "https://consent.example.com/collections/new"
SLUG = "consent-example-com"


def _mute_resume_log(monkeypatch):
    """``check_tracker`` logs one [RESUME-INVOCATION] row via graph's helper —
    patch the module OBJECT (never the string path)."""
    import types

    try:
        import agents.graph  # noqa: F401
    except Exception:
        return
    for name in ("agents.graph", "agents.graph"):
        mod = sys.modules.get(name)
        if isinstance(mod, types.ModuleType) and hasattr(mod, "_log_event_row"):
            monkeypatch.setattr(mod, "_log_event_row", lambda *a, **k: None)


# ─── 24: the intake consent gate ─────────────────────────────────────────────


class TestIntakeReusePrompt:
    """Test 24 — eligible + no explicit choice fails LOUDLY (plan_v3 C1/C2),
    an explicit choice lands as the consent and the Authorization formula."""

    @pytest.fixture(autouse=True)
    def _client(self):
        self.client = Client()

    def _site(self, **kw) -> Site:
        kw.setdefault("url", URL)
        kw.setdefault("slug", SLUG)
        kw.setdefault("status", "complete")
        return baker.make(Site, **kw)

    def _prior(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_COMPLETED)
        kw.setdefault("input_mode", "list_page")
        kw.setdefault("search_criteria", PRIOR_LISTING)
        kw.setdefault("target_fields", ["title"])
        return baker.make(ScrapeJob, **kw)

    def _post(self, data_overrides=None):
        """Drift-arm eligible intake POST (nav_method=listing) — the helper
        runs the REAL identity comparator (different criteria here → False)
        and the PATCHED drift gate decides."""
        data = {
            "url": URL,
            "nav_method": "listing",
            "listing_urls": NEW_LISTING,
            "target_fields": "title",
            # force=1 is the realistic W31 click-through (plan 24a fixture).
            "force": "1",
        }
        data.update(data_overrides or {})
        dispatch = MagicMock()
        with patch("scraper.tasks.run_scrape_task", dispatch), patch(
            "src.artifacts.exists", MagicMock(return_value=False), create=True
        ), patch("src.artifacts.write_json", MagicMock(), create=True):
            response = self.client.post(
                "/intake/create-job/", data, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
        return response, dispatch

    # -- 24a -----------------------------------------------------------------

    @pytest.mark.django_db
    def test_eligible_without_choice_prompts_409_no_row(self):
        """[24a] eligible + no consent param → 409 reuse_prompt, NO row, NO
        dispatch (the W31 idiom: the gate returns before the create)."""
        self._site()
        prior = self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            response, dispatch = self._post()

        assert response.status_code == 409, response.content
        body = response.json()
        assert body["reuse_prompt"] is True
        assert "reuse" in body["question"]
        assert body["prior"]["job_id"] == prior.id
        assert body["prior"]["evidence"] == "passing test report"
        for opt in ("reuse", "fresh"):
            assert "re_use_scraper_if_exists" in body["options"][opt]
        assert body["site_slug"] == SLUG
        # No-row invariant: the gate returns BEFORE the create at the old
        # :3737. The prior fixture row is the only row in the table.
        assert ScrapeJob.objects.count() == 1
        assert not ScrapeJob.objects.filter(search_criteria=NEW_LISTING).exists()
        dispatch.apply_async.assert_not_called()

    # -- 24b / 24c -----------------------------------------------------------

    @pytest.mark.django_db
    def test_choice_1_consents_and_reuses(self):
        """[24b] choice =1 → row reuse_consent True + dispatch rescrape True
        (identity-ineligible here → the DRIFT stamp lane arms)."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            response, dispatch = self._post(
                {"re_use_scraper_if_exists": "1"}
            )

        assert response.status_code == 200, response.content
        row = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is True
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    @pytest.mark.django_db
    def test_choice_0_builds_fresh(self):
        """[24c] choice =0 → row reuse_consent False + full pipeline."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            response, dispatch = self._post(
                {"re_use_scraper_if_exists": "0"}
            )

        assert response.status_code == 200, response.content
        row = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is False
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_choice_garbage_still_prompts(self):
        """[24a corollary] a non-01 string is NO choice (strict form parse):
        the prompt fires rather than a silent full build."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            response, dispatch = self._post({"re_use_scraper_if_exists": "yes"})

        assert response.status_code == 409
        assert response.json()["reuse_prompt"] is True
        dispatch.apply_async.assert_not_called()

    # -- 24d: W31 chaining + order-insensitivity -----------------------------

    @pytest.mark.django_db
    def test_w31_then_reuse_gate_chain_then_choice(self):
        """[24d] POST 1 (no force) → W31 duplicate 409; POST 2 (force=1, no
        consent) → 409 reuse_prompt; POST 3 (force=1 + =1) → 200."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            r1, d1 = self._post({"force": ""})
            assert r1.status_code == 409
            w31 = r1.json()
            assert w31["duplicate"] is True
            assert w31["scope"] == "site"
            # the W31 payload keys survive unchanged (risk-1 pin)
            assert "prior_jobs" in w31 and "site_slug" in w31
            d1.apply_async.assert_not_called()

            r2, d2 = self._post()
            assert r2.status_code == 409
            assert r2.json()["reuse_prompt"] is True
            d2.apply_async.assert_not_called()

            r3, d3 = self._post({"re_use_scraper_if_exists": "1"})
            assert r3.status_code == 200, r3.content
            assert d3.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    @pytest.mark.django_db
    def test_gates_are_independently_enforced_one_shot(self):
        """[24d] a single POST with force=1 + the choice → 200 directly (each
        gate independently enforced — no forced two-round dance)."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            response, dispatch = self._post({"re_use_scraper_if_exists": "1"})

        assert response.status_code == 200, response.content
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    # -- 30 (intake half): TOCTOU lapse ---------------------------------------

    @pytest.mark.django_db
    def test_toctou_lapse_between_prompt_and_consuming_post(self):
        """[30-intake] demand round eligible → 409; consuming round lapses →
        the choice is recorded as provenance and the run is an honest full
        build (no 409 on a payload that carries a choice)."""
        self._site()
        self._prior()
        helper = MagicMock(
            side_effect=[
                (True, "passing test report"),
                (False, "no passing generation"),
            ]
        )

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible", helper
        ):
            r1, d1 = self._post()
            assert r1.status_code == 409
            assert r1.json()["reuse_prompt"] is True
            d1.apply_async.assert_not_called()

            r2, d2 = self._post({"re_use_scraper_if_exists": "1"})

        assert r2.status_code == 200, r2.content
        row = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is True  # provenance, not authorization
        assert d2.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}


# ─── 24e: the home form — one contract, two renderers (R19 #2 / B2-D2) ───────


class TestHomeFormConsentMatrix:
    """Test 24e — the FULL combination matrix. Home is a create surface (v3
    C2.5) and CAN submit input_mode=list_page (page_type=product_list →
    resolve_page_type), so the predicate is live here."""

    @pytest.fixture(autouse=True)
    def _client(self):
        self.client = Client()

    def _site(self, **kw) -> Site:
        kw.setdefault("url", URL)
        kw.setdefault("slug", SLUG)
        kw.setdefault("status", "complete")
        return baker.make(Site, **kw)

    def _post_home(self, data_overrides=None):
        data = {"url": URL, "page_type": "product_list"}
        data.update(data_overrides or {})
        dispatch = MagicMock()
        with patch("scraper.tasks.run_scrape_task", dispatch):
            response = self.client.post("/", data)
        return response, dispatch

    _ELIGIBLE = {"return_value": (True, "passing test report")}
    _NOT_ELIGIBLE = {"return_value": (False, "no passing generation")}

    def _patch_drift(self, spec):
        return patch("agents.nodes.check_tracker.listing_reuse_eligible", **spec)

    @pytest.mark.django_db
    def test_24e_i_unticked_eligible_prompts_409_no_row(self):
        """unticked + ELIGIBLE → status 409, the two-option copy, NO row."""
        self._site()
        with self._patch_drift(self._ELIGIBLE):
            response, dispatch = self._post_home()

        assert response.status_code == 409, response.content
        ctx = response.context
        assert ctx["site_exists"] is True
        assert ctx["site_reuse_eligible"] is True
        assert "reuse" in ctx["reuse_question"]
        assert set(ctx["reuse_options"]) == {"reuse", "fresh"}
        assert "re_use_scraper_if_exists" in ctx["reuse_options"]["reuse"]
        assert ctx["error"] == ctx["reuse_question"]
        assert ctx["reuse_prior"] == {} or "job_id" in ctx["reuse_prior"]
        assert ScrapeJob.objects.count() == 0
        assert not dispatch.apply_async.called

    @pytest.mark.django_db
    def test_24e_ii_unticked_non_eligible_byte_identical_block(self):
        """unticked + NON-ELIGIBLE → status 200, today's block copy
        byte-identical, NO row (the one-contract-two-renderers other half)."""
        self._site()
        with self._patch_drift(self._NOT_ELIGIBLE):
            response, dispatch = self._post_home()

        assert response.status_code == 200, response.content
        ctx = response.context
        assert ctx["site_exists"] is True
        assert ctx["site_reuse_eligible"] is False
        assert ctx["error"] == (
            'Scraper already exists for this site. Check "Re-scrape" to run '
            "all steps again."
        )
        assert ScrapeJob.objects.count() == 0
        assert not dispatch.apply_async.called

    @pytest.mark.django_db
    def test_24e_iii_ticked_eligible_checkbox_is_the_consent(self):
        """ticked (rescrape=on) + ELIGIBLE → row consent True + rescrape True
        (on an eligible site the legacy checkbox IS the reuse choice)."""
        self._site()
        with self._patch_drift(self._ELIGIBLE):
            response, dispatch = self._post_home({"rescrape": "on"})

        assert response.status_code == 302, response.content
        row = ScrapeJob.objects.get()
        assert row.reuse_consent is True
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    @pytest.mark.django_db
    def test_24e_iv_ticked_non_eligible_selective_path_preserved(self):
        """ticked + NON-ELIGIBLE → row consent None + kwargs rescrape True —
        the D2 byte-compat pin (today's explicit-intent selective path on a
        non-eligible site; the round-1 formula would have dispatched False =
        a silent full-build cost regression)."""
        self._site()
        with self._patch_drift(self._NOT_ELIGIBLE):
            response, dispatch = self._post_home({"rescrape": "on"})

        assert response.status_code == 302, response.content
        row = ScrapeJob.objects.get()
        assert row.reuse_consent is None
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": True}

    @pytest.mark.django_db
    def test_24e_v_fresh_button_eligible_full_build(self):
        """fresh button (=0) + ELIGIBLE → row consent False + rescrape False
        (full pipeline)."""
        self._site()
        with self._patch_drift(self._ELIGIBLE):
            response, dispatch = self._post_home(
                {"re_use_scraper_if_exists": "0"}
            )

        assert response.status_code == 302, response.content
        row = ScrapeJob.objects.get()
        assert row.reuse_consent is False
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_24e_vi_fresh_button_overrides_ticked_checkbox(self):
        """fresh button + ticked + ELIGIBLE → consent False wins (the fresh
        button overrides the checkbox; R17 B2 precedence)."""
        self._site()
        with self._patch_drift(self._ELIGIBLE):
            response, dispatch = self._post_home(
                {"rescrape": "on", "re_use_scraper_if_exists": "0"}
            )

        assert response.status_code == 302, response.content
        row = ScrapeJob.objects.get()
        assert row.reuse_consent is False
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_no_site_row_never_prompts(self):
        """No Site row → site_not_complete → never eligible → today's
        create-with-no-block path, byte-identical."""
        with self._patch_drift(self._NOT_ELIGIBLE):
            response, dispatch = self._post_home()

        assert response.status_code == 302, response.content
        row = ScrapeJob.objects.get()
        assert row.reuse_consent is None
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}


# ─── 25: non-eligible pass-through (flag ignored-but-recorded) ───────────────


class TestIntakeNonEligiblePassThrough:
    """Test 25 — the demand is strictly `eligible and consent is None`: a
    non-eligible create never prompts, with or without the flag (C6 / risk-3
    pin: partner clients not sending the flag on non-eligible sites stay
    2xx — the UI analog)."""

    @pytest.fixture(autouse=True)
    def _client(self):
        self.client = Client()

    def _site(self, **kw) -> Site:
        kw.setdefault("url", URL)
        kw.setdefault("slug", SLUG)
        kw.setdefault("status", "complete")
        return baker.make(Site, **kw)

    def _prior(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_COMPLETED)
        kw.setdefault("input_mode", "list_page")
        kw.setdefault("search_criteria", PRIOR_LISTING)
        kw.setdefault("target_fields", ["title"])
        return baker.make(ScrapeJob, **kw)

    def _post(self, data_overrides=None):
        data = {
            "url": URL,
            "nav_method": "listing",
            "listing_urls": NEW_LISTING,
            "target_fields": "title",
            "force": "1",
        }
        data.update(data_overrides or {})
        dispatch = MagicMock()
        with patch("scraper.tasks.run_scrape_task", dispatch), patch(
            "src.artifacts.exists", MagicMock(return_value=False), create=True
        ), patch("src.artifacts.write_json", MagicMock(), create=True):
            response = self.client.post(
                "/intake/create-job/", data, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
        return response, dispatch

    @pytest.mark.django_db
    def test_no_flag_creates_row_without_prompt(self):
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(False, "no passing generation"),
        ):
            response, dispatch = self._post()

        assert response.status_code == 200, response.content
        assert "reuse_prompt" not in response.json()
        row = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is None
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}

    @pytest.mark.django_db
    def test_flag_1_on_non_eligible_stored_but_ignored(self):
        """`=1` on a NON-eligible site: 200, row created with consent True
        (provenance), kwargs rescrape False — the flag is ignored-but-recorded,
        never a validation error (the owner's rule)."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(False, "no passing generation"),
        ):
            response, dispatch = self._post(
                {"re_use_scraper_if_exists": "1"}
            )

        assert response.status_code == 200, response.content
        row = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
        assert row.reuse_consent is True
        assert dispatch.apply_async.call_args.kwargs["kwargs"] == {"rescrape": False}


# ─── 28: consent x fallback (regression PIN) ─────────────────────────────────


class TestConsentNeverReAsksMidFlight:
    """Test 28 — the consent surface never re-asks mid-flight (v3-C6 "no
    second prompt, no new interrupt"). The create surface is where prompts
    could come from, and it does not when the payload carries the choice.

    The same-job stage="fell_back" mechanics are the OTHER lane's test; this
    is a regression PIN (not meaningfully RED pre-change — plan §3 marks it
    as such)."""

    @pytest.fixture(autouse=True)
    def _client(self):
        self.client = Client()

    def _site(self, **kw) -> Site:
        kw.setdefault("url", URL)
        kw.setdefault("slug", SLUG)
        kw.setdefault("status", "complete")
        return baker.make(Site, **kw)

    def _prior(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_COMPLETED)
        kw.setdefault("input_mode", "list_page")
        kw.setdefault("search_criteria", PRIOR_LISTING)
        kw.setdefault("target_fields", ["title"])
        return baker.make(ScrapeJob, **kw)

    def _post(self, data_overrides=None):
        data = {
            "url": URL,
            "nav_method": "listing",
            "listing_urls": NEW_LISTING,
            "target_fields": "title",
            "force": "1",
        }
        data.update(data_overrides or {})
        dispatch = MagicMock()
        with patch("scraper.tasks.run_scrape_task", dispatch), patch(
            "src.artifacts.exists", MagicMock(return_value=False), create=True
        ), patch("src.artifacts.write_json", MagicMock(), create=True):
            response = self.client.post(
                "/intake/create-job/", data, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
        return response, dispatch

    @pytest.mark.django_db
    def test_second_consented_create_while_first_in_flight(self):
        """A consented reuse job exists and is NON-terminal; a second create
        with its own explicit =1 → NEW row, no reuse_prompt (consent is
        per-create, never sticky).

        The live-job 409 (pre-existing, URL+user-scoped, keys on
        PENDING/RUNNING only) is sidestepped by parking the first row in
        WAITING_APPROVAL — a real mid-flight state the gate does not key on —
        so this pin isolates the CONSENT surface from the unrelated
        duplicate gate."""
        self._site()
        self._prior()

        with patch(
            "agents.nodes.check_tracker.listing_reuse_eligible",
            return_value=(True, "passing test report"),
        ):
            r1, _d1 = self._post({"re_use_scraper_if_exists": "1"})
            assert r1.status_code == 200
            first = ScrapeJob.objects.get(search_criteria=NEW_LISTING)
            ScrapeJob.objects.filter(pk=first.pk).update(
                status=ScrapeJob.STATUS_WAITING_APPROVAL
            )

            r2, _d2 = self._post({"re_use_scraper_if_exists": "1"})

        assert r2.status_code == 200, r2.content
        assert "reuse_prompt" not in r2.json()
        rows = ScrapeJob.objects.filter(search_criteria=NEW_LISTING).order_by("id")
        assert rows.count() == 2
        assert all(row.reuse_consent is True for row in rows)


# ─── 29: consent x re-dispatch (every lane) ──────────────────────────────────


class TestRedispatchLanesConsentAware:
    """Test 29 — ``_reuse_eligible`` is the consent-aware Resolution-A helper
    (§1.9a): consent AND no-triage AND complete AND (identity OR drift). The
    admin re-dispatch surface (admin.py:153) inherits this helper with no
    dedicated test — tests 29a/29b/29g/29h ARE its coverage."""

    @pytest.fixture(autouse=True)
    def _sweep_enabled(self, monkeypatch):
        from django.conf import settings

        monkeypatch.setattr(settings, "REDISPATCH_SWEEP_ENABLED", True)

    def _pending(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_PENDING)
        kw.setdefault("input_mode", "url_list")
        kw.setdefault("target_fields", [])
        job = baker.make(ScrapeJob, celery_task_id="", **kw)
        # created_at is auto_now_add; both lanes are gated on age.
        ScrapeJob.objects.filter(pk=job.pk).update(
            created_at=dj_tz.now() - timedelta(minutes=30)
        )
        return ScrapeJob.objects.get(pk=job.pk)

    def _site(self) -> Site:
        return baker.make(Site, url=URL, slug=SLUG, status="complete")

    def _prior(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_COMPLETED)
        kw.setdefault("input_mode", "url_list")
        kw.setdefault("target_fields", [])
        return baker.make(ScrapeJob, **kw)

    def _capture(self, monkeypatch) -> MagicMock:
        from scraper import tasks as scraper_tasks

        published = MagicMock()
        monkeypatch.setattr(scraper_tasks, "dispatch_scrape_job", published)
        return published

    # -- 29a / 29b / 29c: maintenance drain ----------------------------------

    @pytest.mark.django_db
    def test_29a_consented_eligible_held_job_drains_with_reuse(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        held = self._pending(
            target_fields=["title", "price"], reuse_consent=True
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        assert scraper_tasks.resume_maintenance_held_jobs() == [held.id]
        published.assert_called_once_with(held.id, rescrape=True)

    @pytest.mark.django_db
    def test_29b_legacy_none_eligible_row_drains_full(self, monkeypatch):
        """The honest legacy-row flip: consent=None NEVER implicitly reuses."""
        self._site()
        self._prior(target_fields=["title", "price"])
        held = self._pending(target_fields=["title", "price"])
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        scraper_tasks.resume_maintenance_held_jobs()

        published.assert_called_once_with(held.id, rescrape=False)

    @pytest.mark.django_db
    def test_29c_consent_false_drains_full(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        held = self._pending(
            target_fields=["title", "price"], reuse_consent=False
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        scraper_tasks.resume_maintenance_held_jobs()

        published.assert_called_once_with(held.id, rescrape=False)

    @pytest.mark.django_db
    def test_29c2_triage_stamped_row_never_reuses_even_consented(
        self, monkeypatch
    ):
        """Condition 6 caller-side (R19 #8): a triage-stamped row is never
        reuse-eligible at the re-dispatch lanes, consent or not."""
        self._site()
        self._prior(target_fields=["title", "price"])
        held = self._pending(
            target_fields=["title", "price"],
            reuse_consent=True,
            triage_lane=ScrapeJob.LANE_SELECTIVE,
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        scraper_tasks.resume_maintenance_held_jobs()

        published.assert_called_once_with(held.id, rescrape=False)

    # -- 29a-bis: abandoned sweep --------------------------------------------

    @pytest.mark.django_db
    def test_29b2_abandoned_none_eligible_row_redispatches_full(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        self._pending(target_fields=["title", "price"])  # consent=None row
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        result = scraper_tasks.redispatch_abandoned_pending()

        assert result == {"action": "redispatched", "job_id": result["job_id"]}
        published.assert_called_once_with(result["job_id"], rescrape=False)

    # -- 29d: :7552 pre-graph re-drive PARITY FIX ----------------------------

    @pytest.mark.django_db
    def test_29d_redrive_pre_graph_consented_eligible_reuses(self, monkeypatch):
        """[§1.9b] a consented reuse row that died pre-graph must NOT
        silently re-enter as a full build (the wave-55 docstring class)."""
        self._site()
        self._prior(target_fields=["title", "price"])
        job = baker.make(
            ScrapeJob,
            url=URL,
            status=ScrapeJob.STATUS_RUNNING,
            input_mode="url_list",
            target_fields=["title", "price"],
            reuse_consent=True,
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        assert scraper_tasks._redrive_pre_graph_job(job, "") is True
        published.assert_called_once_with(job.id, rescrape=True)

    @pytest.mark.django_db
    def test_29d2_redrive_pre_graph_none_row_full_builds(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        job = baker.make(
            ScrapeJob,
            url=URL,
            status=ScrapeJob.STATUS_RUNNING,
            input_mode="url_list",
            target_fields=["title", "price"],
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        assert scraper_tasks._redrive_pre_graph_job(job, "") is True
        published.assert_called_once_with(job.id, rescrape=False)

    # -- 29e: _maybe_escalate_lane disposition (a) pin ------------------------

    @pytest.mark.django_db
    def test_29e_escalation_keeps_rescrape_true_and_no_consent(self, monkeypatch):
        """[§2a pin] the escalated row dispatches rescrape=True AND carries
        reuse_consent=None (condition 6: triage-stamped → never reuse-
        eligible; the hardcoded True feeds ONLY the wave-55 selective
        config-diff arm, a DIFFERENT reuse form that retains authority)."""

        self._site()
        self._prior(target_fields=["title", "price"])
        failed = baker.make(
            ScrapeJob,
            url=URL,
            status=ScrapeJob.STATUS_FAILED,
            input_mode="url_list",
            target_fields=["title", "price"],
            triage_lane=ScrapeJob.LANE_PROJECT,
            reuse_consent=True,  # even a consented parent — the CHILD is None
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        new = scraper_tasks._maybe_escalate_lane(failed)

        assert new is not None
        published.assert_called_once_with(new.id, rescrape=True)
        new.refresh_from_db()
        assert new.reuse_consent is None
        assert new.triage_lane == ScrapeJob.LANE_REEXTRACT

    # -- 29f: _do_schedule_next_site disposition (c) pin ----------------------

    @pytest.mark.django_db
    def test_29f_auto_scheduler_stays_rescrape_false_and_no_consent(
        self, monkeypatch
    ):
        """[§2c pin] system re-drives never reuse implicitly: kwargs stay
        {"rescrape": False} and the minted row's consent is None (never
        asked — a system-queued job has no human to ask)."""
        import src.artifacts as artifacts

        site = baker.make(
            Site,
            url=URL,
            slug=SLUG,
            status="new",
            input_urls=["https://consent.example.com/p/1"],
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        result = scraper_tasks._do_schedule_next_site()

        assert result["action"] == "queued", result
        job = ScrapeJob.objects.get(id=result["job_id"])
        published.assert_called_once_with(job.id, rescrape=False)
        job.refresh_from_db()
        assert job.reuse_consent is None
        assert job.auto_queued is True
        # restore the site so the beat resumer doesn't double-pick
        site.status = "new"
        site.save(update_fields=["status"])
        del artifacts  # imported for the FM write the scheduler performs

    # -- 29g: worker-lost rescue (tasks.py:1583) [R19 #11 / D6] ---------------

    @pytest.fixture(autouse=True)
    def _quiet_finalize(self, monkeypatch):
        """_finalize_job_failed recycles DB connections (F4) — under pytest
        that closes the TEST's transactional connection. Neutralize, like
        wave-96."""
        monkeypatch.setattr("django.db.close_old_connections", lambda: None)

    @pytest.fixture(autouse=True)
    def _rescue_env_defaults(self, monkeypatch):
        """Ambient operator env must not decide test outcomes (wave-96)."""
        monkeypatch.delenv("WORKER_LOST_RESCUE", raising=False)
        monkeypatch.delenv("WORKER_LOST_RESCUE_MAX", raising=False)

    def _rescue_running(self, **kw) -> ScrapeJob:
        kw.setdefault("url", URL)
        kw.setdefault("status", ScrapeJob.STATUS_RUNNING)
        kw.setdefault("input_mode", "url_list")
        kw.setdefault("target_fields", [])
        return baker.make(ScrapeJob, **kw)

    def _fire_death(self, job, exc):
        import scraper.tasks as wt

        wt._on_task_process_death(
            sender=type("S", (), {"name": "scraper.tasks.run_scrape_task"}),
            task_id="dead-beef",
            args=[job.id],
            exception=exc,
        )

    @pytest.mark.django_db
    def test_29g_worker_lost_rescue_consented_eligible_reuses(self, monkeypatch):
        try:
            from billiard.exceptions import WorkerLostError as _BilliardWorkerLost
        except ImportError:  # pragma: no cover
            pytest.skip("billiard unavailable")
        self._site()
        self._prior(target_fields=["title", "price"])
        job = self._rescue_running(
            target_fields=["title", "price"], reuse_consent=True
        )
        published = self._capture(monkeypatch)

        self._fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        call = published.call_args
        assert call is not None and call.args[0] == job.id
        assert call.kwargs["rescrape"] is True

    @pytest.mark.django_db
    def test_29g2_worker_lost_rescue_none_row_full_builds(self, monkeypatch):
        try:
            from billiard.exceptions import WorkerLostError as _BilliardWorkerLost
        except ImportError:  # pragma: no cover
            pytest.skip("billiard unavailable")
        self._site()
        self._prior(target_fields=["title", "price"])
        job = self._rescue_running(target_fields=["title", "price"])
        published = self._capture(monkeypatch)

        self._fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        call = published.call_args
        assert call is not None and call.args[0] == job.id
        assert call.kwargs["rescrape"] is False

    # -- 29h: admission-promote resume_parked_jobs (tasks.py:7459) ------------

    @pytest.mark.django_db
    def test_29h_admission_promote_consented_eligible_reuses(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        job = baker.make(
            ScrapeJob,
            url=URL,
            status=ScrapeJob.STATUS_PARKED,
            input_mode="url_list",
            target_fields=["title", "price"],
            reuse_consent=True,
        )
        import time as _time

        ScrapeJob.objects.filter(pk=job.pk).update(
            last_parked_at=_time.time() - 60
        )
        monkeypatch.setattr(
            "scraper.tasks._parked_site_probe",
            lambda *a, **k: {"success": True},
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        scraper_tasks.resume_parked_jobs()

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        calls = [c for c in published.call_args_list if c.args[0] == job.id]
        assert len(calls) == 1
        assert calls[0].kwargs["rescrape"] is True

    @pytest.mark.django_db
    def test_29h2_admission_promote_none_row_full_builds(self, monkeypatch):
        self._site()
        self._prior(target_fields=["title", "price"])
        job = baker.make(
            ScrapeJob,
            url=URL,
            status=ScrapeJob.STATUS_PARKED,
            input_mode="url_list",
            target_fields=["title", "price"],
        )
        import time as _time

        ScrapeJob.objects.filter(pk=job.pk).update(
            last_parked_at=_time.time() - 60
        )
        monkeypatch.setattr(
            "scraper.tasks._parked_site_probe",
            lambda *a, **k: {"success": True},
        )
        published = self._capture(monkeypatch)

        from scraper import tasks as scraper_tasks

        scraper_tasks.resume_parked_jobs()

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        calls = [c for c in published.call_args_list if c.args[0] == job.id]
        assert len(calls) == 1
        assert calls[0].kwargs["rescrape"] is False


# ─── 32: the state-declaration pin [R17 minor 3] ─────────────────────────────


class TestStateDeclarationPin:
    def test_both_reuse_keys_declared_exactly_once(self):
        """langgraph silently strips undeclared keys from node updates (the
        wave-36 M7 rule) — a silent strip cannot ship invisibly."""
        from agents.state import ScrapeState

        assert "reuse_consent" in ScrapeState.__annotations__
        assert "reuse_listing" in ScrapeState.__annotations__

        # the D8 single-writer tripwire: exactly ONE declaration each
        import inspect
        import re

        import agents.state as state_mod

        src = inspect.getsource(state_mod)
        assert len(re.findall(r"^\s{4}reuse_consent:\s*bool", src, re.M)) == 1
        assert len(re.findall(r"^\s{4}reuse_listing:\s*dict", src, re.M)) == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
