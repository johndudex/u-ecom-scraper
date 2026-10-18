"""[wave-67 Q3] Micro-lane routing WITH consumer guard.

Plan line: "ship task_routes mapping (url_list n≤2 → micro) +
heartbeat-gated routing (micro worker heartbeat fresh <90s, else main
queue) + watchdog alarm on stale micro heartbeat with micro-queued jobs.
Worker service itself stays Stage 3."

Stage-2 shape: the route is decided at the mandated single choke point
(``dispatch_scrape_job`` — static ``task_routes`` is payload-blind and
cannot express n≤2), gated on a fresh micro-worker heartbeat. No fresh
heartbeat → every task routes to main = today's behavior, so shipping
this WITHOUT the Stage-3 worker is a no-op BY CONSTRUCTION (the v1
failure — tasks stranded in an unconsumed queue — cannot happen: nothing
is ever published to ``micro`` unless a consumer is proven alive <90s
ago). The watchdog's rescue arm covers the inverse window: a micro
worker that dies AFTER publishing — stranded rows are re-published to
main under a fresh task id (row-stamped atomically first, so the stale
message renders inert at the wave-15 entry claim).

Test hermeticity notes: rescue tests pin ``wt._micro_worker_alive``
explicitly per test (never via the shared cache) and dispatch tests run
with ``src.artifacts.write_json`` patched — the Site save-hook syncs to
the real FM file otherwise.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_q3_micro_lane.py -q'
"""
from __future__ import annotations

import os
import sys
import uuid
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

micro_lane = pytest.importorskip("scraper.micro_lane")

from scraper.models import ScrapeJob, Site  # noqa: E402


@pytest.fixture
def _heartbeat(monkeypatch):
    """Explicit alive/dead control over the heartbeat checks.

    Both bindings used in production paths are patched TOGETHER: the
    ``micro_lane`` binding (route decision) and the ``scraper.tasks``
    binding (rescue guard). Pinning both removes any dependence on which
    binding a given call site resolves.
    """
    def _set(alive: bool) -> None:
        stub = lambda: alive  # noqa: E731
        monkeypatch.setattr(micro_lane, "_micro_worker_alive", stub)
        import scraper.tasks as wt

        monkeypatch.setattr(wt, "_micro_worker_alive", stub)

    return _set


class TestHeartbeat:
    """Re-pinned [wave-68-bonus]: the heartbeat moved to RAW Redis
    (``scraper.redis_store``) — django.core.cache is per-process LocMem, so
    the old ``cache.get`` stubs could never prove a cross-process contract
    (and in fact the setter was invisible to every reader container). Unit
    tests stub the shared store; live-Redis round-trips live in
    test_wave68_redis_store.py."""

    @pytest.fixture
    def _store(self, monkeypatch):
        import scraper.redis_store as rs

        backing: dict = {}
        store = MagicMock()
        store.get = lambda key, default=None: backing.get(key, default)
        store.delete = lambda key: backing.pop(key, None)
        monkeypatch.setattr(rs, "get_shared", lambda: store)
        return backing

    def test_missing_heartbeat_is_dead(self, _store):
        assert micro_lane._micro_worker_alive() is False

    def test_fresh_heartbeat_is_alive(self, _store):
        import time

        _store[micro_lane.MICRO_HEARTBEAT_KEY] = str(time.time())
        assert micro_lane._micro_worker_alive() is True

    def test_stale_heartbeat_is_dead(self, _store):
        """Reader-side freshness: an old epoch is dead even though the key
        still exists — the contract no longer rests on the future Stage-3
        setter choosing the right TTL."""
        import time

        _store[micro_lane.MICRO_HEARTBEAT_KEY] = str(
            time.time() - micro_lane.MICRO_HEARTBEAT_FRESH_S - 5
        )
        assert micro_lane._micro_worker_alive() is False

    def test_corrupt_heartbeat_is_dead(self, _store):
        _store[micro_lane.MICRO_HEARTBEAT_KEY] = "not-a-number"
        assert micro_lane._micro_worker_alive() is False

    def test_backend_down_degrades_to_dead(self, monkeypatch):
        import scraper.redis_store as rs

        def boom():
            raise RuntimeError("redis down")

        monkeypatch.setattr(rs, "get_shared", boom)
        assert micro_lane._micro_worker_alive() is False

    def test_heartbeat_never_rides_django_cache(self):
        """Source contract — THIRD instance of the LocMem-across-processes
        class (jobs 351/352 traversal lock, jobs 582/583/584 exec lock, then
        this heartbeat): the cross-process path must never import
        django.core.cache again."""
        src = open(
            os.path.join(ROOT, "webapp", "scraper", "micro_lane.py"),
            encoding="utf-8",
        ).read()
        assert "django.core.cache" not in src


class TestRouteDecision:
    def test_small_url_list_routes_micro(self, _heartbeat):
        _heartbeat(True)
        assert micro_lane.route_queue_for_job("url_list", 2) == "micro"
        assert micro_lane.route_queue_for_job("url_list", 1) == "micro"

    def test_three_seeds_stay_main(self, _heartbeat):
        _heartbeat(True)
        assert micro_lane.route_queue_for_job("url_list", 3) == ""

    def test_unknown_count_degrades_to_main(self, _heartbeat):
        """A seed count we could not derive must never gamble on the micro
        lane — degrade to today's behavior."""
        _heartbeat(True)
        assert micro_lane.route_queue_for_job("url_list", None) == ""

    def test_navigation_never_routes_micro(self, _heartbeat):
        _heartbeat(True)
        assert micro_lane.route_queue_for_job("navigation", 1) == ""
        assert micro_lane.route_queue_for_job("search_term", 1) == ""

    def test_dead_heartbeat_never_routes_micro(self, _heartbeat):
        _heartbeat(False)
        assert micro_lane.route_queue_for_job("url_list", 2) == ""


@pytest.mark.django_db
class TestDispatchRouting:
    def setUp(self):
        # Site.save() syncs input_urls into the REAL FM file — hermetic.
        p = patch("src.artifacts.write_json", MagicMock(), create=True)
        p.start()
        self.addCleanup(p.stop)

    def _job(self, url="https://books.example.com/p/1"):
        return ScrapeJob.objects.create(url=url, input_mode="url_list")

    def _site(self, url, n=2):
        from scraper.tasks import _generate_slug

        return Site.objects.create(
            url=url,
            slug=_generate_slug(url),
            input_urls=[f"{url}#{i}" for i in range(n)],
        )

    def _dispatch(self, job, apply_async):
        import scraper.tasks as wt

        with patch.object(wt, "run_scrape_task") as task, patch(
            "scraper.models.MaintenanceLock.is_enabled", return_value=False
        ):
            task.apply_async = apply_async
            wt.dispatch_scrape_job(job.id)

    def test_small_job_publishes_to_micro_and_stamps_row(self, _heartbeat):
        _heartbeat(True)
        job = self._job()
        site = self._site(job.url, n=2)
        seen = {}

        def rec(*args, **kwargs):
            seen.update(kwargs)

        self._dispatch(job, rec)
        assert seen.get("queue") == "micro"
        job.refresh_from_db()
        assert job.queue_name == "micro"
        assert job.celery_task_id == seen["task_id"]
        assert site.slug  # slug derivation exercised via the site lookup

    def test_no_micro_worker_publishes_to_main_untouched(self, _heartbeat):
        """The v1-stranding guard BY CONSTRUCTION: no heartbeat → no queue
        kwarg at all (main queue), row stamped queue_name=''."""
        _heartbeat(False)
        job = self._job()
        self._site(job.url, n=2)
        seen = {}
        self._dispatch(job, lambda *a, **kw: seen.update(kw))
        assert "queue" not in seen
        job.refresh_from_db()
        assert job.queue_name == ""

    def test_publish_failure_reverts_both_stamps(self, _heartbeat):
        """Dispatch re-raises after reverting BOTH stamps — the row keeps
        the recoverable 'never dispatched' signature (documented contract)."""
        _heartbeat(True)
        job = self._job()
        self._site(job.url, n=2)
        with pytest.raises(RuntimeError):
            self._dispatch(
                job, MagicMock(side_effect=RuntimeError("broker down"))
            )
        job.refresh_from_db()
        assert job.celery_task_id == ""
        assert job.queue_name == ""


@pytest.mark.django_db
class TestStrandedRescue:
    def _stranded(self):
        return ScrapeJob.objects.create(
            url="https://books.example.com/p/1",
            input_mode="url_list",
            status=ScrapeJob.STATUS_PENDING,
            queue_name="micro",
            celery_task_id=str(uuid.uuid4()),
        )

    def _run_rescue(self, monkeypatch, apply_async, alive=False):
        import scraper.tasks as wt

        stub = lambda: alive  # noqa: E731
        monkeypatch.setattr(wt, "_micro_worker_alive", stub)
        monkeypatch.setattr(micro_lane, "_micro_worker_alive", stub)
        monkeypatch.setattr(wt, "run_scrape_task", MagicMock())
        monkeypatch.setattr(
            wt.run_scrape_task, "apply_async", apply_async, raising=False
        )
        wt._rescue_micro_stranded_jobs()

    def test_stranded_row_republished_to_main_under_fresh_id(
        self, monkeypatch, caplog
    ):
        job = self._stranded()
        old_id = job.celery_task_id
        seen = {}

        def rec(*args, **kwargs):
            seen.update(kwargs)

        self._run_rescue(monkeypatch, rec)
        job.refresh_from_db()
        # fresh id, stamped BEFORE publish, main queue (no queue kwarg)
        assert job.celery_task_id != old_id
        assert job.celery_task_id == seen["task_id"]
        assert "queue" not in seen
        assert job.queue_name == ""
        assert job.status == ScrapeJob.STATUS_PENDING
        assert any(
            "[MICRO-QUEUE-STRANDED]" in r.getMessage() for r in caplog.records
        )

    def test_stale_message_renders_inert_at_the_claim(self, monkeypatch):
        """The safety property: the row's task id is swapped atomically
        BEFORE the re-publish, so a zombie micro worker consuming the old
        message hits the wave-15 entry-claim 'different dispatch' arm."""
        import inspect

        import scraper.tasks as wt

        src = inspect.getsource(wt._rescue_micro_stranded_jobs)
        i_swap = src.index("celery_task_id=")
        i_publish = src.index("apply_async(")
        assert i_swap < i_publish

    def test_republish_failure_keeps_the_row_stranded(self, monkeypatch):
        job = self._stranded()
        old_id = job.celery_task_id
        self._run_rescue(
            monkeypatch, MagicMock(side_effect=RuntimeError("broker down"))
        )
        job.refresh_from_db()
        assert job.celery_task_id == old_id
        assert job.queue_name == "micro"

    def test_live_micro_worker_means_no_rescue(self, monkeypatch):
        import scraper.tasks as wt

        job = self._stranded()
        rec = MagicMock()
        self._run_rescue(monkeypatch, rec, alive=True)
        job.refresh_from_db()
        assert rec.called is False
        assert job.queue_name == "micro"

    def test_main_queue_rows_never_touched(self, monkeypatch):
        ScrapeJob.objects.create(
            url="https://books.example.com/p/2",
            status=ScrapeJob.STATUS_PENDING,
            queue_name="",
            celery_task_id=str(uuid.uuid4()),
        )
        rec = MagicMock()
        self._run_rescue(monkeypatch, rec)
        assert rec.called is False

    def test_rescue_batch_is_capped(self, monkeypatch):
        import scraper.tasks as wt

        for i in range(8):
            ScrapeJob.objects.create(
                url=f"https://books.example.com/p/{i}",
                status=ScrapeJob.STATUS_PENDING,
                queue_name="micro",
                celery_task_id=str(uuid.uuid4()),
            )
        rec = MagicMock()
        self._run_rescue(monkeypatch, rec)
        assert rec.call_count == wt.MICRO_RESCUE_BATCH

    def test_rescue_is_wired_into_the_watchdog(self):
        src = open(
            os.path.join(ROOT, "webapp", "scraper", "tasks.py"), encoding="utf-8"
        ).read()
        i_watchdog = src.index("def cleanup_stuck_jobs")
        i_next = src.index("\ndef ", i_watchdog + 10)
        assert "_rescue_micro_stranded_jobs()" in src[i_watchdog:i_next]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
