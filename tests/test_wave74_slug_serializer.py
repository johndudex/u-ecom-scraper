"""[wave-74 T3] Same-site serialization goes slug-scoped (jobs 1827/1828).

Prod 1827+1828: two concurrent amazon.in jobs (different PDP urls, minutes
apart) both passed the URL-exact sibling filter, shared
``workspace/amazon-in/``, and 1828 probed + shipped 1827's row (the url_list
scope guard caught it only after the waste). The serializer now keys on the
site SLUG (``_generate_slug`` is host-only) with split-status handling:

- RUNNING sibling -> patient hold: per-call retry budget
  ``SAME_SITE_HOLD_MAX_RETRIES`` (default 180) x 60s ~= 3h (the decorator
  default ``max_retries=1`` fail-fasts ~60s after dispatch, and under slug
  scope holding is the COMMON case — siblings run 20-100 min).
- WAITING_APPROVAL sibling -> honest IMMEDIATE fail with a durable
  ``[SAME-SITE-HOLD]`` note: the watchdog never reaps WAITING_APPROVAL rows
  (``cleanup_stuck_jobs`` filters RUNNING), so holding against an approval
  park would auto-fail fresh dispatches ~3h later anyway.
- PENDING sibling -> no hold (livelock: neither row would ever claim first).
- Empty slug (unparseable URL) -> no hold (the Site model exempts "" from
  slug uniqueness — serialization would spuriously couple unrelated jobs).

Extends tests/test_wave15_queue_honesty.py conventions: seed ScrapeJob rows,
drive ``run_scrape_task``'s raw body with the guard mocked past, assert
Retry vs proceed vs fail.

Run from repo root:
    docker compose exec -T django python -m pytest /app/tests/test_wave74_slug_serializer.py -q
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from celery.exceptions import Retry  # noqa: E402
from scraper.models import ScrapeJob  # noqa: E402

STATUS_PENDING = ScrapeJob.STATUS_PENDING
STATUS_RUNNING = ScrapeJob.STATUS_RUNNING
STATUS_WAITING_APPROVAL = ScrapeJob.STATUS_WAITING_APPROVAL


# ─── helpers ─────────────────────────────────────────────────────────────────


def _seed_job(url, status=STATUS_PENDING):
    return ScrapeJob.objects.create(url=url, status=status)


def _job_by_url(url):
    return ScrapeJob.objects.get(url=url)


def _job_error_message(job):
    return job.error_message or ""


def _run_guard(url):
    """Seed a PENDING job for *url* and drive run_scrape_task's raw body with
    the admission gate + graph stubbed. Returns 'proceeded' when the graph
    ran and 'failed' when the row was finalized FAILED; a held job propagates
    celery's Retry (what the real ``self.retry`` raises after republishing)."""
    import scraper.tasks as wt

    job = _seed_job(url)
    fake_self = SimpleNamespace(
        request=SimpleNamespace(id="wave74-t3"),
        retry=Mock(side_effect=Retry("same-site hold")),
    )
    calls = {"graph": 0}

    def _fake_graph(job, rescrape=False, force_full=False):
        calls["graph"] += 1

    orig_gate, orig_graph = wt._admission_gate, wt._run_graph_job
    wt._admission_gate = lambda job, rescrape=False: False
    wt._run_graph_job = _fake_graph
    try:
        # __wrapped__ is the bound task; __func__ is the raw (self, job_id).
        wt.run_scrape_task.__wrapped__.__func__(fake_self, job.id)
    finally:
        wt._admission_gate, wt._run_graph_job = orig_gate, orig_graph
    job.refresh_from_db()
    if calls["graph"]:
        return "proceeded"
    if job.status == ScrapeJob.STATUS_FAILED:
        return "failed"
    raise AssertionError(
        f"unexpected outcome: graph={calls['graph']} status={job.status}"
    )


@pytest.fixture(autouse=True)
def _quiet_finalize(monkeypatch):
    """_finalize_job_failed recycles DB connections (F4) — under pytest that
    closes the TEST's transactional connection. Neutralize, like wave-15."""
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


# ─── slug scope: the 1827/1828 class ─────────────────────────────────────────


class TestSlugScope:
    @pytest.mark.django_db
    def test_same_slug_different_url_running_sibling_requeues(self):
        # the 1827/1828 shape: both amazon.in, different URLs
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_RUNNING)
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X")

    @pytest.mark.django_db
    def test_waiting_approval_same_slug_sibling_fails_honestly(self):
        # WAITING_APPROVAL parks are never watchdog-reaped (cleanup_stuck_jobs
        # filters RUNNING); holding against them would auto-fail fresh
        # dispatches ~3h later — instead: immediate honest fail with a
        # durable [SAME-SITE-HOLD] note
        _seed_job(
            url="https://www.amazon.in/dp/OTHER", status=STATUS_WAITING_APPROVAL
        )
        result = _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X")
        assert result == "failed"
        assert "[SAME-SITE-HOLD]" in _job_error_message(
            _job_by_url("https://www.amazon.in/dp/B0DFZ61P4X")
        )

    @pytest.mark.django_db
    def test_empty_slug_skips_serialization(self):
        # _generate_slug is host-only; unparseable URL -> "" -> model exempts
        # "" from slug uniqueness (models.py) -> no hold, proceed
        assert _run_guard(url="not a parseable url") == "proceeded"

    @pytest.mark.django_db
    def test_pending_same_slug_sibling_does_not_block(self):
        # no livelock: PENDING rows hold no workspace yet
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_PENDING)
        assert _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X") == "proceeded"

    @pytest.mark.django_db
    def test_different_slug_sibling_does_not_block(self):
        _seed_job(url="https://www.example.com/p/1", status=STATUS_RUNNING)
        assert _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X") == "proceeded"

    @pytest.mark.django_db
    def test_same_url_running_sibling_still_requeues(self):
        # today's behavior pin (existing coverage, kept green)
        _seed_job(url="https://www.amazon.in/dp/B0DFZ61P4X", status=STATUS_RUNNING)
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X")
