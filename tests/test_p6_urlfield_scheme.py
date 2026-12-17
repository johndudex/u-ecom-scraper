"""[wave-96 P6] Django 6.0 forms.URLField assume_scheme preservation pins.

Django 6.0 flips forms.URLField's scheme-less default from ``http://`` to
``https://`` (the transitional FORMS_URLFIELD_ASSUME_HTTPS setting is gone).
Scheme-less intake input that normalized to ``http://example.com/x`` on 5.2
would silently become ``https://example.com/x`` on 6.0 — and on Site.url
(the UNIQUE site key) a scheme flip SPLITS the site row (models.py:560).
Owner-recorded disposition: PRESERVE current behavior byte-identically with
explicit ``assume_scheme="http"`` everywhere forms normalize URLs.

Fix surface (plan_of_record §0.6): forms.py ScrapeJobForm :9/:16 (DEAD form,
hygiene) + SiteForm explicit url/sample_url (the LIVE intake surface,
views.py:1998/:2011) + formfield_overrides {"assume_scheme": "http"} on the
four URLField-carrying ModelAdmins (ScrapeJob/Site/JobCallback/JobListing).
models.URLField has NO assume_scheme param in 6.0 (verified in the 6.0.11
wheel) — the form layer is the only normalization point, which is why the
admin fix rides formfield_overrides (fires at form cleaning — hence these
tests CONSTRUCT forms, never GET changelists).

RED/GREEN protocol (one P6 commit): this file GREEN on 5.2.20 -> bump-only
build RED on 6.0.11 (https flip) -> fixes -> GREEN. The 7 covered columns:
ScrapeJob.url/:163 product_url/:248 search_url, Site.url/:563 sample_url,
JobCallback.url, JobListing.url (models.py lines pre-P6). Form-level
coverage = the URLFields forms actually RENDER: the ScrapeJobAdmin add-form
fieldsets carry url + product_url only (search_url is in no admin form, and
models.URLField itself never normalizes schemes — a scheme-less search_url
was already stored raw pre-6.0, so no 6.0 flip exists for it).
"""

from __future__ import annotations

import pytest
from django.contrib.admin import AdminSite
from django.test import RequestFactory

from scraper.admin import (
    JobCallbackAdmin,
    JobListingAdmin,
    ScrapeJobAdmin,
    SiteAdmin,
)
from scraper.forms import SiteForm
from scraper.models import JobCallback, JobListing, ScrapeJob, Site

SCHEMELESS = "example.com/some/path"


def _cleaned(form, field):
    form.is_valid()  # overall validity irrelevant; per-field cleaning ran
    return form.cleaned_data.get(field)


class TestSiteFormIntake:
    """The LIVE scheme-less intake surface (site_add/site_edit views)."""

    @pytest.mark.django_db
    def test_site_form_url_preserves_http(self):
        form = SiteForm(data={"url": SCHEMELESS, "sample_url": SCHEMELESS + "/p"})
        assert _cleaned(form, "url").startswith("http://"), _cleaned(form, "url")
        assert _cleaned(form, "sample_url").startswith("http://")


class TestAdminFormsPreserveHttp:
    """formfield_overrides fire at form cleaning — construct the admin forms."""

    def _admin_form(self, model, admin_cls, data):
        form_cls = admin_cls(model, AdminSite()).get_form(RequestFactory().get("/"))
        return form_cls(data)

    @pytest.mark.django_db
    def test_scrapejob_admin_url_fields(self):
        # Add-form fieldsets carry url + product_url only (search_url is not
        # form-rendered — see module docstring).
        form = self._admin_form(ScrapeJob, ScrapeJobAdmin, {"url": SCHEMELESS,
                                                             "product_url": SCHEMELESS})
        for f in ("url", "product_url"):
            assert _cleaned(form, f).startswith("http://"), (f, form.cleaned_data)

    @pytest.mark.django_db
    def test_site_admin_url_fields(self):
        form = self._admin_form(Site, SiteAdmin, {"url": SCHEMELESS, "sample_url": SCHEMELESS})
        for f in ("url", "sample_url"):
            assert _cleaned(form, f).startswith("http://"), (f, form.cleaned_data)

    @pytest.mark.django_db
    def test_jobcallback_admin_url_field(self):
        form = self._admin_form(JobCallback, JobCallbackAdmin, {"url": SCHEMELESS})
        assert _cleaned(form, "url").startswith("http://"), form.cleaned_data

    @pytest.mark.django_db
    def test_joblisting_admin_url_field(self):
        form = self._admin_form(JobListing, JobListingAdmin, {"url": SCHEMELESS})
        assert _cleaned(form, "url").startswith("http://"), form.cleaned_data
