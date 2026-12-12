"""Wave 93.3 item D4 — admin lifecycle WRITES on the partner API.

[wave-86] shipped ``all_users`` as a READ-only widening (9 GET surfaces +
SSE). [wave-93.3 D4] widens exactly the lifecycle WRITE pair —
``POST /api/v1/jobs/{id}/restart`` and ``POST /api/v1/jobs/{id}/cancel`` —
to the SAME grammar for admin-owned keys:

- restart: an admin key + truthy ``all_users`` may restart ANOTHER user's
  TERMINAL job. The CHILD JOB IS OWNED BY THE ADMIN'S USER (web-UI parity:
  ``scraper.views.job_restart`` re-parents to ``request.user``);
  ``dispatch_scrape_job`` does no ownership re-check. The parent row is
  never modified; the original owner loses list visibility AND SSE for the
  rerun (the child lives in the admin's tenant).
- cancel: an admin key + truthy ``all_users`` may cancel ANOTHER user's
  cancellable job; the owner's partner callback fires
  ``failure.code=cancelled`` exactly as for an owner cancel.
- Non-admin truthy → 403 ``forbidden`` (the wave-86 reads message,
  byte-identical) — INCLUDING on the caller's OWN job. That last bit is
  the ACCEPTED BREAKING CHANGE (R14 #11): today a non-admin over-sender
  gets the param ignored → success; after D4 the grammar is enforced on
  writes too. No in-repo sender exists (MCP tools take no ``all_users``).
- Unknown values → 422 ``invalid_request``; falsy values → treated ABSENT
  (byte-identical legacy 404 on a foreign id — never 403).
- No-oracle preserved where the param is absent/falsy; where the grammar
  RAISES (422/403) it fires BEFORE the DB lookup (argument evaluation),
  so a nonexistent id answers 403 for a non-admin truthy sender (403
  preempts the legacy 404) and 404 for an admin truthy sender.

Every other mutating route (callback PATCH, extractor patch/archive)
stays tenant-locked — pinned in test_wave86_admin_reads.py's flipped
lifecycle-pair class.

RED-FIRST NOTE: written BEFORE the implementation — ``_wants_admin_write``
does not exist and both writers fetch tenant-scoped, so the admin
cross-user cases fail with today's ``404 not_found`` and the over-sender
pin fails because today the param is IGNORED (success). Imports are LAZY
inside helpers so RED means assertion failures, never a collection error.

Run (NEXT PHASE ONLY — never concurrently with the full gate; flock the
pytest lock when running alongside sibling D-items):
docker compose exec -T -w /app/webapp django python -m pytest ../tests/test_wave933_admin_writes.py -q
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from datetime import timezone as dt_tz
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from test_wave84_partner_fix_flow import _parent_job  # noqa: E402
from test_wave86_admin_reads import (  # noqa: E402
    FORBIDDEN_BODY,
    STATUS_KEYS,
    UNKNOWN_BODY,
    _call,
    _job,
    _partner,
    _rf,
)

pytestmark = [pytest.mark.django_db]

TRUTHY = ("1", "true", "yes", "on")
FALSY = ("0", "false", "no", "")

DISPATCH_TARGET = "scraper.tasks.dispatch_scrape_job"


# ───────────────────── per-verb request builders ───────────────────────────


def _restart_req(raw, job_id, all_users="", body="{}"):
    q = f"?all_users={all_users}" if all_users is not None else ""
    return _rf().post(
        f"/api/v1/jobs/{job_id}/restart{q}",
        data=body,
        content_type="application/json",
        HTTP_X_API_KEY=raw,
    )


def _cancel_req(raw, job_id, all_users=""):
    q = f"?all_users={all_users}" if all_users is not None else ""
    return _rf().post(f"/api/v1/jobs/{job_id}/cancel{q}", HTTP_X_API_KEY=raw)


def _running_job(user, **extra):
    """A cancellable foreign job: pending/running per writers._CANCELLABLE;
    celery_task_id keeps the column's empty default (falsy → the revoke
    branch is skipped in tests; the column is NOT NULL so None won't do)."""
    from scraper import models

    kw = dict(
        status=models.ScrapeJob.STATUS_RUNNING,
        completed_at=None,
        started_at=datetime(2026, 12, 11, tzinfo=dt_tz.utc),
    )
    kw.update(extra)
    return _job(user, **kw)


# ─────────────── 1-2: admin foreign restart (lifecycle write) ──────────────


class TestAdminForeignRestart:
    def test_admin_all_users_restart_foreign_terminal_job(self, db):
        """admin key + all_users=1 on ANOTHER user's TERMINAL job → 202 with
        the child projection (parent_job + status_url + Location), ScrapeJob
        count +1, and dispatch called ONCE with the child id rescrape=True."""
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933.example/products")
        before = _count()

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, parent.id, "1"), parent.id)

        assert r.status_code == 202, r.content
        body = json.loads(r.content)
        child = _get_job(body["job_id"])
        assert _count() == before + 1
        assert body["parent_job"] == parent.id
        assert body["status_url"] == f"/api/v1/jobs/{child.id}"
        assert r["Location"].endswith(f"/api/v1/jobs/{child.id}")
        assert disp.call_count == 1
        assert disp.call_args.args[0] == child.id
        assert disp.call_args.kwargs.get("rescrape") is True

    def test_admin_restart_foreign_child_ownership(self, db):
        """OWNERSHIP pin: the child is owned by the ADMIN's user, the parent
        keeps the original owner, the parent row is untouched, and the
        parent/origin lineage points at the foreign parent."""
        from scraper import models

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933-own.example/products")
        snapshot = {
            "status": parent.status,
            "url": parent.url,
            "user_id": parent.user_id,
            "parent_job_id": parent.parent_job_id,
            "origin_job_id": parent.origin_job_id,
            "notes": parent.notes,
            "target_fields": list(parent.target_fields or []),
        }

        with patch(DISPATCH_TARGET):
            r = _call("restart_job", _restart_req(raw, parent.id, "1"), parent.id)

        assert r.status_code == 202, r.content
        child_id = json.loads(r.content)["job_id"]
        child = models.ScrapeJob.objects.get(pk=child_id)
        parent.refresh_from_db()
        # the child belongs to the ADMIN's user (web-UI parity: job_restart
        # re-parents to request.user)
        assert child.user_id == me.id
        # the parent keeps the ORIGINAL owner and is never modified
        assert parent.user_id == other[0].id
        assert {
            "status": parent.status,
            "url": parent.url,
            "user_id": parent.user_id,
            "parent_job_id": parent.parent_job_id,
            "origin_job_id": parent.origin_job_id,
            "notes": parent.notes,
            "target_fields": list(parent.target_fields or []),
        } == snapshot
        # lineage — job_restart is the only creator of it
        assert child.parent_job_id == parent.id
        assert child.origin_job_id == parent.id


# ─────────────── 3-4: admin foreign cancel (lifecycle write) ───────────────


class TestAdminForeignCancel:
    def test_admin_all_users_cancel_foreign_running_job(self, db):
        """admin key + all_users=1 on ANOTHER user's RUNNING job → 200
        JobStatus projection, row STATUS_CANCELLED + completed_at set, and
        the owner-visible job.failed event fires (the partner callback
        payload carries failure.code=cancelled)."""
        from scraper import models

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        foreign = _running_job(other[0], url="https://w933-cancel.example/products")

        r = _call("cancel_job", _cancel_req(raw, foreign.id, "1"), foreign.id)

        assert r.status_code == 200, r.content
        assert set(json.loads(r.content).keys()) == STATUS_KEYS
        body = json.loads(r.content)
        assert body["job_id"] == foreign.id
        assert body["internal_status"] == models.ScrapeJob.STATUS_CANCELLED
        foreign.refresh_from_db()
        assert foreign.status == models.ScrapeJob.STATUS_CANCELLED
        assert foreign.completed_at is not None
        # the event the partner callback queue drains — owner-facing, fired
        # exactly as an owner cancel fires it
        assert models.EventOutbox.objects.filter(
            job=foreign, event_type="job.failed"
        ).exists()

    def test_admin_idempotent_recancel_foreign_cancelled_job(self, db):
        """admin key + all_users=1 re-cancel of ANOTHER user's already
        CANCELLED job → 200 (wave-41 T10 idempotent projection)."""
        from scraper import models

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        foreign = _job(
            other[0],
            url="https://w933-recancel.example/products",
            status=models.ScrapeJob.STATUS_CANCELLED,
            completed_at=None,
        )

        r = _call("cancel_job", _cancel_req(raw, foreign.id, "1"), foreign.id)

        assert r.status_code == 200, r.content
        assert json.loads(r.content)["job_id"] == foreign.id
        foreign.refresh_from_db()
        assert foreign.status == models.ScrapeJob.STATUS_CANCELLED


# ─────────────── 5: the grammar matrix, on the lifecycle pair ──────────────


class TestGrammarMatrixPair:
    @pytest.mark.parametrize("value", TRUTHY)
    def test_truthy_widens_both_verbs(self, db, value):
        """Every truthy value widens BOTH lifecycle verbs for an admin key."""
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933-t.example/products")
        running = _running_job(other[0], url="https://w933-tc.example/products")

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, parent.id, value), parent.id)
            assert r.status_code == 202, (value, r.content)
            rc = _call("cancel_job", _cancel_req(raw, running.id, value), running.id)
        assert rc.status_code == 200, (value, rc.content)
        assert disp.call_count == 1

    @pytest.mark.parametrize("value", FALSY)
    def test_falsy_is_byte_identical_legacy_404(self, db, value):
        """Falsy = treated ABSENT on writes too: foreign ids answer the
        legacy 404 not_found (never 403), nothing is created or cancelled."""
        from scraper import models

        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933-f.example/products")
        running = _running_job(other[0], url="https://w933-fc.example/products")
        before = _count()

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, parent.id, value), parent.id)
            assert r.status_code == 404, (value, r.content)
            assert json.loads(r.content)["code"] == "not_found"
            rc = _call("cancel_job", _cancel_req(raw, running.id, value), running.id)
            assert rc.status_code == 404, (value, rc.content)
            assert json.loads(rc.content)["code"] == "not_found"
        assert _count() == before
        assert disp.call_count == 0
        running.refresh_from_db()
        assert running.status == models.ScrapeJob.STATUS_RUNNING
        parent.refresh_from_db()
        assert parent.status == models.ScrapeJob.STATUS_COMPLETED

    def test_unknown_value_is_422_on_both_verbs(self, db):
        """A non-boolean value the grammar doesn't know → 422 invalid_request
        with the exact body — writes stopped BEFORE any lookup."""
        me, raw = _partner(db, admin=True)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933-u.example/products")
        running = _running_job(other[0], url="https://w933-uc.example/products")

        for r in (
            _call("restart_job", _restart_req(raw, parent.id, "maybe"), parent.id),
            _call("cancel_job", _cancel_req(raw, running.id, "maybe"), running.id),
        ):
            assert r.status_code == 422, r.content
            body = json.loads(r.content)
            assert body["code"] == UNKNOWN_BODY["code"]
            assert body["message"] == UNKNOWN_BODY["message"]


# ─────────────────────── 6: no-oracle precedence pins ──────────────────────


class TestNoOraclePrecedence:
    def test_non_admin_truthy_nonexistent_id_403_preempts_404(self, db):
        """The grammar raises BEFORE the DB lookup (argument evaluation): a
        non-admin truthy sender gets 403 forbidden even for a job id that
        does not exist — 403 preempts the legacy no-oracle 404."""
        me, raw = _partner(db)
        ghost_id = 987654321

        r = _call("restart_job", _restart_req(raw, ghost_id, "1"), ghost_id)
        assert r.status_code == 403, r.content
        assert json.loads(r.content)["code"] == FORBIDDEN_BODY["code"]

        rc = _call("cancel_job", _cancel_req(raw, ghost_id, "1"), ghost_id)
        assert rc.status_code == 403, rc.content
        assert json.loads(rc.content)["code"] == FORBIDDEN_BODY["code"]

    def test_admin_truthy_nonexistent_id_is_404(self, db):
        """Admin grammar passes → the lookup runs → a nonexistent id answers
        the plain 404 not_found envelope (no oracle flip for admins)."""
        me, raw = _partner(db, admin=True)
        ghost_id = 987654322

        r = _call("restart_job", _restart_req(raw, ghost_id, "1"), ghost_id)
        assert r.status_code == 404, r.content
        assert json.loads(r.content)["code"] == "not_found"

        rc = _call("cancel_job", _cancel_req(raw, ghost_id, "1"), ghost_id)
        assert rc.status_code == 404, rc.content
        assert json.loads(rc.content)["code"] == "not_found"


# ──────────── 7: non-admin truthy on a foreign EXISTING job ────────────────


class TestNonAdminForeignStillForbidden:
    def test_non_admin_truthy_foreign_job_403_reads_message(self, db):
        """Ordinary key + truthy param on another user's job → the SAME 403
        the read surfaces return, byte-identical message."""
        me, raw = _partner(db)
        other = _partner(db, "_t_w933_other")
        parent = _parent_job(other[0], url="https://w933-na.example/products")
        running = _running_job(other[0], url="https://w933-nac.example/products")

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, parent.id, "1"), parent.id)
            assert r.status_code == 403, r.content
            body = json.loads(r.content)
            assert body["code"] == FORBIDDEN_BODY["code"]
            assert body["message"] == FORBIDDEN_BODY["message"]

            rc = _call("cancel_job", _cancel_req(raw, running.id, "1"), running.id)
            assert rc.status_code == 403, rc.content
            bodyc = json.loads(rc.content)
            assert bodyc["code"] == FORBIDDEN_BODY["code"]
            assert bodyc["message"] == FORBIDDEN_BODY["message"]
        assert disp.call_count == 0


# ── 8: ACCEPTED BREAKING CHANGE — non-admin truthy on their OWN job ────────


class TestOverSenderOwnJobBreakingChange:
    def test_non_admin_truthy_own_job_is_403(self, db):
        """THE DOCUMENTED SPEC CHANGE (R14 #11): today the param is IGNORED
        on writes (success); after D4 a truthy ``all_users`` from a key
        without admin powers is refused with 403 EVEN when the target job is
        the caller's own. Nothing is created or cancelled."""
        from scraper import models

        me, raw = _partner(db)
        own_parent = _parent_job(me, url="https://w933-own-r.example/products")
        own_running = _running_job(me, url="https://w933-own-c.example/products")
        before = _count()

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, own_parent.id, "1"), own_parent.id)
            assert r.status_code == 403, r.content
            body = json.loads(r.content)
            assert body["code"] == FORBIDDEN_BODY["code"]
            assert body["message"] == FORBIDDEN_BODY["message"]

            rc = _call("cancel_job", _cancel_req(raw, own_running.id, "1"), own_running.id)
            assert rc.status_code == 403, rc.content
            assert json.loads(rc.content)["code"] == FORBIDDEN_BODY["code"]
        assert disp.call_count == 0
        assert _count() == before
        own_running.refresh_from_db()
        assert own_running.status == models.ScrapeJob.STATUS_RUNNING
        own_parent.refresh_from_db()
        assert own_parent.status == models.ScrapeJob.STATUS_COMPLETED


# ───────────────────── 9: admin truthy on their OWN job ────────────────────


class TestAdminOwnJobStillSucceeds:
    def test_admin_truthy_own_job_succeeds(self, db):
        """The grammar passing on the caller's OWN job changes nothing about
        the happy path: admin restart of their own terminal job → 202 (child
        owned by them); admin cancel of their own running job → 200."""
        from scraper import models

        me, raw = _partner(db, admin=True)
        own_parent = _parent_job(me, url="https://w933-aown.example/products")
        own_running = _running_job(me, url="https://w933-aownc.example/products")

        with patch(DISPATCH_TARGET) as disp:
            r = _call("restart_job", _restart_req(raw, own_parent.id, "1"), own_parent.id)
            assert r.status_code == 202, r.content
            child = _get_job(json.loads(r.content)["job_id"])
            assert child.user_id == me.id
            assert disp.call_count == 1

            rc = _call("cancel_job", _cancel_req(raw, own_running.id, "1"), own_running.id)
            assert rc.status_code == 200, rc.content
        own_running.refresh_from_db()
        assert own_running.status == models.ScrapeJob.STATUS_CANCELLED


# ───────────────────────── shared lazy helpers ─────────────────────────────


def _count():
    from scraper import models

    return models.ScrapeJob.objects.count()


def _get_job(job_id):
    from scraper import models

    return models.ScrapeJob.objects.get(pk=job_id)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
