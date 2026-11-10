"""[wave-72 commit 3] UI/API truth — the ?job=N asked-fields fix + n/a badges.

The user mandate: "it should show in the UI that these fields are not
available to the user in the /intake/?job={jobid} page, we will need
another column to denote this". Also the user-reported bug: "?job={jobid}
does not show the asked fields" — target_fields is empty on legacy jobs
and resolver-era jobs (contract lives in field_mapping), so the deep-link
cfg panel rendered nothing.

Contract:
- job_api target_fields fallback chain: raw chips → field_mapping
  ["resolved_fields"] → content-type registry core (retroactive);
- job_api + intake_jobs payloads carry fields_unavailable;
- job_update save-wipe guard: an EMPTY posted target_fields keeps the
  prior contract (mirrors job_restart's fallback) — a cfg-panel save that
  never rendered chips must not wipe the job's asked fields;
- template pins: intake.html n/a badge on chips + hydrator else-branch +
  library Fields column; job_list.html n/a badge.

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave72_ui_truth.py -q"
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402


@pytest.mark.django_db
class TestJobApiFallbackChain:
    """job_api target_fields: raw → resolved → registry core."""

    def _job(self, **kw):
        from django.contrib.auth.models import User

        from scraper.models import ScrapeJob

        self.user, _ = User.objects.get_or_create(
            username="wave72ui", defaults={"is_superuser": True}
        )
        defaults = dict(
            url="https://truesociety.com/", site_folder="truesociety-com",
            page_type="product", user=self.user,
        )
        defaults.update(kw)
        return ScrapeJob.objects.create(**defaults)

    def _payload(self, client, job):
        client.force_login(self.user)
        return json.loads(
            client.get(f"/jobs/{job.id}/api/").content.decode()
        )

    def test_raw_chips_win(self, client):
        job = self._job(target_fields=["title", "price"])
        assert self._payload(client, job)["target_fields"] == ["title", "price"]

    def test_resolved_fields_fallback(self, client):
        """Resolver-era job: raw empty, contract in field_mapping."""
        job = self._job(
            target_fields=[],
            field_mapping={"mapping": {}, "resolved_fields": ["title", "brand"],
                           "content_hash": "x"},
        )
        assert self._payload(client, job)["target_fields"] == ["title", "brand"]

    def test_registry_core_fallback(self, client):
        """Legacy job: nothing recorded → the judged core for its page type."""
        job = self._job(target_fields=[])
        payload = self._payload(client, job)
        assert "title" in payload["target_fields"]
        assert "price" in payload["target_fields"]

    def test_no_contract_at_all(self, client):
        """Empty page_type falls back to the SYSTEM default (product) —
        the same default the pipeline itself uses."""
        job = self._job(target_fields=[], page_type="")
        payload = self._payload(client, job)
        assert "title" in payload["target_fields"]
        # A truly unknown page type has no registry entry → empty.
        job2 = self._job(target_fields=[], page_type="nonsense")
        assert self._payload(client, job2)["target_fields"] == []

    def test_payload_carries_fields_unavailable(self, client):
        job = self._job(fields_unavailable=["price"])
        assert self._payload(client, job)["fields_unavailable"] == ["price"]


@pytest.mark.django_db
class TestIntakeJobsPayload:
    def test_payload_carries_fields_unavailable(self, client):
        from django.contrib.auth.models import User

        from scraper.models import ScrapeJob

        user = User.objects.create_user("wave72lib", password="x")
        ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            user=user, fields_unavailable=["price"],
        )
        client.force_login(user)
        data = json.loads(client.get("/intake/jobs/").content.decode())
        row = next(j for j in data["jobs"] if j["fields_unavailable"])
        assert row["fields_unavailable"] == ["price"]


@pytest.mark.django_db
class TestSaveWipeGuard:
    def test_empty_post_keeps_prior_fields(self, client):
        """The wave-72 guard: posting target_fields="" must NOT wipe the
        contract (mirrors job_restart's empty-posted-value fallback)."""
        from django.contrib.auth.models import User

        from scraper.models import ScrapeJob

        user = User.objects.create_user("wave72save", password="x")
        job = ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            user=user, target_fields=["title", "price"],
        )
        client.force_login(user)
        r = client.post(
            f"/jobs/{job.id}/update/",
            {"target_fields": ""},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert r.status_code == 200
        job.refresh_from_db()
        assert job.target_fields == ["title", "price"]

    def test_explicit_edit_still_lands(self, client):
        from django.contrib.auth.models import User

        from scraper.models import ScrapeJob

        user = User.objects.create_user("wave72save2", password="x")
        job = ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            user=user, target_fields=["title", "price"],
        )
        client.force_login(user)
        client.post(
            f"/jobs/{job.id}/update/",
            {"target_fields": "title,brand"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        job.refresh_from_db()
        assert job.target_fields == ["title", "brand"]


# ── template pins ───────────────────────────────────────────────────────────

_TPL = os.path.join(
    ROOT, "webapp/scraper/templates/scraper"
)


class TestTemplatePins:
    def test_intake_na_badge_on_chips(self):
        src = open(os.path.join(_TPL, "intake.html")).read()
        assert "unavailableFields" in src
        assert 'class="na-badge"' in src
        assert "fields_unavailable" in src

    def test_intake_hydrator_else_branch(self):
        src = open(os.path.join(_TPL, "intake.html")).read()
        assert "No fields recorded for this job" in src

    def test_intake_library_fields_column(self):
        src = open(os.path.join(_TPL, "intake.html")).read()
        assert "<th>Fields</th>" in src
        assert "_naBadge" in src

    def test_job_list_badge(self):
        src = open(os.path.join(_TPL, "job_list.html")).read()
        assert "fields_unavailable" in src
        assert "na-badge" in src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
