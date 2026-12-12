"""Wave 86: admin cross-user READ access on the partner API (workstream A).

[wave-87b RE-TARGET] the grant is the key OWNER'S ROLE: a key whose owner
is a superuser reads OTHER users' jobs/sites via an explicit ``all_users``
query param on the 9 GET surfaces. (Wave 86 shipped this as an
``ApiKey.admin_read`` flag; the wave-87 two-tier derived the grant from the
owner role, and wave-87b removed the legacy column outright — migration
0061.) Without the param every surface is byte-identical to today (the
no-oracle 404 stands); with the param and a non-admin key the answer is an
explicit 403 (param present+truthy is the one sanctioned departure from
no-oracle). Mutating routes NEVER widen. ([wave-93.3] sole exception: the
lifecycle WRITE pair — restart/cancel — now accepts the same grammar for
admin-owned keys; see TestMutatingRoutesLifecyclePairWidens and
tests/test_wave933_admin_writes.py.)

Param grammar (closed sets, case-insensitive):
  truthy  {"1","true","yes","on"}   → widen (admin-owned keys only)
  falsy   {"0","false","no",""}     → treated as ABSENT (never 403)
  unknown                            → 422 invalid_request

RED-FIRST NOTE (historical, wave 86): written BEFORE the implementation —
the views had no ``all_users`` handling and SSE had no gate. Assertions
target behavior that does not exist yet; imports are LAZY inside tests so
RED means assertion failures, never a collection error.

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave86_admin_reads.py -q'
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from datetime import timezone as dt_tz

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

pytestmark = [pytest.mark.django_db]

FORBIDDEN_BODY = {"code": "forbidden", "message": "all_users requires an admin-read key."}
UNKNOWN_BODY = {"code": "invalid_request", "message": "all_users must be a boolean."}

STATUS_KEYS = {
    "job_id", "state", "internal_status", "url", "input_mode", "content_type",
    "title", "site_name", "rerun_of", "platform", "scraping_method",
    "current_phase", "phases", "sample_available", "output_available",
    "scraper_available", "item_count", "fields_unavailable",
    "output_filename", "callback", "failure", "created_at", "started_at",
    "completed_at",
}
LIST_KEYS = {"jobs", "page", "page_size", "total_items", "total_pages"}


# ───────────────────────── setup helpers ───────────────────────────────────


def _partner(db, username="_t_w86", admin=False):
    from django.contrib.auth.models import User
    from scraper import models

    # [wave-87b] admin = the OWNER is a superuser (the legacy flag is gone).
    u = User.objects.create_user(username=username, password="x", is_superuser=admin)
    raw = "pk_test_" + os.urandom(16).hex()
    models.ApiKey.objects.create(
        user=u, prefix=raw[:8], key_hash=models.ApiKey.hash_key(raw),
    )
    return u, raw


def _job(user, url="https://w86.example/products", **extra):
    from scraper import models

    kw = dict(
        url=url,
        user=user,
        status=models.ScrapeJob.STATUS_COMPLETED,
        input_mode="list_page",
        page_type="product",
        target_fields=["title", "price"],
        completed_at=datetime(2026, 12, 2, tzinfo=dt_tz.utc),
        created_via="api",
    )
    kw.update(extra)
    return models.ScrapeJob.objects.create(**kw)


def _site(url="https://w86.example/", slug="w86-example"):
    from scraper import models

    return models.Site.objects.create(url=url, name="W86 Example", slug=slug)


def _rf():
    from django.test import RequestFactory

    return RequestFactory()


def _get(raw, path):
    return _rf().get(path, HTTP_X_API_KEY=raw)


# The 9 widened GET surfaces: (label, request-args builder) — foreign job so
# a widening call reads ANOTHER user's data and the non-admin call 403s.
def _surfaces(owner_job):
    def jobs_list(raw):
        return _get(raw, "/api/v1/jobs?all_users=1"), None

    def status(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}?all_users=1"), owner_job.id

    def callback(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}/callback?all_users=1"), owner_job.id

    def sample(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}/sample?all_users=1"), owner_job.id

    def output(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}/output?all_users=1"), owner_job.id

    def download(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}/output/download?all_users=1"), owner_job.id

    def scraper_code(raw):
        return _get(raw, f"/api/v1/jobs/{owner_job.id}/scraper-code?all_users=1"), owner_job.id

    def extractors_list(raw):
        return _get(raw, "/api/v1/extractors?all_users=1"), None

    def extractor_detail(raw):
        return _get(raw, "/api/v1/extractors/w86-example?all_users=1"), "w86-example"

    return [
        ("list_jobs", jobs_list),
        ("job_status", status),
        ("get_job_callback", callback),
        ("get_job_sample", sample),
        ("get_job_output", output),
        ("download_job_output", download),
        ("get_job_scraper_code", scraper_code),
        ("list_extractors", extractors_list),
        ("extractor_detail", extractor_detail),
    ]


def _view(name):
    lazy = {
        "list_jobs": ("scraper.api.readers", "list_jobs"),
        "job_status": ("scraper.api.readers", "job_status"),
        "get_job_callback": ("scraper.api.writers", "get_job_callback"),
        "get_job_sample": ("scraper.api.writers", "get_job_sample"),
        "get_job_output": ("scraper.api.writers", "get_job_output"),
        "download_job_output": ("scraper.api.writers", "download_job_output"),
        "get_job_scraper_code": ("scraper.api.writers", "get_job_scraper_code"),
        "list_extractors": ("scraper.api.extractors", "list_extractors"),
        "extractor_detail": ("scraper.api.extractors", "extractor_detail"),
        "cancel_job": ("scraper.api.writers", "cancel_job"),
        "restart_job": ("scraper.api.writers", "restart_job"),
        "patch_job_callback": ("scraper.api.writers", "patch_job_callback"),
        "patch_extractor": ("scraper.api.extractors", "patch_extractor"),
        "archive_extractor": ("scraper.api.extractors", "archive_extractor"),
    }
    import importlib

    mod, attr = lazy[name]
    return getattr(importlib.import_module(mod), attr)


def _call(name, request, arg):
    if arg is None:
        return _view(name)(request)
    return _view(name)(request, arg)


# ─────────────────────────── 1: absent param ───────────────────────────────


class TestAbsentParamByteIdentical:
    def test_absent_param_byte_identical(self, db):
        """No all_users param → today EXACTLY: own job 200 with the exact
        body keys; foreign job 404 not_found (no-oracle pin)."""
        me, raw = _partner(db)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])
        mine = _job(me, url="https://w86-mine.example/products")
        _site()  # the foreign user's site (still invisible without the param)

        r = _call("job_status", _get(raw, f"/api/v1/jobs/{mine.id}"), mine.id)
        assert r.status_code == 200
        assert set(json.loads(r.content).keys()) == STATUS_KEYS

        r = _call("job_status", _get(raw, f"/api/v1/jobs/{foreign.id}"), foreign.id)
        assert r.status_code == 404
        assert json.loads(r.content)["code"] == "not_found"

        r = _call("list_jobs", _get(raw, "/api/v1/jobs"), None)
        assert r.status_code == 200
        body = json.loads(r.content)
        assert set(body.keys()) == LIST_KEYS
        assert [j["job_id"] for j in body["jobs"]] == [mine.id]

        r = _call("get_job_callback", _get(raw, f"/api/v1/jobs/{foreign.id}/callback"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call("get_job_sample", _get(raw, f"/api/v1/jobs/{foreign.id}/sample"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call("get_job_output", _get(raw, f"/api/v1/jobs/{foreign.id}/output"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call("download_job_output", _get(raw, f"/api/v1/jobs/{foreign.id}/output/download"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call("get_job_scraper_code", _get(raw, f"/api/v1/jobs/{foreign.id}/scraper-code"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call("list_extractors", _get(raw, "/api/v1/extractors"), None)
        assert r.status_code == 200
        assert json.loads(r.content)["extractors"] == []

        r = _call("extractor_detail", _get(raw, "/api/v1/extractors/w86-example"), "w86-example")
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"


# ─────────────────── 2: non-admin + param = 403 ────────────────────────────


class TestAllUsersWithoutFlag:
    @pytest.mark.parametrize(
        "surface", [
            "list_jobs", "job_status", "get_job_callback", "get_job_sample",
            "get_job_output", "download_job_output", "get_job_scraper_code",
            "list_extractors", "extractor_detail",
        ]
    )
    def test_all_users_without_flag_is_403_forbidden(self, db, surface):
        """Param present + truthy + NON-admin key → the explicit
        403 (the one sanctioned departure from no-oracle) on all 9 surfaces."""
        me, raw = _partner(db)
        other = _partner(db, "_t_w86_other")
        owner_job = _job(other[0])
        _site()
        request, arg = dict(_surfaces(owner_job))[surface](raw)
        r = _call(surface, request, arg)
        assert r.status_code == 403, r.content
        body = json.loads(r.content)
        assert body["code"] == FORBIDDEN_BODY["code"]
        assert body["message"] == FORBIDDEN_BODY["message"]


# ─────────────────── 3: param grammar (truthy/falsy/unknown) ───────────────


class TestParamGrammar:
    def test_all_users_truthy_falsy_unknown(self, db):
        """truthy widens (admin-owned key); every falsy value behaves as ABSENT
        (byte-identical, NEVER 403); unknown → 422 invalid_request."""
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])

        # truthy set widens
        for v in ("1", "true", "yes", "on", "TRUE", "Yes"):
            r = _call("job_status", _get(raw, f"/api/v1/jobs/{foreign.id}?all_users={v}"), foreign.id)
            assert r.status_code == 200, (v, r.content)

        # falsy set = treated absent → foreign 404 not_found (never 403)
        for v in ("0", "false", "no", ""):
            r = _call("job_status", _get(raw, f"/api/v1/jobs/{foreign.id}?all_users={v}"), foreign.id)
            assert r.status_code == 404, (v, r.content)
            assert json.loads(r.content)["code"] == "not_found", v

        # unknown → 422 invalid_request, exact body
        r = _call("job_status", _get(raw, f"/api/v1/jobs/{foreign.id}?all_users=maybe"), foreign.id)
        assert r.status_code == 422
        body = json.loads(r.content)
        assert body["code"] == UNKNOWN_BODY["code"]
        assert body["message"] == UNKNOWN_BODY["message"]


# ─────────────────── 4-6: admin cross-user reads ───────────────────────────


class TestAdminCrossUser:
    def test_admin_cross_user_status(self, db):
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])
        r = _call("job_status", _get(raw, f"/api/v1/jobs/{foreign.id}?all_users=1"), foreign.id)
        assert r.status_code == 200, r.content
        body = json.loads(r.content)
        assert body["job_id"] == foreign.id
        assert body["url"] == foreign.url

    def test_admin_cross_user_list_jobs(self, db):
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])
        mine = _job(me, url="https://w86-mine.example/products")
        r = _call("list_jobs", _get(raw, "/api/v1/jobs?all_users=1"), None)
        assert r.status_code == 200
        body = json.loads(r.content)
        # response shape unchanged; both tenants' jobs present
        assert set(body.keys()) == LIST_KEYS
        ids = {j["job_id"] for j in body["jobs"]}
        assert ids == {foreign.id, mine.id}
        assert body["total_items"] == 2

    def test_admin_cross_user_extractors(self, db):
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        # site-root job url (house tenancy semantics — _scoped_sites matches
        # the site url or url+/ variants, wave-27c shape)
        _job(other[0], url="https://w86.example")
        _site()
        r = _call("list_extractors", _get(raw, "/api/v1/extractors?all_users=1"), None)
        assert r.status_code == 200
        slugs = [e["slug"] for e in json.loads(r.content)["extractors"]]
        assert slugs == ["w86-example"]
        r = _call("extractor_detail", _get(raw, "/api/v1/extractors/w86-example?all_users=1"), "w86-example")
        assert r.status_code == 200, r.content
        assert json.loads(r.content)["slug"] == "w86-example"


# ────────── 7: mutating routes — the wave-93.3 lifecycle pair widens ───────


class TestMutatingRoutesLifecyclePairWidens:
    def test_all_users_on_mutating_routes(self, db):
        """[wave-93.3 D4] admin-owned key + all_users=1 against a FOREIGN
        target: the lifecycle WRITE pair now widens — restart of a foreign
        TERMINAL job → 202 (child owned by the admin's user, parent row
        untouched), cancel of a foreign _CANCELLABLE job → 200. Every
        other mutating route stays tenant-locked: patch_callback /
        patch_extractor / archive → still 404 not_found (param ignored)."""
        from unittest.mock import patch

        from scraper import models

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])
        # the cancel row needs a foreign job in a _CANCELLABLE status
        # (the shared _job factory defaults STATUS_COMPLETED, which 409s)
        foreign_running = _job(
            other[0],
            url="https://w86-running.example/products",
            status=models.ScrapeJob.STATUS_RUNNING,
            completed_at=None,
        )
        _site()

        r = _call(
            "cancel_job",
            _rf().post(f"/api/v1/jobs/{foreign_running.id}/cancel?all_users=1", HTTP_X_API_KEY=raw),
            foreign_running.id,
        )
        assert r.status_code == 200, r.content
        assert json.loads(r.content)["job_id"] == foreign_running.id

        with patch("scraper.tasks.dispatch_scrape_job"):
            r = _call(
                "restart_job",
                _rf().post(f"/api/v1/jobs/{foreign.id}/restart?all_users=1",
                           data="{}", content_type="application/json", HTTP_X_API_KEY=raw),
                foreign.id,
            )
        assert r.status_code == 202, r.content
        assert json.loads(r.content)["parent_job"] == foreign.id

        r = _call(
            "patch_job_callback",
            _rf().patch(f"/api/v1/jobs/{foreign.id}/callback?all_users=1",
                        data=json.dumps({"action": "reenable"}),
                        content_type="application/json", HTTP_X_API_KEY=raw),
            foreign.id,
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call(
            "patch_extractor",
            _rf().patch("/api/v1/extractors/w86-example?all_users=1",
                        data=json.dumps({"name": "Renamed"}),
                        content_type="application/json", HTTP_X_API_KEY=raw),
            "w86-example",
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call(
            "archive_extractor",
            _rf().post("/api/v1/extractors/w86-example/archive?all_users=1", HTTP_X_API_KEY=raw),
            "w86-example",
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"


# ─────────────────── 8: admin cross-user artifacts ─────────────────────────


class TestAdminCrossUserArtifacts:
    def test_admin_cross_user_artifacts(self, db):
        """sample / output / download (streaming) / scraper-code cross-user
        with an admin-owned key + all_users → 200 (artifact keys derive from
        the job's own fields, so the stream is THAT job's file)."""
        from unittest.mock import patch

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w86_other")
        job = _job(
            other[0],
            site_folder="workspace/w86",
            output_file="scrapers/w86/output_2026-12-02_010101.json",
            scraper_file="scrapers/w86/scraper_draft.py",
        )

        with patch("scraper.api.writers._fm_read_json",
                   return_value={"records": [{"title": "x"}]}):
            r = _view("get_job_sample")(
                _get(raw, f"/api/v1/jobs/{job.id}/sample?all_users=1"), job.id
            )
        assert r.status_code == 200, r.content
        body = json.loads(r.content)
        assert body["job_id"] == job.id and body["record_count"] == 1

        payload = {"job_id": job.id, "state": "scraper_ready", "items": [{"title": "x"}]}
        with patch("scraper.api.output_index.read_output_page", return_value=payload):
            r = _view("get_job_output")(
                _get(raw, f"/api/v1/jobs/{job.id}/output?all_users=1"), job.id
            )
        assert r.status_code == 200, r.content
        assert json.loads(r.content)["job_id"] == job.id

        import httpx as _httpx

        class _FakeCM:
            def __init__(self, url):
                self.url = url

            def __enter__(self):
                return _httpx.Response(
                    200, content=iter([b'{"site": "w86"}']),
                    request=_httpx.Request("GET", self.url),
                )

            def __exit__(self, *a):
                return False

        with patch("scraper.api.writers._stream_fm_file",
                   side_effect=lambda key: _FakeCM("http://fm/stream/" + key)):
            r = _view("download_job_output")(
                _get(raw, f"/api/v1/jobs/{job.id}/output/download?all_users=1"), job.id
            )
        assert r.status_code == 200, r.content
        assert "attachment" in r.get("Content-Disposition", "")
        assert b"".join(r.streaming_content) == b'{"site": "w86"}'

        with patch("scraper.api.writers._fm_read_text", return_value="SCRAPER CODE"):
            r = _view("get_job_scraper_code")(
                _get(raw, f"/api/v1/jobs/{job.id}/scraper-code?all_users=1"), job.id
            )
        assert r.status_code == 200, r.content
        body = json.loads(r.content)
        assert body["code"] == "SCRAPER CODE"
        assert body["filename"] == "scraper_draft.py"


# ─────────────────── 9: write path unaffected ──────────────────────────────


class TestWritePathUnaffected:
    def test_write_path_unaffected(self, db):
        """No param = today: cross-user cancel/restart stay 404 not_found."""
        me, raw = _partner(db)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])

        r = _call(
            "cancel_job",
            _rf().post(f"/api/v1/jobs/{foreign.id}/cancel", HTTP_X_API_KEY=raw),
            foreign.id,
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        r = _call(
            "restart_job",
            _rf().post(f"/api/v1/jobs/{foreign.id}/restart",
                       data="{}", content_type="application/json", HTTP_X_API_KEY=raw),
            foreign.id,
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"


# ─────────────────── 10: SSE gate ──────────────────────────────────────────


class TestSseAllUsersGate:
    def test_sse_all_users_gate(self, db):
        """GET /api/v1/jobs/{id}/events: same grammar — non-admin + truthy
        → 403 forbidden envelope; an admin-owned key + truthy widens the
        tenant filter (foreign job streams); absent/falsy = today (404
        foreign)."""
        me, raw = _partner(db)
        admin_u, admin_raw = _partner(db, "_t_w86_admin", admin=True)
        other = _partner(db, "_t_w86_other")
        foreign = _job(other[0])
        mine = _job(me, url="https://w86-mine.example/products")

        from scraper.api.sse import job_events_sse

        # non-admin + truthy param → 403 forbidden (even on their OWN job)
        r = job_events_sse(_get(raw, f"/api/v1/jobs/{mine.id}/events?all_users=1"), mine.id)
        assert r.status_code == 403, r.content
        body = json.loads(r.content)
        assert body["code"] == FORBIDDEN_BODY["code"]
        assert body["message"] == FORBIDDEN_BODY["message"]

        # foreign job, no param → today: 404 not_found
        r = job_events_sse(_get(raw, f"/api/v1/jobs/{foreign.id}/events"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        # falsy value = treated absent → still 404 (never 403)
        r = job_events_sse(_get(raw, f"/api/v1/jobs/{foreign.id}/events?all_users=0"), foreign.id)
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"

        # unknown value → 422 invalid_request
        r = job_events_sse(_get(raw, f"/api/v1/jobs/{mine.id}/events?all_users=maybe"), mine.id)
        assert r.status_code == 422
        body = json.loads(r.content)
        assert body["code"] == UNKNOWN_BODY["code"]
        assert body["message"] == UNKNOWN_BODY["message"]

        # admin-owned key + truthy → tenancy widened (foreign job streams;
        # the stream response itself is enough — no generator iteration
        # needed).
        # The global stream budget is a redis counter (sse:open:global,
        # budget 1) taken at stream start and released on generator close —
        # a non-iterated response never releases, so clear it before the
        # stream-opening branch.
        from scraper.api.sse import _get_redis

        _get_redis().delete("sse:open:global")
        r = job_events_sse(
            _get(admin_raw, f"/api/v1/jobs/{foreign.id}/events?all_users=1"), foreign.id
        )
        assert r.status_code == 200, r.content
        assert r["Content-Type"] == "text/event-stream"

        # admin-owned key WITHOUT the param stays tenant-scoped → 404
        r = job_events_sse(
            _get(admin_raw, f"/api/v1/jobs/{foreign.id}/events"), foreign.id
        )
        assert r.status_code == 404 and json.loads(r.content)["code"] == "not_found"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
