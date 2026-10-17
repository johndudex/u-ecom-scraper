"""[wave-67 T1] Receipt telemetry: claimed_at + worker-child heartbeat + gaps.

RCA: ``started_at`` lags the task receipt by 8-51min on ≥10 of the 160-job
window — the claim→graph gap (sibling checks, requeue retries, graph build) is
invisible to every watchdog and postmortem. Plan line: "``claimed_at`` at task
receipt (started_at lags first log by 8-51min on ≥10 jobs); worker-child
heartbeat line every 60s (feeds Q1's watchdog — reads lease/heartbeat state,
NOT stamps); silent-gap boundaries logged."

Design:
- ``claimed_at`` rides the ATOMIC claim UPDATE in ``run_scrape_task`` (and the
  resume task's RUNNING write) — no extra query, stamped at true receipt.
- ``_worker_alive_loop`` is a SEPARATE 60s-cadence daemon (the exec-lock renew
  stays at its L1-reviewed 90s): each beat writes a Redis liveness key
  (``scraper:worker-alive:{job_id}``, TTL 180s — Q1's watchdog reads STATE)
  and a ``[WORKER-ALIVE]`` log line. First beat is synchronous at t=0.
- ``_log_silent_gap`` fires right after the graph's started_at stamp and logs
  the claim→graph boundary explicitly.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_t1_receipt_telemetry.py -q'
"""
from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

tasks_mod = pytest.importorskip("scraper.tasks")

SLUG = "t1-telemetry-example-com"


def _make_job(**kw):
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url=kw.pop("url", "https://example.com/p/1"),
        **kw,
    )


def _run_task(job_id, task_id=None):
    """Call run_scrape_task's raw body with a stubbed bound self (wave-15 idiom)."""
    fake_self = SimpleNamespace(
        request=SimpleNamespace(id=task_id),
        retry=Mock(),
    )
    calls = {"graph": 0}

    def _fake_graph(job, rescrape=False, force_full=False):
        calls["graph"] += 1

    orig_graph = tasks_mod._run_graph_job
    tasks_mod._run_graph_job = _fake_graph
    try:
        tasks_mod.run_scrape_task.__wrapped__.__func__(fake_self, job_id)
    finally:
        tasks_mod._run_graph_job = orig_graph
    return calls


@pytest.fixture()
def _fake_exec_lock(monkeypatch):
    """Deterministic lock: leftover `scraper:job-exec-lock:*` keys from other
    suites' runs (TTL 300s in the shared container Redis) must not make the
    claim path take the duplicate-dispatch skip."""

    class _FakeLock:
        def acquire(self, job_id, owner):
            return True

        def renew(self, job_id, owner):
            return True

        def release(self, job_id, owner):
            return None

    monkeypatch.setattr(tasks_mod, "JobExecutionLock", _FakeLock)


@pytest.fixture(autouse=True)
def _quiet_finalize(monkeypatch):
    """_finalize_job_failed recycles DB connections (F4) — under pytest that
    closes the TEST's transactional connection. Neutralize, like wave-15."""
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


class TestClaimedAt:
    @pytest.mark.django_db
    def test_field_declared_nullable(self):
        from scraper.models import ScrapeJob

        field = ScrapeJob._meta.get_field("claimed_at")
        assert field.null and field.blank

    @pytest.mark.django_db
    def test_receipt_claim_stamps_claimed_at(self, _fake_exec_lock):
        """The claim UPDATE is the receipt — claimed_at rides it atomically."""
        from django.utils import timezone as tz

        from scraper.models import ScrapeJob

        job = _make_job()  # PENDING
        before = tz.now()
        _run_task(job.id, task_id="t1-task-a")
        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING
        assert job.claimed_at is not None, (
            "claimed_at must stamp at task receipt, not at graph start"
        )
        assert before - __import__("datetime").timedelta(seconds=5) <= job.claimed_at

    @pytest.mark.django_db
    def test_redelivery_with_same_id_refreshes_claimed_at(self, _fake_exec_lock):
        from django.utils import timezone as tz

        job = _make_job()
        _run_task(job.id, task_id="t1-task-b")
        first = job.refresh_from_db() or tz.now()
        # backdate via queryset update, then redeliver with the SAME task id
        from scraper.models import ScrapeJob

        ScrapeJob.objects.filter(pk=job.pk).update(
            claimed_at=tz.now() - tz.timedelta(minutes=9)
        )
        _run_task(job.id, task_id="t1-task-b")
        job.refresh_from_db()
        assert job.claimed_at > first - tz.timedelta(seconds=30), (
            "a same-id redelivery re-claims (wave-15 1.1) — receipt restamps"
        )

    @pytest.mark.django_db
    def test_foreign_id_on_running_row_does_not_restamp(self, _fake_exec_lock):
        from django.utils import timezone as tz

        job = _make_job()
        _run_task(job.id, task_id="t1-owner")
        old = tz.now() - tz.timedelta(minutes=9)
        from scraper.models import ScrapeJob

        ScrapeJob.objects.filter(pk=job.pk).update(claimed_at=old)
        _run_task(job.id, task_id="t1-rival")
        job.refresh_from_db()
        assert job.claimed_at == old, (
            "a rival task is skipped — it never claimed, never restamps"
        )


class TestWorkerAliveLoop:
    def test_beats_every_interval_first_beat_synchronous_then_stops(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(tasks_mod, "WORKER_ALIVE_INTERVAL_S", 0.01)
        beats = []
        stop = threading.Event()

        def _beat(job_id):
            beats.append(job_id)
            if len(beats) >= 3:
                stop.set()

        monkeypatch.setattr(tasks_mod, "_write_worker_alive", _beat)
        t0 = time.monotonic()
        tasks_mod._worker_alive_loop(7, stop)
        elapsed = time.monotonic() - t0
        assert beats == [7, 7, 7], (
            "first beat synchronous at t=0, then one per interval until stop"
        )
        assert elapsed < 5, "the loop must exit promptly once stopped"

    def test_write_worker_alive_sets_redis_key_with_ttl(self, monkeypatch):
        client = Mock()
        monkeypatch.setattr(
            tasks_mod._RedisSetnxStore,
            "from_broker_url",
            classmethod(lambda cls: SimpleNamespace(_client_ref=client)),
        )
        tasks_mod._write_worker_alive(9)
        assert client.set.call_count == 1
        args, kwargs = client.set.call_args
        assert args[0] == "scraper:worker-alive:9"
        assert kwargs.get("ex") == tasks_mod.WORKER_ALIVE_TTL_S

    def test_alive_write_failure_never_breaks_the_beat(self, monkeypatch):
        """A dead broker must not kill the heartbeat thread — log, continue."""
        client = Mock()
        client.set.side_effect = RuntimeError("broker down")
        monkeypatch.setattr(
            tasks_mod._RedisSetnxStore,
            "from_broker_url",
            classmethod(lambda cls: SimpleNamespace(_client_ref=client)),
        )
        tasks_mod._write_worker_alive(9)  # must not raise

    def test_spawned_at_both_entry_points_and_stopped(self):
        """Both task entries (dispatch + approval resume) run the alive thread
        and stop it on every exit path — like the L1 exec-lock heartbeat."""
        with open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ) as fh:
            src = fh.read()
        assert src.count("target=_worker_alive_loop") == 2, (
            "spawned at run_scrape_task AND the approval-resume entry"
        )
        assert src.count("_wa_stop.set()") >= 2, (
            "every spawn site stops the thread in its finally"
        )


class TestSilentGapBoundary:
    @pytest.mark.django_db
    def test_gap_logged_when_claimed_at_present(self, caplog):
        from django.utils import timezone as tz

        from scraper.models import ScrapeJob

        job = _make_job()
        ScrapeJob.objects.filter(pk=job.pk).update(
            claimed_at=tz.now() - tz.timedelta(seconds=95)
        )
        job.refresh_from_db()
        import logging

        with caplog.at_level(logging.INFO, logger="scraper.tasks"):
            tasks_mod._log_silent_gap(job)
        assert any(
            "[GRAPH-START]" in r.message and "95" in r.message
            for r in caplog.records
        ), "the claim→graph silent gap is logged with its duration"

    @pytest.mark.django_db
    def test_no_gap_line_when_never_claimed(self, caplog):
        import logging

        job = _make_job()
        with caplog.at_level(logging.INFO, logger="scraper.tasks"):
            tasks_mod._log_silent_gap(job)
        assert not any("[GRAPH-START]" in r.message for r in caplog.records)

    def test_helper_fires_after_the_started_at_stamp(self):
        """The boundary log lands AFTER the graph's RUNNING stamp (the stamp
        is the graph-start boundary; before it the gap is still open)."""
        with open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ) as fh:
            src = fh.read()
        i_stamp = src.index("started_at=_started_at")
        i_call = src.index("_log_silent_gap(job)")
        assert i_stamp < i_call, "gap logged after the stamp, not before"


class TestResumeReceipt:
    def test_resume_running_write_stamps_claimed_at(self):
        """Approval resumes are NEW tasks — their RUNNING write is a receipt
        too and must restamp claimed_at for the new generation."""
        with open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ) as fh:
            src = fh.read()
        # The resume's atomic RUNNING update lives in _resume_scrape_locked
        # (the receipt-claim for the new generation) — pin it verbatim and
        # confirm it sits inside the resume path.
        i_task = src.index("def resume_scrape_task")
        needle = (
            "status=ScrapeJob.STATUS_RUNNING,\n"
            "                    claimed_at=timezone.now(),"
        )
        i_upd = src.index(needle, i_task)
        assert src.index("def _resume_scrape_locked", i_task) < i_upd, (
            "the claimed_at stamp is the resume path's atomic RUNNING update"
        )
