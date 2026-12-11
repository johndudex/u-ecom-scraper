"""[wave-93.1 W93.1-5] Terminal-state latch — completed_at must not survive a
non-terminal (re)stamp.

Prod job 2647 (yeti acceptance, 2026-12-10) ended its graph walk at
21:36:21.434 and today reads ``state=inprogress / internal_status=pending /
completed_at set`` — a row stuck in the queue that every recovery arm
misreads: the partner projection renders it in-progress forever, the
redispatch sweep ignores a stamped id, the watchdog only reaps RUNNING rows,
and the retention reclaim treats the pending row as live work and defers the
VACUUM window indefinitely.

Root cause: every writer that SETS ``completed_at`` stamps a terminal status
atomically (verified across tasks/views/api/graph), but the reverse invariant
—"a non-terminal row never carries completed_at"— is enforced NOWHERE. The
non-terminal re-stamps (the beat resumers' park→pending promotes, the entry
claim, the graph RUNNING stamp, the resume claim) preserve a stale
completed_at, so any row that re-enters the lifecycle after a finalize
(park-class flip over a finalized row by the pk-only park arms, manual
re-dispatch of a latched row) carries the dead stamp into its new episode.

Fix under test: every non-terminal (re)stamp clears ``completed_at=None`` in
the same atomic UPDATE — mirroring the precedent ``_redrive_pre_graph_job``
already set (RUNNING→PENDING with completed_at=None). Each test seeds the
latch shape (non-terminal status + completed_at set) and asserts the stamp
does not survive the transition.
"""
from __future__ import annotations

import os
import sys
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
from django.utils import timezone  # noqa: E402

BH = "agents.tools.browser_http"


@pytest.fixture(autouse=True)
def _quiet_finalize(monkeypatch):
    """_finalize_job_failed recycles DB connections (F4) — under pytest that
    closes the TEST's transactional connection. Neutralize, like wave-14."""
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


class _FakeLock:
    """Stands in for JobExecutionLock: always acquires, never held."""

    def __init__(self, *a, **k):
        pass

    def acquire(self, job_id, owner=None):
        return True

    def release(self, job_id, owner=None):
        return None

    def is_held(self, job_id):
        return False

    def renew(self, job_id, owner=None):
        return True

    def clear(self, job_id):
        return None


class _FakeService:
    """Stands in for LangGraphService so the claim/stamp sites are reached
    without building the real graph."""

    last = None

    def __init__(self):
        self.built = 0
        self.streamed = []
        _FakeService.last = self

    def build_graph(self):
        self.built += 1
        return SimpleNamespace(get_state=lambda config: None)

    def get_thread_id(self, job_id):
        return f"thread-{job_id}"

    def get_config(self, job_id):
        return {"configurable": {}}

    def stream_graph(self, graph, initial_state, config, job):
        self.streamed.append(job.id)


def _latch_completed_at(job):
    """Seed the latch shape: whatever status the row carries, it also carries
    a completed_at from a prior episode (the prod-2647 shape)."""
    from scraper.models import ScrapeJob

    ScrapeJob.objects.filter(pk=job.pk).update(completed_at=timezone.now())
    job.refresh_from_db()
    assert job.completed_at is not None


# ─── 1. the dispatch entry claim (run_scrape_task) ───────────────────────────


class TestEntryClaimHeal:
    @pytest.mark.django_db
    def test_entry_claim_clears_latched_completed_at(self, monkeypatch):
        """A latched row (PENDING + completed_at from a prior episode) that is
        legitimately re-dispatched must have the dead stamp cleared by the
        claim, not carried into the new RUNNING episode."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p1",
            status=ScrapeJob.STATUS_PENDING,
            celery_task_id="",
        )
        _latch_completed_at(job)

        monkeypatch.setattr(
            wt, "_admission_gate", lambda j, rescrape=False: False
        )
        monkeypatch.setattr(wt, "JobExecutionLock", _FakeLock)
        captured = {}

        def _fake_lane(j, rescrape=False, force_full=False):
            row = ScrapeJob.objects.get(pk=j.id)
            captured["status"] = row.status
            captured["completed_at"] = row.completed_at
            raise RuntimeError("halt — capture taken")

        monkeypatch.setattr(wt, "_route_job_lane", _fake_lane)
        monkeypatch.setattr(wt, "_exec_heartbeat_loop", lambda *a, **k: None)
        monkeypatch.setattr(wt, "_worker_alive_loop", lambda *a, **k: None)

        fake_self = SimpleNamespace(
            request=SimpleNamespace(id="latch-task-1"), retry=Mock()
        )
        wt.run_scrape_task.__wrapped__.__func__(fake_self, job.id)

        assert captured["status"] == ScrapeJob.STATUS_RUNNING
        assert captured["completed_at"] is None, (
            "the entry claim must clear a stale completed_at — carrying it "
            "re-creates the prod-2647 latch (in-progress + completed_at set)"
        )


# ─── 2. the graph RUNNING stamp (_run_graph_job) ─────────────────────────────


class TestGraphStampHeal:
    @pytest.mark.django_db
    def test_graph_running_stamp_clears_latched_completed_at(self, monkeypatch):
        """_run_graph_job's own RUNNING stamp (the wave-55-guarded one) must
        also clear the stale stamp: it is the second choke point a latched row
        passes through on re-entry."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p2",
            status=ScrapeJob.STATUS_PENDING,
        )
        _latch_completed_at(job)

        monkeypatch.setattr(wt, "LangGraphService", _FakeService)
        monkeypatch.setattr(wt, "_finalize_job", lambda j: None)

        wt._run_graph_job(job)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING
        assert job.completed_at is None, (
            "the graph RUNNING stamp must clear a stale completed_at"
        )


# ─── 3. the resume claim (resume_scrape_task) ────────────────────────────────


class TestResumeClaimHeal:
    @pytest.mark.django_db
    def test_resume_claim_clears_latched_completed_at(self, monkeypatch):
        """A WAITING_APPROVAL row carrying a stale completed_at (e.g. an
        approval on a row a watchdog failed earlier) resumes RUNNING without
        the dead stamp."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p3",
            status=ScrapeJob.STATUS_WAITING_APPROVAL,
        )
        _latch_completed_at(job)

        captured = {}

        class _ProbeService(_FakeService):
            def build_graph(self):
                self.built += 1

                def _get_state(config):
                    row = ScrapeJob.objects.get(pk=job.id)
                    captured["status"] = row.status
                    captured["completed_at"] = row.completed_at
                    return SimpleNamespace(tasks=[])

                return SimpleNamespace(get_state=_get_state)

        monkeypatch.setattr(wt, "LangGraphService", _ProbeService)
        monkeypatch.setattr(wt, "JobExecutionLock", _FakeLock)

        # imported inside _resume_scrape_locked — patch the source module with
        # a real logging.Handler subclass (the code attaches it to the root
        # logger, so a bare Mock breaks on .level comparisons).
        import logging as _logging

        class _FakeLogHandler(_logging.StreamHandler):
            @classmethod
            def set_job_id(cls, job_id):
                return None

            @classmethod
            def clear_job_id(cls):
                return None

        monkeypatch.setattr("scraper.log_handler.RedisLogHandler", _FakeLogHandler)
        monkeypatch.setattr(wt, "_exec_heartbeat_loop", lambda *a, **k: None)
        monkeypatch.setattr(wt, "_worker_alive_loop", lambda *a, **k: None)

        wt.resume_scrape_task.__wrapped__(job.id, {"choice": "Yes"})

        assert captured["status"] == ScrapeJob.STATUS_RUNNING
        assert captured["completed_at"] is None, (
            "the resume claim must clear a stale completed_at"
        )


# ─── 4. the browser-park resumer promote ─────────────────────────────────────


class TestBrowserPromoteHeal:
    @pytest.mark.django_db
    def test_browser_resumer_promote_clears_latched_completed_at(
        self, settings, monkeypatch
    ):
        """A park-class row that ALSO carries completed_at (the latch feeder:
        a pk-only park arm flipped a finalized row) must be promoted to
        PENDING with the stamp cleared, so the re-driven episode starts clean
        instead of re-arming the prod-2647 shape."""
        from scraper import tasks as st
        from scraper.models import ScrapeJob

        settings.BROWSER_RESUME_ENABLED = True
        monkeypatch.setattr(f"{BH}.browser_service_strict_ok", lambda: True)
        monkeypatch.setattr(f"{BH}.BROWSER_RESUME_BATCH", 5)
        dispatched = []
        monkeypatch.setattr(
            st, "dispatch_scrape_job", lambda jid, **kw: dispatched.append(jid)
        )

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p4",
            status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE,
        )
        ScrapeJob.objects.filter(pk=job.pk).update(
            completed_at=timezone.now(),
            last_parked_at=time.time() - 60,
            parked_seconds=0,
        )

        st.resume_browser_unavailable_jobs()

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert dispatched == [job.id]
        assert job.completed_at is None, (
            "the browser-park promote must clear a stale completed_at"
        )


# ─── 5. the provider-park resumer promote ────────────────────────────────────


class TestProviderPromoteHeal:
    @pytest.mark.django_db
    def test_provider_resumer_promote_clears_latched_completed_at(
        self, monkeypatch
    ):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p5",
            status=ScrapeJob.STATUS_PROVIDER_DEAD,
        )
        ScrapeJob.objects.filter(pk=job.pk).update(
            completed_at=timezone.now(),
            last_parked_at=time.time() - 26 * 60,
            redispatch_count=0,
        )
        dispatched = []
        monkeypatch.setattr(
            wt, "dispatch_scrape_job", lambda jid, **kw: dispatched.append(jid)
        )

        wt.resume_provider_dead_jobs.__wrapped__()

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert job.redispatch_count == 1
        assert dispatched == [job.id]
        assert job.completed_at is None, (
            "the provider-park promote must clear a stale completed_at"
        )


# ─── 6. the admission-park re-probe promote ──────────────────────────────────


class TestAdmissionPromoteHeal:
    @pytest.mark.django_db
    def test_admission_resumer_promote_clears_latched_completed_at(
        self, monkeypatch
    ):
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.delenv("ADMISSION_RESUME_ENABLED", raising=False)
        monkeypatch.setattr(
            wt, "_parked_site_probe",
            lambda url, job_id=0, full=False: {
                "success": True, "method": "direct_http"
            },
        )
        dispatched = []
        monkeypatch.setattr(
            wt, "dispatch_scrape_job", lambda jid, **kw: dispatched.append(jid)
        )

        job = ScrapeJob.objects.create(
            url="https://latch.example.com/p6",
            status=ScrapeJob.STATUS_PARKED,
            error_message="[admission] walled",
        )
        ScrapeJob.objects.filter(pk=job.pk).update(
            completed_at=timezone.now(),
            last_parked_at=time.time() - 6 * 60,
        )

        wt.resume_parked_jobs.__wrapped__()

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_PENDING
        assert dispatched == [job.id]
        assert job.completed_at is None, (
            "the admission promote must clear a stale completed_at"
        )


class TestParkWritersExcludeTerminalRows:
    """[wave-93.1 follow-up, Agent C handoff] The two pk-only park writers
    (`park_job_for_browser_service` and `_park_provider_dead`'s update) can
    flip an ALREADY-TERMINAL row into a park status — the feeder into the
    W93.1-5 latch (a finalized row re-parked, then promoted pending with a
    stale completed_at). The park update must exclude terminal statuses."""

    @pytest.mark.django_db
    def test_browser_park_never_lands_on_a_terminal_row(self):
        from django.utils import timezone

        from scraper.models import ScrapeJob
        from agents.tools.browser_http import park_job_for_browser_service

        job = ScrapeJob.objects.create(
            url="https://example.com/p",
            status=ScrapeJob.STATUS_FAILED,
            error_message="finalized honestly",
            completed_at=timezone.now(),
            page_type="product",
            input_mode="url_list",
        )
        try:
            changed = park_job_for_browser_service(
                job.id, "browser_service unavailable"
            )
            job.refresh_from_db()
            assert changed is False, (
                "RED [R-N1 follow-up]: a TERMINAL row was re-parked — the "
                "pk-only update must exclude terminal statuses"
            )
            assert job.status == ScrapeJob.STATUS_FAILED
            assert job.completed_at is not None
        finally:
            ScrapeJob.objects.filter(pk=job.pk).delete()

    def test_provider_dead_park_update_excludes_terminal_rows(self):
        import pathlib
        import re as _re

        src = (
            pathlib.Path(__file__).resolve().parent.parent
            / "webapp"
            / "agents"
            / "graph.py"
        ).read_text(encoding="utf-8")
        m = _re.search(
            r"ScrapeJob\.objects\.filter\(pk=job_id\)\s*"
            r"\.exclude\(\s*status__in=_TERMINAL_JOB_STATUSES\s*\)\s*"
            r"\.update\(\s*status=ScrapeJob\.STATUS_PROVIDER_DEAD",
            src,
        )
        assert m, (
            "GREEN shape lost: _park_provider_dead's park update must exclude"
            " terminal statuses (filter(pk).exclude(_TERMINAL_JOB_STATUSES)"
            ".update(status=PROVIDER_DEAD)) — a finalized row was re-parked "
            "provider-dead, feeding the W93.1-5 latch"
        )
