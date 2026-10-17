"""[wave-67 L1] Execution-lease loss: the superseded run must die.

Prod 1371 (2026-10-12): job double-entered at 11:40:36 + 11:50:58 despite
``JobExecutionLock`` — attempt 2's acquire succeeded because attempt 1's
renewals had stopped mattering (lock expired/vanished ≥5min earlier), and
attempt 1 never LEARNED it had lost the lease: the heartbeat loop just logs
a warning and keeps looping. The zombie ran its full 2700s writer window and
overwrote a VERIFIED draft mid-test; the PASS was discarded (56% waste).

Contract being pinned:
1. ``renew`` self-heals a VACANT key (TTL lapse / eviction / broker restart)
   by re-acquiring — a live run is not re-enterable just because Redis hiccuped.
2. ``renew`` re-raises backend errors (a frozen broker cannot expire the key
   behind our back; the heartbeat warns and retries next beat).
3. A DEFINITIVE loss (foreign owner / lost reclaim race) arms a process-global
   lease-lost event; the heartbeat loop sets it and EXITS.
4. The universal tool-error wrapper (``_catch_tool_errors_sync``) raises
   ``ExecutionLeaseLostError`` at the next tool boundary when the event is
   armed-and-set — before the forgiving ``[tool error: ...]`` conversion.
5. ``_invoke_agent_with_timeout`` (sync + async arms) RE-RAISES that class
   instead of returning an ``_error`` dict — the graph unwinds to the task's
   honest-failure finalize, which writes status/error only (never artifacts).
6. The resume path (``resume_scrape_task``) — which drives the graph INLINE
   with no heartbeat at all today — renews its lock across the flight.
"""
from __future__ import annotations

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

LOCK_KEY = "scraper:job-exec-lock:1"


class FakeStore:
    """Real-time TTL SETNX store (the ``_RedisSetnxStore`` surface)."""

    def __init__(self):
        self.data: dict = {}

    def add(self, key, value, timeout=None):
        if key in self.data:
            return False
        self.data[key] = (value, time.monotonic() + (timeout or 0))
        return True

    def get(self, key, default=None):
        v = self.data.get(key)
        if not v:
            return default
        if time.monotonic() > v[1]:
            self.data.pop(key, None)
            return default
        return v[0]

    def delete(self, key):
        self.data.pop(key, None)


class CountingStore(FakeStore):
    """FakeStore + an add counter: renewals surface as adds (delete+acquire)."""

    def __init__(self):
        super().__init__()
        self.adds = 0

    def add(self, key, value, timeout=None):
        self.adds += 1
        return super().add(key, value, timeout)


def _lock(store, owner_holds: str | None = None):
    from scraper.tasks import JobExecutionLock

    lck = JobExecutionLock(cache=store, ttl_s=300)
    if owner_holds is not None:
        assert lck.acquire(1, owner=owner_holds) is True
    return lck


class TestRenewVacantReclaim:
    def test_renew_self_heals_a_vacant_key(self):
        """1371 mechanism, half one: the key vanished (TTL/eviction/broker
        restart) while the run was alive. Renew must RECLAIM it — a live run
        must not become re-enterable because of a store hiccup."""
        store = FakeStore()
        lck = _lock(store, owner_holds="me")
        store.data.pop(LOCK_KEY)  # vanished behind our back
        assert lck.renew(1, owner="me") is True
        assert store.get(LOCK_KEY) == "me", "renew must re-arm the vacant key"

    def test_renew_refuses_when_foreign_owner_holds(self):
        """Definitive supersession stays a refusal (existing pin, kept)."""
        store = FakeStore()
        lck = _lock(store, owner_holds="me")
        store.data[LOCK_KEY] = ("other", time.monotonic() + 300)
        assert lck.renew(1, owner="me") is False

    def test_renew_reraises_backend_errors(self):
        """1371 mechanism, half two: a backend blip must not read as
        'superseded'. Re-raise so the heartbeat warns and retries; a frozen
        broker cannot expire the key behind our back."""
        store = FakeStore()
        lck = _lock(store, owner_holds="me")

        class Blip(FakeStore):
            def get(self, key, default=None):
                raise RuntimeError("redis down")

        lck._cache = Blip()
        with pytest.raises(RuntimeError):
            lck.renew(1, owner="me")


class TestHeartbeatLoop:
    def test_loss_arms_lease_event_and_exits(self, monkeypatch):
        """A definitive loss arms the process-global lease event and stops
        renewing — the run is dead, it just has to stop writing."""
        import scraper.tasks as t

        monkeypatch.setattr(t, "JOB_EXEC_LOCK_RENEW_S", 0.1)
        store = FakeStore()
        store.data[LOCK_KEY] = ("other", time.monotonic() + 300)
        lck = _lock(store)
        stop = threading.Event()
        lease_ev = threading.Event()
        th = threading.Thread(
            target=t._exec_heartbeat_loop,
            args=(1, "me", lck, stop, lease_ev),
            daemon=True,
        )
        th.start()
        th.join(timeout=3)
        assert not th.is_alive(), "heartbeat must exit after a definitive loss"
        assert lease_ev.is_set(), "loss must arm the lease-lost event"

    def test_backend_blips_do_not_arm(self, monkeypatch):
        """A broker outage is not supersession: warn, retry, stay quiet."""
        import scraper.tasks as t

        monkeypatch.setattr(t, "JOB_EXEC_LOCK_RENEW_S", 0.2)

        class Flaky(FakeStore):
            def __init__(self):
                super().__init__()
                self.fails = 2

            def get(self, key, default=None):
                if self.fails > 0:
                    self.fails -= 1
                    raise RuntimeError("redis down")
                return super().get(key, default)

        store = Flaky()
        lck = _lock(store, owner_holds="me")
        stop = threading.Event()
        lease_ev = threading.Event()
        th = threading.Thread(
            target=t._exec_heartbeat_loop,
            args=(1, "me", lck, stop, lease_ev),
            daemon=True,
        )
        th.start()
        time.sleep(0.7)  # 3 beats: two blips, then a clean renew
        assert th.is_alive(), "blips must be survived, not fatal"
        assert not lease_ev.is_set(), "a blip must never arm the lease event"
        stop.set()
        th.join(timeout=3)
        assert not th.is_alive()


class TestToolBoundary:
    def test_wrapper_raises_lease_lost_when_armed_and_set(self):
        from agents.tools.guards import _catch_tool_errors_sync
        from scraper.lease_watch import (
            arm_execution_lease,
            disarm_execution_lease,
            ExecutionLeaseLostError,
        )

        ev = arm_execution_lease()
        try:
            wrapped = _catch_tool_errors_sync(lambda **kw: "ok")
            assert wrapped(x=1) == "ok", "live lease passes through"
            ev.set()
            with pytest.raises(ExecutionLeaseLostError):
                wrapped(x=1)
        finally:
            disarm_execution_lease(ev)

    def test_wrapper_string_conversion_still_works(self):
        """The forgiving behavior is load-bearing everywhere else — a normal
        tool error still becomes ``[tool error: ...]`` when the lease is live."""
        from agents.tools.guards import _catch_tool_errors_sync
        from scraper.lease_watch import (
            arm_execution_lease,
            disarm_execution_lease,
        )

        def boom(**kw):
            raise ValueError("boom")

        ev = arm_execution_lease()
        try:
            wrapped = _catch_tool_errors_sync(boom)
            assert wrapped(x=1) == "[tool error: ValueError: boom]"
        finally:
            disarm_execution_lease(ev)

    def test_disarm_is_token_scoped(self):
        """A stale disarm (wrong event) must not unarm the live invocation."""
        from scraper.lease_watch import (
            arm_execution_lease,
            current_lease_event,
            disarm_execution_lease,
        )

        ev = arm_execution_lease()
        try:
            disarm_execution_lease(threading.Event())  # stranger's event
            assert current_lease_event() is ev
        finally:
            disarm_execution_lease(ev)
        assert current_lease_event() is None


class TestInvokeReraise:
    def test_sync_invoke_reraises_lease_lost(self):
        """The sync arm converts thread exceptions into ``_error`` dicts —
        except this class, which must unwind the graph to honest finalize."""
        from agents.graph import _invoke_agent_with_timeout
        from scraper.lease_watch import ExecutionLeaseLostError

        class Boom:
            def invoke(self, inp, cfg=None):
                raise ExecutionLeaseLostError("lease lost — job 1")

        with pytest.raises(ExecutionLeaseLostError):
            _invoke_agent_with_timeout(
                Boom(),
                [{"role": "user", "content": "go"}],
                {"configurable": {}},
                "site_analyzer",
                1,
                timeout=5,
                allow_activity_extension=False,
            )


@pytest.fixture
def waiting_job(db):
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(
        url="https://lease-lost.example/p",
        status=ScrapeJob.STATUS_WAITING_APPROVAL,
        input_mode="url_list",
        page_type="product",
    )


@pytest.fixture
def counting_store(monkeypatch):
    """Route every JobExecutionLock built without an explicit cache to one
    counting store for the duration of the test."""
    import scraper.tasks as t

    store = CountingStore()
    monkeypatch.setattr(
        t._RedisSetnxStore,
        "from_broker_url",
        classmethod(lambda cls: store),
    )
    return store


class TestTaskWiring:
    def test_resume_renews_across_inline_flight(self, waiting_job, counting_store, monkeypatch):
        """The resume path drives the graph INLINE with NO heartbeat today —
        its lock self-expires mid-flight and the resume becomes re-enterable
        (the exact 1371 shape, one approval later). It must renew."""
        import scraper.tasks as t

        monkeypatch.setattr(t, "JOB_EXEC_LOCK_RENEW_S", 0.2)
        key = f"scraper:job-exec-lock:{waiting_job.id}"
        midflight = []

        def fake_locked(job_id, job, human_response):
            time.sleep(1.1)
            midflight.append(counting_store.get(key))

        monkeypatch.setattr(t, "_resume_scrape_locked", fake_locked)
        t.resume_scrape_task.apply(
            args=[waiting_job.id, {"decision": "approve"}])

        assert counting_store.adds >= 3, (
            f"resume must renew its execution lock across an inline flight "
            f"(got {counting_store.adds} adds: acquire only, no renewals)"
        )
        assert midflight and midflight[0] is not None, "still held mid-flight"
        assert counting_store.get(key) is None, "released after the flight"

    def test_run_scrape_task_arms_and_disarms_lease(self, db, counting_store, monkeypatch):
        """The dispatch path must arm the process-global lease while the graph
        runs (so tool boundaries check ITS event) and disarm on every exit."""
        import scraper.tasks as t
        from scraper.models import ScrapeJob

        monkeypatch.setattr(t, "JOB_EXEC_LOCK_RENEW_S", 0.2)
        job = ScrapeJob.objects.create(
            url="https://lease-arm.example/p",
            status=ScrapeJob.STATUS_PENDING,
            input_mode="url_list",
            page_type="product",
        )
        key = f"scraper:job-exec-lock:{job.id}"
        armed_seen = []

        def fake_graph(job_row, rescrape=False, force_full=False):
            from scraper.lease_watch import current_lease_event

            time.sleep(1.1)
            armed_seen.append(current_lease_event() is not None)

        monkeypatch.setattr(t, "_run_graph_job", fake_graph)
        t.run_scrape_task.apply(args=[job.id])

        assert armed_seen and armed_seen[0] is True, (
            "the lease must be armed for the whole graph flight"
        )
        assert counting_store.adds >= 2, (
            f"dispatch path must renew across the flight (got {counting_store.adds})"
        )
        from scraper.lease_watch import current_lease_event

        assert current_lease_event() is None, "disarmed after the task"
        assert counting_store.get(key) is None, "lock released after the task"
