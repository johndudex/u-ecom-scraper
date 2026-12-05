"""[wave-90-hotfix] The deploy-ghost recovery action.

acks_late is off, so a celery restart mid-queue loses acked-but-unstarted
messages and leaves PENDING rows with a stale stamp — invisible to the
resume drain ("" filter), the redispatch sweep ("" filter), and the restart
flow (terminal-only). The ScrapeJobAdmin action `redispatch_ghosts` is the
explicit human recovery: dispatch_scrape_job stamps a FRESH id BEFORE
publish, so any orphan stale broker message dies at the wave-15 entry claim
instead of double-running.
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
from django.contrib.auth.models import User  # noqa: E402
from django.test import Client  # noqa: E402
from django.urls import reverse  # noqa: E402
from scraper.models import ScrapeJob  # noqa: E402


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser("ghost_admin", password="x")


@pytest.fixture
def admin_client(superuser):
    c = Client()
    c.force_login(superuser)
    return c


def _post_action(admin_client, pks):
    url = reverse("admin:scraper_scrapejob_changelist")
    data = {"action": "redispatch_ghosts", "_selected_action": [str(p) for p in pks]}
    return admin_client.post(url, data)


@pytest.mark.django_db
class TestGhostRedispatchAction:
    def test_ghost_gets_fresh_stamp_and_publish(self, admin_client, monkeypatch):
        import scraper.tasks as wt

        ghost = ScrapeJob.objects.create(
            url="https://g.com/p/1", product_url="https://g.com/p/1",
            status=ScrapeJob.STATUS_PENDING, celery_task_id="dead-msg-id",
        )
        published = []
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async",
            lambda *a, **k: published.append(k["task_id"]),
        )

        resp = _post_action(admin_client, [ghost.id])

        assert resp.status_code == 302
        assert len(published) == 1
        ghost.refresh_from_db()
        # fresh stamp OVERWRITES the stale one — keystone overwrite semantics
        assert ghost.celery_task_id == published[0]
        assert ghost.celery_task_id != "dead-msg-id"

    def test_skips_non_pending_rows(self, admin_client, monkeypatch):
        import scraper.tasks as wt

        running = ScrapeJob.objects.create(
            url="https://r.com/p/1", product_url="https://r.com/p/1",
            status=ScrapeJob.STATUS_RUNNING, celery_task_id="live-id",
        )
        published = []
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async",
            lambda *a, **k: published.append(k["task_id"]),
        )

        resp = _post_action(admin_client, [running.id])

        assert resp.status_code == 302
        assert published == []  # never touches a live row
        running.refresh_from_db()
        assert running.celery_task_id == "live-id"

    def test_publish_failure_leaves_row_untouched(self, admin_client, monkeypatch):
        import scraper.tasks as wt

        ghost = ScrapeJob.objects.create(
            url="https://x.com/p/1", product_url="https://x.com/p/1",
            status=ScrapeJob.STATUS_PENDING, celery_task_id="stale",
        )

        def boom(*a, **k):
            raise ConnectionError("broker down")

        monkeypatch.setattr(wt.run_scrape_task, "apply_async", boom)

        resp = _post_action(admin_client, [ghost.id])

        assert resp.status_code == 302  # action raises nothing
        ghost.refresh_from_db()
        # dispatch_scrape_job's own failure path reverted the stamp to ""
        assert ghost.celery_task_id == ""

    def test_mixed_selection_only_pending_fired(self, admin_client, monkeypatch):
        import scraper.tasks as wt

        ghost = ScrapeJob.objects.create(
            url="https://m.com/p/1", product_url="https://m.com/p/1",
            status=ScrapeJob.STATUS_PENDING, celery_task_id="stale-m",
        )
        done = ScrapeJob.objects.create(
            url="https://m.com/p/2", product_url="https://m.com/p/2",
            status=ScrapeJob.STATUS_COMPLETED, product_count=3,
        )
        published = []
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async",
            lambda *a, **k: published.append(k["task_id"]),
        )

        resp = _post_action(admin_client, [ghost.id, done.id])

        assert resp.status_code == 302
        assert len(published) == 1
        ghost.refresh_from_db()
        assert ghost.celery_task_id == published[0]
