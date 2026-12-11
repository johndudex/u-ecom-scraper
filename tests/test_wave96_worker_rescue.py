"""[wave-96 B1+B2] WorkerLost auto-rescue + heartbeat RSS — contract tests.

B1 (plan §3.4): a prefork child SIGKILL (container OOM) used to strand the
row FAILED with "re-drive manually" — jobs 2625/2630 sat there for hours.
The ``task_failure`` handler now auto-rescues matching deaths:

- shape gate (C1): ONLY ``run_scrape_task`` deaths whose exception is
  billiard's ``WorkerLostError``; ``resume_scrape_task`` deaths (approval
  continuation, owned by the stuck-approved watchdog) and
  ``TimeLimitExceeded`` (the job genuinely overran) keep today's
  finalize-FAILED behavior;
- poison cap: rescue only while ``redispatch_count < WORKER_LOST_RESCUE_MAX``
  (env, default 1 — the counter is shared with the provider resumer's
  PROVIDER_REDRIVE_MAX, verified conservative-correct); exhausted → FAILED
  WITH the ``[WORKER-LOST-OOM]`` / ``failure_class=worker_oom`` tokens (the
  operator's "this OOMed before" signal) + "rescue budget exhausted";
- lock-respecting countdown (C2): re-publish after
  ``360 + (job_id % 10) * 30`` seconds — strictly above the 300s exec-lock
  TTL (the dead child's owner token is unknowable in the worker parent, so
  an explicit ``JobExecutionLock.release`` is impossible; the countdown
  floor guarantees the SETNX key expired before re-entry) with a
  deterministic per-job jitter so a synchronized N-way OOM re-peak does not
  re-form at t+360 exactly;
- kill switch (C6): ``WORKER_LOST_RESCUE=0`` restores the wave-14 behavior
  byte-for-byte — the tokens appear NOWHERE.

BL2: the rescue countdown is a PUBLISH OPTION. ``dispatch_scrape_job`` gains
an explicit ``countdown: int = 0`` parameter that never leaks into the
published task kwargs (a naive kwarg would TypeError inside
``run_scrape_task`` at execution, stranding the row PENDING with a stamped
id — invisible to the wave-15 sweep).

B2 (plan §3.5b): the ``[WORKER-ALIVE]`` heartbeat gains ``rss %s`` read from
/proc/self/status ``VmRSS`` (tolerant: unreadable → "?"), keeping the stable
``child alive (pid`` substring (no downstream parser exists — grep-verified).

Run from repo root:
    PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave96_worker_rescue.py -v
"""

from __future__ import annotations

import io
import logging
import os
import sys
import threading
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

try:
    from billiard.exceptions import TimeLimitExceeded as _BilliardTimeLimit
    from billiard.exceptions import WorkerLostError as _BilliardWorkerLost
except ImportError:  # pragma: no cover — billiard is a hard celery dependency
    _BilliardWorkerLost = None
    _BilliardTimeLimit = None


RUN_SENDER = "scraper.tasks.run_scrape_task"
RESUME_SENDER = "scraper.tasks.resume_scrape_task"


@pytest.fixture(autouse=True)
def _quiet_finalize(monkeypatch):
    """_finalize_job_failed recycles DB connections (F4) — under pytest that
    closes the TEST's transactional connection. Neutralize, like wave-14."""
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


@pytest.fixture(autouse=True)
def _rescue_env_defaults(monkeypatch):
    """Ambient operator env must not decide test outcomes: rescue ON (kill
    switch unset) and the poison cap at its default unless a test says
    otherwise."""
    monkeypatch.delenv("WORKER_LOST_RESCUE", raising=False)
    monkeypatch.delenv("WORKER_LOST_RESCUE_MAX", raising=False)


def _death_detail(exc) -> str:
    """Mirror the handler's detail derivation, independently written."""
    detail = f"{type(exc).__name__}: {exc}"
    exitcode = getattr(exc, "exitcode", None)
    if exitcode is not None:
        detail += f" (exitcode={exitcode})"
    return detail


def _make_running_job(**kw):
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url=kw.pop("url", "https://rescue.example.com/p/1"),
        status=ScrapeJob.STATUS_RUNNING,
        **kw,
    )


def _fire_death(job, exc, sender=RUN_SENDER):
    import scraper.tasks as wt

    wt._on_task_process_death(
        sender=SimpleNamespace(name=sender),
        task_id="dead-beef",
        args=[job.id],
        exception=exc,
    )


# ─── B1: the rescue itself ───────────────────────────────────────────────────


@pytest.mark.django_db
class TestWorkerLostRescue:
    def test_workerlost_rescues_once(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        exc = _BilliardWorkerLost(-9)
        _fire_death(job, exc)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING, (
            "the rescue must flip the row back to PENDING, not finalize FAILED"
        )
        assert job.redispatch_count == 1
        assert job.completed_at is None, (
            "the W93.1-5 latch invariant: a non-terminal re-stamp clears completed_at"
        )
        msg = job.error_message or ""
        assert "[WORKER-LOST-OOM]" in msg
        assert "failure_class=worker_oom" in msg
        assert "WorkerLostError" in msg
        assert dispatched == [(job.id, {})] or len(dispatched) == 1
        jid, kw = dispatched[0]
        assert jid == job.id
        assert 360 <= kw["countdown"] <= 630
        assert kw["countdown"] == 360 + (job.id % 10) * 30, "C2 exact jitter"
        assert kw["rescrape"] is False  # no complete Site → full build

    def test_rescue_countdown_jitter_bounds_and_formula(self):
        import scraper.tasks as wt

        buckets = set()
        for jid in range(1, 400):
            c = wt._worker_lost_rescue_countdown(jid)
            assert 360 <= c <= 630, jid
            assert c == 360 + (jid % 10) * 30, jid
            buckets.add(c)
        assert len(buckets) == 10, "all ten jitter buckets must be reachable"
        # The floor is a hard invariant: strictly above the 300s exec-lock
        # TTL so the dead child's SETNX key has expired before re-entry.
        assert min(buckets) > 300

    def test_resume_sender_never_rescued(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        _fire_death(job, _BilliardWorkerLost(-9), sender=RESUME_SENDER)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED, (
            "C1: resume deaths keep the watchdog-owned finalize semantics"
        )
        msg = job.error_message or ""
        assert "re-drive manually" in msg, "legacy finalize, unchanged"
        assert "[WORKER-LOST-OOM]" not in msg
        assert "failure_class=worker_oom" not in msg
        assert job.redispatch_count == 0
        assert dispatched == []

    def test_timelimit_never_rescued(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        _fire_death(job, _BilliardTimeLimit("hard time limit"))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED, (
            "a hard time_limit death genuinely overran — never auto-rescued"
        )
        msg = job.error_message or ""
        assert "[WORKER-LOST-OOM]" not in msg
        assert "re-drive manually" in msg
        assert job.redispatch_count == 0
        assert dispatched == []

    def test_env_off_is_byte_identical(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("WORKER_LOST_RESCUE", "0")
        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        exc = _BilliardWorkerLost(-9)
        _fire_death(job, exc)

        job.refresh_from_db()
        detail = _death_detail(exc)
        expected = (
            f"Worker child process died mid-job ({detail}). This class means "
            f"the celery worker's child was SIGKILLed — almost always "
            f"container memory pressure (OOM) or the "
            f"{wt._RUN_TASK_TIME_LIMIT}s hard time limit. No Python ran "
            f"after the kill, so no phase could finalize. Failed by the "
            f"task-failure handler; acks_late=False means no redelivery — "
            f"re-drive manually."
        )
        assert job.status == ScrapeJob.STATUS_FAILED
        assert job.error_message == expected, (
            "C6: kill switch must restore the wave-14 message byte-for-byte"
        )
        assert "[WORKER-LOST-OOM]" not in (job.error_message or "")
        assert "failure_class" not in (job.error_message or "")
        assert job.redispatch_count == 0
        assert dispatched == []

    def test_poison_cap_blocks_second_rescue(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        ScrapeJob.objects.filter(pk=job.pk).update(redispatch_count=1)
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED
        msg = job.error_message or ""
        # The operator-facing honest terminal: tokens PRESENT (unlike the
        # kill-switch path) + exhausted wording.
        assert "[WORKER-LOST-OOM]" in msg
        assert "failure_class=worker_oom" in msg
        assert "rescue budget exhausted" in msg
        assert dispatched == []

    def test_poison_cap_env_raises_budget(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("WORKER_LOST_RESCUE_MAX", "2")
        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        ScrapeJob.objects.filter(pk=job.pk).update(redispatch_count=1)
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert job.redispatch_count == 2
        assert len(dispatched) == 1

    def test_poison_cap_env_garbage_falls_to_default(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv("WORKER_LOST_RESCUE_MAX", "not-a-number")
        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        ScrapeJob.objects.filter(pk=job.pk).update(redispatch_count=1)
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED, (
            "garbage env must not widen the budget past the default 1"
        )
        assert "rescue budget exhausted" in (job.error_message or "")
        assert dispatched == []

    def test_watchdog_failed_row_never_rescued(self, monkeypatch):
        """The watchdog stamps FAILED before revoke — a row it already owns
        must not be rescued (RUNNING-only gate, kept strictly as-is)."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        ScrapeJob.objects.filter(pk=job.pk).update(
            status=ScrapeJob.STATUS_FAILED,
            error_message="watchdog got here first",
            completed_at=None,
        )
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_FAILED
        assert job.error_message == "watchdog got here first"
        assert dispatched == []

    def test_cancelled_row_never_rescued(self, monkeypatch):
        """UI cancel stamps CANCELLED before revoke — never rescued."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        ScrapeJob.objects.filter(pk=job.pk).update(
            status=ScrapeJob.STATUS_CANCELLED,
            error_message="cancelled by user",
            completed_at=None,
        )
        _fire_death(job, _BilliardWorkerLost(-9))

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_CANCELLED
        assert job.error_message == "cancelled by user"
        assert dispatched == []

    def test_claim_loss_leaves_row_to_new_owner(self, monkeypatch):
        """A row that left RUNNING between the handler's read and the rescue
        UPDATE (cancel/watchdog stamp-before-revoke) is owned by whoever
        flipped it: the rowcount claim must skip it untouched, no dispatch."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        dispatched = []
        monkeypatch.setattr(
            wt,
            "dispatch_scrape_job",
            lambda jid, **kw: dispatched.append((jid, kw)),
        )

        job = _make_running_job()
        # Simulate the death→rescue race: the handler's snapshot says
        # RUNNING, the row has since been stamped CANCELLED by the UI.
        stale = ScrapeJob.objects.get(pk=job.pk)
        ScrapeJob.objects.filter(pk=job.pk).update(
            status=ScrapeJob.STATUS_CANCELLED,
            error_message="cancelled by user",
        )
        wt._rescue_or_refuse_worker_lost(stale, "WorkerLostError: -9")

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_CANCELLED
        assert job.error_message == "cancelled by user"
        assert job.redispatch_count == 0
        assert dispatched == []


# ─── BL2: countdown is a publish option, never a task kwarg ─────────────────


@pytest.mark.django_db
class TestDispatchCountdownOption:
    def _fake_apply(self, seen):
        def fake_apply(*args, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(id=kwargs["task_id"])

        return fake_apply

    def test_dispatch_never_leaks_countdown_into_task_kwargs(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(url="https://example.com/p/1")
        seen = {}
        monkeypatch.setattr(wt.run_scrape_task, "apply_async", self._fake_apply(seen))
        wt.dispatch_scrape_job(job.id, countdown=420, rescrape=False)

        assert seen["kwargs"] == {"rescrape": False}, (
            "BL2: the published task kwargs must NEVER contain 'countdown' — "
            "it would TypeError inside run_scrape_task at execution"
        )
        assert "countdown" not in seen["kwargs"]
        assert seen["countdown"] == 420, "countdown rides the publish options"
        job.refresh_from_db()
        assert job.celery_task_id == seen["task_id"], (
            "stamp-before-publish contract intact"
        )

    def test_legacy_dispatch_publishes_byte_identical(self, monkeypatch):
        """Every existing caller is unchanged: no countdown kwarg → no
        countdown option at all (default 0 = today byte-for-byte)."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(url="https://example.com/p/2")
        seen = {}
        monkeypatch.setattr(wt.run_scrape_task, "apply_async", self._fake_apply(seen))
        wt.dispatch_scrape_job(job.id)

        assert seen["kwargs"] == {}
        assert "countdown" not in seen, "legacy callers must not grow a publish option"
        assert seen["args"] == (job.id,)

    def test_countdown_reaches_micro_route_branch(self, monkeypatch):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(url="https://example.com/p/3")
        seen = {}
        monkeypatch.setattr(wt.run_scrape_task, "apply_async", self._fake_apply(seen))
        monkeypatch.setattr(wt, "route_queue_for_job", lambda *a, **k: wt.MICRO_QUEUE)
        wt.dispatch_scrape_job(job.id, countdown=630, rescrape=False)

        assert seen["queue"] == wt.MICRO_QUEUE
        assert seen["countdown"] == 630, "both apply_async branches honor it"
        assert seen["kwargs"] == {"rescrape": False}


# ─── B2: child RSS in the heartbeat ──────────────────────────────────────────


class TestHeartbeatRss:
    def test_heartbeat_logs_rss_field(self, caplog, monkeypatch):
        import scraper.tasks as wt

        monkeypatch.setattr(wt, "_child_rss_kb", lambda: "12345")
        beats = []
        monkeypatch.setattr(wt, "_write_worker_alive", lambda jid: beats.append(jid))
        stop = threading.Event()
        stop.set()  # first beat fires synchronously, then the wait returns
        with caplog.at_level(logging.INFO, logger="scraper.tasks"):
            wt._worker_alive_loop(4242, stop)

        assert beats == [4242], "exactly one beat for an already-set stop"
        alive = [r for r in caplog.records if "[WORKER-ALIVE]" in r.getMessage()]
        assert len(alive) == 1
        text = alive[0].getMessage()
        assert "child alive (pid" in text, "stable substring kept"
        assert "rss 12345" in text

    def test_rss_reader_parses_proc_status(self, monkeypatch):
        import scraper.tasks as wt

        fake = io.StringIO(
            "Name:\tpython3\nUid:\t0\t0\t0\t0\nVmRSS:\t  123456 kB\nThreads:\t12\n"
        )

        def fake_open(path, *a, **k):
            assert path == "/proc/self/status"
            return fake

        monkeypatch.setattr("builtins.open", fake_open)
        assert wt._child_rss_kb() == "123456"

    def test_rss_reader_tolerant_open_raises(self, monkeypatch):
        import scraper.tasks as wt

        def boom(*a, **k):
            raise FileNotFoundError("/proc/self/status")

        monkeypatch.setattr("builtins.open", boom)
        assert wt._child_rss_kb() == "?"

    def test_rss_reader_tolerant_garbage(self, monkeypatch):
        import scraper.tasks as wt

        monkeypatch.setattr(
            "builtins.open",
            lambda *a, **k: io.StringIO("Name:\tpython3\nThreads:\t12\n"),
        )
        assert wt._child_rss_kb() == "?"

    def test_rss_reader_tolerant_unparsable_line(self, monkeypatch):
        import scraper.tasks as wt

        monkeypatch.setattr(
            "builtins.open",
            lambda *a, **k: io.StringIO("VmRSS:\n"),
        )
        assert wt._child_rss_kb() == "?"

    @pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="no /proc here")
    def test_rss_reader_real_proc(self):
        import scraper.tasks as wt

        val = wt._child_rss_kb()
        assert val != "?"
        assert val.isdigit() and int(val) > 0

    def test_stable_substring_and_helper_exist(self):
        src = open(os.path.join(ROOT, "webapp", "scraper", "tasks.py")).read()
        assert "child alive (pid" in src, "stable heartbeat substring"
        assert "_child_rss_kb" in src
        assert "VmRSS" in src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
