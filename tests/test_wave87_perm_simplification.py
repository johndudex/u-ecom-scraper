"""Wave 87 Phase A: permission simplification — true two-tier (admin/non-admin).

[wave-87b RE-TARGET] the legacy ``admin_read`` OR-leg is REMOVED (hard
cutover, migration 0061) — S2/S9 below are now single-leg (owner-role)
pins, and TestW87bLegacyColumnRemoved pins the column's absence.

Normative: docs/plans/2026-12-04-permission-simplification-design.md.
Surfaces under test (Phase A only):

S1  ``webapp/scraper/api/auth.py`` — an admin (superuser)-owned ``pk_`` key
    AUTHENTICATES; the "Superuser accounts may not hold API keys." 403 is
    gone. Inactive-owner 403 stays.
S2  ``webapp/scraper/api/views.py:_wants_all_users`` — the admin gate is ONE
    leg: the key's OWNER is a superuser ([wave-87b] the legacy ``admin_read``
    OR-leg was removed with the column — migration 0061). Non-admin wire
    behavior is BYTE-IDENTICAL (403 message + 422 grammar pinned here again,
    mirroring tests/test_wave86_admin_reads.py).
S3  ``webapp/scraper/api/tokens.py:_ajax`` — superuser refusal removed; an
    admin session lists/creates/revokes keys via the intake token-manager
    endpoints like any user.
S9  ``webapp/scraper/api/sse.py`` — token-path superuser mirror removed
    (a stream token minted for an admin works); the inline all_users gate
    becomes ``api_user.is_superuser`` ONLY ([wave-87b] the legacy
    ``_key.admin_read`` leg went away with the column).
S16 ``create_api_key`` management command — superuser username succeeds.

RED-FIRST NOTE: written BEFORE the implementation — the refusals still
exist, so the admin-allow tests fail with 403/CommandError while the
non-admin byte-identity pins already pass (they pin SURVIVING behavior).

Run (NEXT PHASE ONLY — never concurrently with the full gate):
docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest ../tests/test_wave87_perm_simplification.py -q'
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from datetime import timezone as dt_tz
from io import StringIO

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


# ───────────────────────── setup helpers ───────────────────────────────────


def _user(username, superuser=False):
    from django.contrib.auth.models import User

    return User.objects.create_user(username=username, password="x", is_superuser=superuser)


def _key(user):
    from scraper import models

    raw = "pk_test_" + os.urandom(16).hex()
    models.ApiKey.objects.create(
        user=user, prefix=raw[:8], key_hash=models.ApiKey.hash_key(raw),
    )
    return raw


def _job(user, url="https://w87.example/products", **extra):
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


def _get(raw, path):
    from django.test import RequestFactory

    return RequestFactory().get(path, HTTP_X_API_KEY=raw)


def _tokens_req(u, method="get", body=None):
    """AJAX request with a logged-in session (intake token-manager shape)."""
    from django.test import RequestFactory

    kw = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
    rf = RequestFactory()
    if body is not None:
        req = getattr(rf, method)(
            "/intake/tokens/", data=json.dumps(body),
            content_type="application/json", **kw,
        )
    else:
        req = getattr(rf, method)("/intake/tokens/", **kw)
    req.user = u
    return req


def _sse_clear_budget():
    from scraper.api.sse import _get_redis

    _get_redis().delete("sse:open:global")


# ───────────────────────────── S1: auth ────────────────────────────────────


class TestS1AdminOwnedKeyAuthenticates:
    def test_admin_owned_key_authenticates(self):
        """S1: superuser-owned pk_ key passes resolve_api_key (the
        'Superuser accounts may not hold API keys.' 403 is deleted)."""
        from scraper.api.auth import resolve_api_key

        su = _user("_t_w87_su", superuser=True)
        raw = _key(su)
        req = _get(raw, "/api/v1/jobs")
        user, key = resolve_api_key(req)
        assert user == su
        assert user.is_superuser is True
        assert key.user_id == su.id

    def test_inactive_owner_still_403(self):
        """The inactive-owner 403 is RETAINED byte-identically."""
        from scraper.api import errors
        from scraper.api.auth import resolve_api_key

        su = _user("_t_w87_inactive", superuser=True)
        su.is_active = False
        su.save()
        raw = _key(su)
        with pytest.raises(errors.ApiError) as e:
            resolve_api_key(_get(raw, "/api/v1/jobs"))
        assert e.value.status == 403


# ─────────────────────── S2: all_users admin gate ──────────────────────────


class TestS2AdminOwnedKeyAllUsers:
    def test_admin_key_widens_cross_user(self):
        """S2 single-leg rule: key owner is a superuser + truthy all_users
        → foreign job fetchable via job_status."""
        from scraper.api.readers import job_status

        su = _user("_t_w87_su2", superuser=True)
        raw = _key(su)  # the OWNER role is the grant
        other = _user("_t_w87_other")
        foreign = _job(other)
        r = job_status(_get(raw, f"/api/v1/jobs/{foreign.id}?all_users=1"), foreign.id)
        assert r.status_code == 200, r.content
        body = json.loads(r.content)
        assert body["job_id"] == foreign.id

    def test_admin_key_all_users_list_jobs_includes_foreign(self):
        from scraper.api.readers import list_jobs

        su = _user("_t_w87_su3", superuser=True)
        raw = _key(su)
        other = _user("_t_w87_other2")
        foreign = _job(other)
        r = list_jobs(_get(raw, "/api/v1/jobs?all_users=1"))
        assert r.status_code == 200
        ids = {j["job_id"] for j in json.loads(r.content)["jobs"]}
        assert foreign.id in ids

    def test_admin_key_without_param_stays_scoped(self):
        """No param → byte-identical today: foreign job 404 not_found."""
        from scraper.api.readers import job_status

        su = _user("_t_w87_su4", superuser=True)
        raw = _key(su)
        other = _user("_t_w87_other3")
        foreign = _job(other)
        r = job_status(_get(raw, f"/api/v1/jobs/{foreign.id}"), foreign.id)
        assert r.status_code == 404
        assert json.loads(r.content)["code"] == "not_found"

    def test_legacy_shaped_non_admin_key_403(self):
        """[wave-87b] the OR second leg is GONE with the column: a non-admin
        key can no longer carry any cross-user grant of its own — truthy
        all_users → the same explicit 403 (the only admin leg is the owner's
        role; migrate such consumers to an admin-owned key, see runbook)."""
        from scraper.api.readers import job_status

        me = _user("_t_w87_legacy")
        raw = _key(me)
        other = _user("_t_w87_other4")
        foreign = _job(other)
        r = job_status(_get(raw, f"/api/v1/jobs/{foreign.id}?all_users=1"), foreign.id)
        assert r.status_code == 403, r.content
        body = json.loads(r.content)
        assert body["code"] == FORBIDDEN_BODY["code"]
        assert body["message"] == FORBIDDEN_BODY["message"]


class TestS2NonAdminByteIdentityPin:
    """Regression pin (mirrors test_wave86_admin_reads): non-admin key
    keeps the EXACT 403 body and 422 grammar."""

    def test_non_admin_403_exact_body(self):
        from scraper.api.readers import job_status

        me = _user("_t_w87_plain")
        raw = _key(me)  # non-admin owner
        other = _user("_t_w87_other5")
        foreign = _job(other)
        r = job_status(_get(raw, f"/api/v1/jobs/{foreign.id}?all_users=1"), foreign.id)
        assert r.status_code == 403, r.content
        body = json.loads(r.content)
        assert body["code"] == FORBIDDEN_BODY["code"]
        assert body["message"] == FORBIDDEN_BODY["message"]

    def test_unknown_value_422_exact_body(self):
        from scraper.api.readers import job_status

        me = _user("_t_w87_plain2")
        raw = _key(me)
        other = _user("_t_w87_other6")
        foreign = _job(other)
        r = job_status(
            _get(raw, f"/api/v1/jobs/{foreign.id}?all_users=maybe"), foreign.id
        )
        assert r.status_code == 422
        body = json.loads(r.content)
        assert body["code"] == UNKNOWN_BODY["code"]
        assert body["message"] == UNKNOWN_BODY["message"]


# ───────────────────── S3: intake token-manager ────────────────────────────


class TestS3SuperuserTokenManager:
    def test_superuser_can_list_create_revoke_keys(self):
        """S3: the _ajax superuser refusal is removed — an admin session
        lists, creates and revokes keys like any user."""
        from scraper.api import tokens

        su = _user("_t_w87_su5", superuser=True)

        r = tokens.token_list(_tokens_req(su))
        assert r.status_code == 200, r.content
        assert json.loads(r.content)["keys"] == []

        r = tokens.token_create(_tokens_req(su, "post", {}))
        assert r.status_code == 201, r.content
        body = json.loads(r.content)
        assert body["raw_key"].startswith("pk_")
        kid = body["id"]

        r = tokens.token_list(_tokens_req(su))
        assert len(json.loads(r.content)["keys"]) == 1

        r = tokens.token_revoke(_tokens_req(su, "post", {"id": kid}), kid)
        assert r.status_code == 200, r.content
        assert json.loads(r.content)["revoked"] is True

    def test_non_admin_ajax_behavior_unchanged(self):
        """Non-admin byte-identity: not-logged-in → 302 login; non-AJAX
        → 400; same order of checks."""
        from django.test import RequestFactory
        from scraper.api import tokens

        su = _user("_t_w87_su6", superuser=True)

        # anonymous → login required (first check, unchanged)
        anon = RequestFactory().get("/intake/tokens/")
        anon.user = type("Anon", (), {"is_authenticated": False})()
        r = tokens.token_list(anon)
        assert r.status_code == 302

        # authenticated admin + non-AJAX → 400 (check ORDER: login first,
        # then AJAX — the refusal used to sit between them)
        plain = RequestFactory().get("/intake/tokens/")
        plain.user = su
        r = tokens.token_list(plain)
        assert r.status_code == 400
        assert json.loads(r.content)["error"] == "AJAX required"


# ───────────────────────────── S9: SSE ─────────────────────────────────────


class TestS9SseAdminPaths:
    def test_sse_header_admin_key_all_users_widens(self):
        """S9 key path: admin-owned key + truthy all_users → foreign job's
        event stream reachable (the owner's role is the wildcard)."""
        from scraper.api.sse import job_events_sse

        su = _user("_t_w87_su7", superuser=True)
        raw = _key(su)
        other = _user("_t_w87_other7")
        foreign = _job(other)
        _sse_clear_budget()
        r = job_events_sse(
            _get(raw, f"/api/v1/jobs/{foreign.id}/events?all_users=1"), foreign.id
        )
        assert r.status_code == 200, r.content
        assert r["Content-Type"] == "text/event-stream"

    def test_sse_admin_stream_token_no_403(self):
        """S9 token path: the superuser mirror is removed — a stream token
        minted for an admin user authenticates (their own job)."""
        from scraper.api.sse import job_events_sse, mint_stream_token

        su = _user("_t_w87_su8", superuser=True)
        mine = _job(su, url="https://w87-mine.example/products")
        token = mint_stream_token(su)
        _sse_clear_budget()
        r = job_events_sse(
            _get("", f"/api/v1/jobs/{mine.id}/events?token={token}"), mine.id
        )
        assert r.status_code == 200, r.content
        assert r["Content-Type"] == "text/event-stream"

    def test_sse_admin_stream_token_all_users_widens(self):
        """S9 token path + all_users: api_user.is_superuser — the single
        admin leg — widens the tenant filter for token-auth'd admins."""
        from scraper.api.sse import job_events_sse, mint_stream_token

        su = _user("_t_w87_su9", superuser=True)
        other = _user("_t_w87_other8")
        foreign = _job(other)
        token = mint_stream_token(su)
        _sse_clear_budget()
        r = job_events_sse(
            _get("", f"/api/v1/jobs/{foreign.id}/events?token={token}&all_users=1"),
            foreign.id,
        )
        assert r.status_code == 200, r.content
        assert r["Content-Type"] == "text/event-stream"

    def test_sse_non_admin_byte_identity_pins(self):
        """Non-admin pins survive: plain token on foreign job → 404 (the
        old token-path code 403'd admins only; non-admins were never
        refused at the mirror); non-admin key + all_users → 403 exact."""
        from scraper.api.sse import job_events_sse, mint_stream_token

        me = _user("_t_w87_plain3")
        other = _user("_t_w87_other9")
        foreign = _job(other)
        mine = _job(me, url="https://w87-mine2.example/products")

        # non-admin key + truthy all_users on OWN job → 403 exact body
        raw = _key(me)
        r = job_events_sse(
            _get(raw, f"/api/v1/jobs/{mine.id}/events?all_users=1"), mine.id
        )
        assert r.status_code == 403, r.content
        body = json.loads(r.content)
        assert body["code"] == FORBIDDEN_BODY["code"]
        assert body["message"] == FORBIDDEN_BODY["message"]

        # non-admin token, no param, foreign job → 404 not_found
        token = mint_stream_token(me)
        r = job_events_sse(
            _get("", f"/api/v1/jobs/{foreign.id}/events?token={token}"), foreign.id
        )
        assert r.status_code == 404
        assert json.loads(r.content)["code"] == "not_found"

        # unknown all_users value → 422 exact body (token path; fresh
        # token — stream tokens are single-use)
        token2 = mint_stream_token(me)
        r = job_events_sse(
            _get("", f"/api/v1/jobs/{mine.id}/events?token={token2}&all_users=maybe"),
            mine.id,
        )
        assert r.status_code == 422
        body = json.loads(r.content)
        assert body["code"] == UNKNOWN_BODY["code"]
        assert body["message"] == UNKNOWN_BODY["message"]


# ───────────────────────────── S16: command ────────────────────────────────


class TestS16CreateApiKeyCommand:
    def test_superuser_username_succeeds(self):
        """S16: the CommandError superuser refusal is removed — minting a
        key for an existing superuser account succeeds like any user."""
        from django.contrib.auth.models import User
        from django.core.management import call_command
        from scraper import models

        User.objects.create_user("_t_w87_cli_su", password="x", is_superuser=True)
        out = StringIO()
        call_command("create_api_key", "--user", "_t_w87_cli_su", stdout=out)
        printed = out.getvalue()
        key = models.ApiKey.objects.select_related("user").get(
            user__username="_t_w87_cli_su"
        )
        assert key.user.is_superuser is True
        assert "pk_" in printed
        raw = [ln for ln in printed.splitlines() if "pk_" in ln][0].strip().split()[-1]
        assert models.ApiKey.hash_key(raw) == key.key_hash


# ─────────────────── wave-87b: legacy column removal ───────────────────────


class TestW87bLegacyColumnRemoved:
    """[wave-87b] hard cutover — the wave-86 ``ApiKey.admin_read`` column is
    REMOVED (migration 0061 RemoveField) and the all_users gate collapses to
    ONE leg (owner is_superuser). These pins fail RED on the pre-cutover
    tree and guard against the column ever silently returning."""

    def test_migration_0061_removes_the_field(self):
        import re

        path = os.path.join(
            ROOT, "webapp", "scraper", "migrations",
            "0061_remove_apikey_admin_read.py",
        )
        assert os.path.exists(path), "0061_remove_apikey_admin_read.py missing"
        with open(path) as fh:
            src = fh.read()
        assert re.search(
            r"RemoveField\(\s*model_name=[\"']apikey[\"'],\s*name=[\"']admin_read[\"']",
            src,
        ), "0061 must RemoveField apikey.admin_read"

    def test_model_has_no_admin_read_attribute(self):
        from scraper import models

        assert not hasattr(models.ApiKey, "admin_read"), (
            "ApiKey.admin_read must be gone — cross-user reads derive from "
            "the owner's role only (wave-87b hard cutover)"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
