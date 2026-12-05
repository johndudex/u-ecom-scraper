"""[wave-88] The Django-admin untick is a first-class lock-lift door.

2026-12-05 prod incident: the Dec-04 maintenance lock was lifted by editing
the singleton in Django admin — a path that neither appended a
MaintenanceLockEvent (audit hole) nor called ``resume_maintenance_held_jobs``
(drain hole). 31 held jobs sat PENDING for ~23h with the pristine
"never dispatched" signature while dispatch worked fine for NEW intake.

This file pins the parity contract: an admin save that flips ``enabled``
must behave exactly like the toggle view (views.py intake_maintenance) —
event appended BEFORE the mutation (authorship survives), singleton's
``updated_by`` set to the acting admin, and a True→False lift drains every
held row. Saves that don't flip the flag are no-ops (no event spam).
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.test import Client  # noqa: E402
from django.urls import reverse  # noqa: E402
from scraper.models import (  # noqa: E402
    MaintenanceLock,
    MaintenanceLockEvent,
    ScrapeJob,
)


def _make_held(url="https://a.com/p/1"):
    """A row the lock held: PENDING, pristine never-dispatched signature."""
    return ScrapeJob.objects.create(url=url, product_url=url)


def _admin_post(admin_client, enabled, reason=""):
    """POST the MaintenanceLock admin change form like a real untick."""
    from scraper.models import MaintenanceLock

    row = MaintenanceLock.load()
    url = reverse("admin:scraper_maintenancelock_change", args=[row.pk])
    resp = admin_client.post(
        url,
        {"enabled": "on" if enabled else "", "reason": reason,
         "updated_by": "",
         # the MaintenanceLockEventInline rides the change form — its
         # ManagementForm data must be present or the POST errors out
         "events-TOTAL_FORMS": "0", "events-INITIAL_FORMS": "0",
         "events-MIN_NUM_FORMS": "0", "events-MAX_NUM_FORMS": "1000"},
    )
    assert resp.status_code == 302, (
        f"admin POST returned {resp.status_code} (form re-render = errors): "
        + " | ".join(
            seg.strip()
            for seg in __import__("re").findall(
                r'<ul class="errorlist[^"]*"[^>]*>(.*?)</ul>',
                resp.content.decode("utf-8"),
                __import__("re").S,
            )
        )[:600]
    )
    return resp


@pytest.fixture
def lock(db):
    from scraper.models import MaintenanceLock

    row = MaintenanceLock.load()
    row.enabled = False
    row.reason = ""
    row.save(update_fields=["enabled", "reason", "updated_at"])
    return row


@pytest.fixture
def superuser(db):
    from django.contrib.auth.models import User

    return User.objects.create_superuser("maint_admin", password="x")


@pytest.fixture
def admin_client(superuser):
    c = Client()
    c.force_login(superuser)
    return c


@pytest.fixture
def lock_on(db):
    from scraper.models import MaintenanceLock

    row = MaintenanceLock.load()
    row.enabled = True
    row.reason = "deploy window"
    row.save(update_fields=["enabled", "reason", "updated_at"])
    return row


@pytest.mark.django_db
class TestAdminLiftDrains:
    def test_admin_untick_drains_held_rows(self, admin_client, lock_on, monkeypatch):
        import scraper.tasks as wt

        held = _make_held()
        published = []
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async",
            lambda *a, **k: published.append(k["task_id"]),
        )

        resp = _admin_post(admin_client, enabled=False)

        # The admin change view redirects on success (302). Pre-wave-88 this
        # POST saved fine but held rows stayed held — the drain hole.
        assert resp.status_code == 302
        assert published, "admin untick must drain held rows (parity with toggle view)"
        held.refresh_from_db()
        assert held.celery_task_id  # stamped before publish (keystone)
        assert MaintenanceLock.load().enabled is False

    def test_admin_untick_appends_lift_event_with_author(
        self, admin_client, superuser, lock_on
    ):
        from django.contrib.auth.models import User

        actor = User.objects.get(username="maint_admin")
        assert actor.is_superuser

        _admin_post(admin_client, enabled=False, reason="lifted via admin")

        events = MaintenanceLockEvent.objects.order_by("-id")
        assert events.exists(), "admin untick must append an audit event"
        latest = events.first()
        assert latest.enabled is False
        assert latest.updated_by_id == actor.id
        assert latest.reason == "lifted via admin"

    def test_admin_enable_appends_event_and_sets_updated_by(
        self, admin_client, superuser, lock
    ):
        _admin_post(admin_client, enabled=True, reason="pre-deploy hold")

        row = MaintenanceLock.load()
        assert row.enabled is True
        assert row.updated_by_id == superuser.id  # truthful display parity
        assert row.reason == "pre-deploy hold"
        latest = MaintenanceLockEvent.objects.order_by("-id").first()
        assert latest is not None and latest.enabled is True

    def test_noop_save_writes_no_event(self, admin_client, lock):
        """Saving the form without flipping ``enabled`` is not a toggle —
        no audit row, no drain attempt (event spam would bury the trail)."""
        before = MaintenanceLockEvent.objects.count()

        _admin_post(admin_client, enabled=False)  # lock already off

        assert MaintenanceLockEvent.objects.count() == before

    def test_admin_drain_respects_never_dispatched_signature(
        self, admin_client, lock_on, monkeypatch
    ):
        """Only held rows drain: a running or queued row is never touched —
        the admin door must be as surgical as the toggle-view door."""
        import scraper.tasks as wt

        running = _make_held(url="https://b.com/p/1")
        running.status = ScrapeJob.STATUS_RUNNING
        running.celery_task_id = "live-task"
        running.save(update_fields=["status", "celery_task_id"])

        held = _make_held(url="https://c.com/p/1")
        published = []
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async",
            lambda *a, **k: published.append(k["task_id"]),
        )

        _admin_post(admin_client, enabled=False)

        running.refresh_from_db()
        assert running.celery_task_id == "live-task"  # untouched
        held.refresh_from_db()
        assert held.celery_task_id  # the held row DID drain
