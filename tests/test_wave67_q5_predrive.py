"""[wave-67 Q5] Pre-graph auto re-drive — dead-child re-queue, cap 2.

Plan line: "Q5 pre-graph auto re-drive (1396: child died seconds after claim,
0 logs, 3.5h queue wasted). Liveness=absent (no session logs/checkpoint) →
re-queue PENDING instead of FAILED; cap 2 then honest FAILED (2-strikes).
Structurally safe: zero nodes ran = no corruption; OOM-from-own-catalog
impossible pre-graph. Precedes the lock-held skip."

The wave-55 pre-graph fast-fail arm (RUNNING + started_at NULL + zero logs +
task provably absent) stays the DETECTOR; Q5 changes its VERDICT for the
first two deaths: re-queue PENDING + re-dispatch. The T1 worker-alive beat
(first beat synchronous at claim) is the extra belt — a fresh beat means a
live child, which the celery inspect cannot see between claim and stamp.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_q5_predrive.py -q'
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

pytest.importorskip("scraper.tasks")


def _make_claimed_job(minutes_ago=30, task_id="t-q5", redrive_count=0):
    """A claimed-but-never-started row: RUNNING, started_at NULL, no logs,
    past the 300s pre-graph grace."""
    from django.utils import timezone
    from scraper.models import ScrapeJob

    job = ScrapeJob.objects.create(
        url="https://example.com/collections/jackets",
        status=ScrapeJob.STATUS_RUNNING,
        celery_task_id=task_id,
    )
    ScrapeJob.objects.filter(pk=job.pk).update(
        created_at=timezone.now() - timezone.timedelta(minutes=minutes_ago),
        redrive_count=redrive_count,
    )
    job.refresh_from_db()
    return job


@pytest.fixture(autouse=True)
def _quiet_watchdog(monkeypatch):
    """No broker/browser touches; provably-absent child; no live beat; no
    execution lock; dispatch recorded, not published."""
    import scraper.tasks as wt

    revocations = []
    monkeypatch.setattr(
        "celery.current_app.control.revoke",
        lambda task_id, terminate=False, signal=None, **kw: revocations.append(
            task_id
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "agents.tools.browser_http.cancel_scrape",
        lambda job_id: {"requested": True, "flagged": []},
        raising=False,
    )
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(wt, "_task_liveness", lambda task_id: "absent")
    monkeypatch.setattr(wt, "_worker_alive_recent", lambda job_id: False)

    class _FakeLock:
        def is_held(self, job_id):
            return False

    monkeypatch.setattr(wt, "JobExecutionLock", _FakeLock)

    dispatched = []
    monkeypatch.setattr(wt, "dispatch_scrape_job", lambda jid, **kw: dispatched.append(jid))
    yield SimpleNamespace(revocations=revocations, dispatched=dispatched)


def _run_watchdog():
    import scraper.tasks as wt

    wt.cleanup_stuck_jobs.__wrapped__()


class TestQ5PreGraphRedrive:
    @pytest.mark.django_db
    def test_dead_child_with_capacity_requeues_pending(self, _quiet_watchdog):
        """First pre-graph death: PENDING again, counter bumped, stale task id
        cleared, re-dispatched — NOT failed."""
        from scraper.models import ScrapeJob

        job = _make_claimed_job()
        _run_watchdog()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert job.redrive_count == 1
        assert job.celery_task_id == "", "stale id must clear"
        assert "re-drive" in (job.error_message or "")
        assert _quiet_watchdog.dispatched == [job.id]
        assert "t-q5" in _quiet_watchdog.revocations
        assert job.completed_at is None

    @pytest.mark.django_db
    def test_cap_exhausted_fails_honestly(self, _quiet_watchdog):
        """cap-2 means 2: a third pre-graph death takes the honest fast-fail
        (wave-55 M7's verdict, now labeled re-drives exhausted)."""
        from scraper.models import ScrapeJob

        job = _make_claimed_job(redrive_count=2)
        _run_watchdog()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED
        assert "re-drives" in (job.error_message or "")
        assert _quiet_watchdog.dispatched == [], "a failed job is not re-driven"

    @pytest.mark.django_db
    def test_fresh_worker_alive_beat_blocks_the_redrive(self, _quiet_watchdog, monkeypatch):
        """[T1 belt] A fresh worker-alive beat = a live child the celery
        inspect can't see between claim and stamp (the 1222 shape) — the row
        is kept, not re-driven."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setattr(wt, "_worker_alive_recent", lambda job_id: True)
        job = _make_claimed_job(minutes_ago=1)
        _run_watchdog()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING
        assert _quiet_watchdog.dispatched == []

    @pytest.mark.django_db
    def test_execution_lock_held_still_skips_before_any_verdict(
        self, _quiet_watchdog, monkeypatch
    ):
        """[order pin] Q5 sits BEFORE the lock-held skip in detection but the
        held-lock guard still owns a row whose lock hasn't expired — a
        ≤TTL-stale key is never a re-drive signal."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        class _HeldLock:
            def is_held(self, job_id):
                return True

        monkeypatch.setattr(wt, "JobExecutionLock", _HeldLock)
        job = _make_claimed_job(redrive_count=2)
        _run_watchdog()
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING

    @pytest.mark.django_db
    def test_redrive_loss_of_race_is_not_a_crash(self, _quiet_watchdog, monkeypatch):
        """A concurrent transition (row no longer RUNNING when the atomic
        sweep fires) skips the re-drive without crashing the watchdog."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = _make_claimed_job()
        # force ONLY the re-drive's atomic update to affect zero rows (its
        # filter is the only one carrying BOTH id and status kwargs)
        real_filter = wt.ScrapeJob.objects.filter

        def zero_redrive_filter(*a, **kw):
            qs = real_filter(*a, **kw)
            if "id" in kw and "status" in kw:
                return qs.none()
            return qs

        monkeypatch.setattr(wt.ScrapeJob.objects, "filter", zero_redrive_filter)
        _run_watchdog()  # must not raise
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING
        assert _quiet_watchdog.dispatched == []

    def test_redrive_count_field_exists_with_zero_default(self):
        from scraper.models import ScrapeJob

        field = ScrapeJob._meta.get_field("redrive_count")
        assert field.get_default() == 0

    def test_graph_start_resets_the_counter_same_atomic_update(self):
        """[pin] The reset rides the started_at stamp's atomic UPDATE (one
        extra field, zero queries): reaching graph start proves the dispatch
        path works, so the pre-graph counter's job is done."""
        src = open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ).read()
        i_stamp = src.index("started_at=_started_at")
        block = src[i_stamp : i_stamp + 300]
        assert "redrive_count=0" in block, (
            "graph-start stamp must reset the pre-graph re-drive counter"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
