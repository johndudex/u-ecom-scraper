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
from django.utils import timezone  # noqa: E402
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


def _install_recording_lock(monkeypatch):
    """Swap JobExecutionLock for a duck-typed recording fake over a shared
    dict store (the class docstring's own test seam: "Tests inject any
    duck-typed store with add/get/delete"). Returns the store so a test can
    observe acquire/release — a non-empty ``kv`` after an exit path means the
    exec lock survived it (the wave-56b stranded-claim shape)."""
    import scraper.tasks as wt

    class _Store:
        def __init__(self):
            self.kv = {}
            self.acquires = 0

        def add(self, key, owner, ttl):
            if key in self.kv:
                return False
            self.kv[key] = owner
            return True

        def get(self, key):
            return self.kv.get(key)

        def delete(self, key):
            return self.kv.pop(key, None) is not None

    class _RecordingLock:
        def __init__(self, cache=None, ttl_s=None):
            self._store = store

        @staticmethod
        def _key(job_id):
            return f"scraper:job-exec-lock:{job_id}"

        def acquire(self, job_id, owner):
            store.acquires += 1
            return self._store.add(self._key(job_id), owner, 300)

        def release(self, job_id, owner):
            if self._store.get(self._key(job_id)) == owner:
                self._store.delete(self._key(job_id))

        def renew(self, job_id, owner):
            return self.acquire(job_id, owner)

        def is_held(self, job_id):
            return self._store.get(self._key(job_id)) is not None

    store = _Store()
    monkeypatch.setattr(wt, "JobExecutionLock", _RecordingLock)
    return store


def _run_guard(url, capture=None, retry_exc=None, seed_sibling=None):
    """Seed a PENDING job for *url* and drive run_scrape_task's raw body with
    the admission gate + graph stubbed. Returns 'proceeded' when the graph
    ran and 'failed' when the row was finalized FAILED; a held job propagates
    celery's Retry (what the real ``self.retry`` raises after republishing).
    *capture* (optional dict) receives the retry mock so tests can assert the
    exact requeue kwargs the code passed (budget + countdown pins).
    *retry_exc* overrides the mock's side effect (default: celery Retry) —
    the hold-exhausted tests simulate ``MaxRetriesExceededError``, which the
    real ``self.retry`` raises once the per-call budget is spent.
    *seed_sibling* (optional callable, receives the seeded job) runs AFTER the
    job under test is created — for arbitration tests whose RUNNING sibling
    must be YOUNGER (larger id) than the job, i.e. the simultaneous-pair race
    where both rows are claimed before either task reaches the scan."""
    import scraper.tasks as wt

    job = _seed_job(url)
    if seed_sibling is not None:
        seed_sibling(job)
    fake_self = SimpleNamespace(
        request=SimpleNamespace(id="wave74-t3"),
        retry=Mock(side_effect=retry_exc or Retry("same-site hold")),
    )
    if capture is not None:
        capture["retry"] = fake_self.retry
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


# ─── simultaneous-pair arbitration (live e2e 727/728 deadlock) ───────────────


class TestSimultaneousPairArbitration:
    """Live e2e (2026-11-22, jobs 727/728, wthn pair): two same-slug tasks
    consumed in the same instant each find the other's claimed-RUNNING row
    and BOTH held — a mutual deadlock that burns the full 3h budget and
    double-fails the pair (sequential unit tests can never produce it: the
    race needs both rows RUNNING before either task reaches the scan).
    Contract: smallest-id-wins — a job holds only behind an ELDER RUNNING
    sibling; younger siblings yield to it, so the eldest always proceeds and
    N-way bursts serialize instead of deadlocking."""

    @pytest.mark.django_db
    def test_elder_proceeds_when_only_a_younger_sibling_runs(self):
        # the job under test is created FIRST (elder); the RUNNING sibling is
        # the younger one — the exact simultaneous-pair shape.
        def _seed_younger_running(_elder_job):
            _seed_job(url="https://www.amazon.in/dp/B0YOUNGER777", status=STATUS_RUNNING)

        assert _run_guard(
            url="https://www.amazon.in/dp/B0DFZ61P4X",
            seed_sibling=_seed_younger_running,
        ) == "proceeded"

    @pytest.mark.django_db
    def test_middle_job_still_holds_when_an_elder_sibling_runs(self):
        # 3-way burst: elder RUNNING (pre-seeded), this job, younger RUNNING.
        # The ELDER governs — this job holds even though a younger sibling
        # also runs (the younger one yields to it under the same rule).
        _seed_job(url="https://www.amazon.in/dp/B0ELDER111", status=STATUS_RUNNING)

        def _seed_younger_running(_elder_job):
            _seed_job(url="https://www.amazon.in/dp/B0YOUNGER777", status=STATUS_RUNNING)

        with pytest.raises(Retry):
            _run_guard(
                url="https://www.amazon.in/dp/B0DFZ61P4X",
                seed_sibling=_seed_younger_running,
            )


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


# ─── the hold mechanism itself: budget kwargs + lock hygiene ─────────────────


class TestHoldMechanism:
    """Pins the two load-bearing mechanics the outcome-level tests above
    would survive a revert of:

    - the retry kwargs: passing max_retries per call is the whole fix — a
      revert to ``max_retries=None`` resolves to the decorator default (=1)
      and fail-fasts ~60s after dispatch, with every outcome test still green;
    - the exec-lock release on BOTH pre-try exits (the sibling block sits
      before the try whose finally releases the lock — wave-56b: a dropped
      release strands the claimed-RUNNING row behind a key only TTL reclaims).
    """

    def _seed_hold(self):
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_RUNNING)

    @pytest.mark.django_db
    def test_hold_requeues_with_patient_per_call_budget(self, monkeypatch):
        monkeypatch.delenv("SAME_SITE_HOLD_MAX_RETRIES", raising=False)
        self._seed_hold()
        capture = {}
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X", capture=capture)
        kwargs = capture["retry"].call_args.kwargs
        assert kwargs["countdown"] == 60
        assert kwargs["max_retries"] == 180  # int(env default), NOT None (=1)

    @pytest.mark.django_db
    def test_hold_budget_reads_the_env_knob_per_call(self, monkeypatch):
        monkeypatch.setenv("SAME_SITE_HOLD_MAX_RETRIES", "7")
        self._seed_hold()
        capture = {}
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X", capture=capture)
        kwargs = capture["retry"].call_args.kwargs
        assert kwargs["max_retries"] == 7
        assert kwargs["countdown"] == 60

    @pytest.mark.django_db
    def test_hold_path_releases_the_exec_lock(self, monkeypatch):
        self._seed_hold()
        store = _install_recording_lock(monkeypatch)
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X")
        assert store.acquires == 1  # the path really went through the lock
        assert store.kv == {}  # released BEFORE raising Retry (wave-56b)

    @pytest.mark.django_db
    def test_waiting_approval_fail_path_releases_the_exec_lock(self, monkeypatch):
        _seed_job(
            url="https://www.amazon.in/dp/OTHER", status=STATUS_WAITING_APPROVAL
        )
        store = _install_recording_lock(monkeypatch)
        assert _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X") == "failed"
        assert store.acquires == 1
        assert store.kv == {}  # released BEFORE the honest-fail return


# ─── the held row vs the watchdog: C2 (worker-alive beat BEFORE the Retry) ────


def _install_fake_worker_alive(monkeypatch):
    """Swap ``_RedisSetnxStore`` for a dict-backed fake shared by every
    ``from_broker_url()`` call in the test, so the REAL ``_write_worker_alive``
    and REAL ``_worker_alive_recent`` (writer + reader, neither mocked) run
    against the same kv. The fake carries BOTH interfaces that hang off the
    real class: the beat's ``_client_ref.set/exists`` AND the exec lock's
    ``add/get/delete`` (``JobExecutionLock.cache`` resolves the store through
    this same module attribute — miss ``add`` and ``acquire`` swallows the
    AttributeError into a false "lock held" refusal, as the first RED run
    proved). Returns the kv dict so a test can observe what the hold path
    actually wrote."""
    import scraper.tasks as wt

    kv = {}

    class _FakeStore:
        def __init__(self):
            self.kv = kv
            self._client_ref = self  # set/exists live here too

        @classmethod
        def from_broker_url(cls):
            return cls()

        # — _RedisSetnxStore interface (exec lock, SET-NX-EX semantics) —
        def add(self, key, owner, ttl):
            if key in self.kv:
                return False
            self.kv[key] = owner
            return True

        def get(self, key):
            return self.kv.get(key)

        def delete(self, key):
            return self.kv.pop(key, None) is not None

        # — redis-client interface (worker-alive beat) —
        def set(self, key, val, ex=None):
            self.kv[key] = val
            return True

        def exists(self, key):
            return 1 if key in self.kv else 0

    monkeypatch.setattr(wt, "_RedisSetnxStore", _FakeStore)
    return kv


@pytest.fixture
def _quiet_watchdog(monkeypatch):
    """cleanup_stuck_jobs with every external voice silenced EXCEPT the
    worker-alive belt under test: celery liveness says the task is provably
    absent (a retry parked in the ETA scheduler is invisible to
    ``inspect.active()``), no cluster member answers, revoke + dispatch
    record instead of acting. Lock state is NOT silenced here — the test
    installs ``_install_recording_lock`` (empty store → not held)."""
    import scraper.tasks as wt

    seen = {"dispatched": [], "revoked": []}
    monkeypatch.setattr(wt, "_task_liveness", lambda task_id: "absent")
    monkeypatch.setattr(wt, "_ping_answerers", lambda: [])
    monkeypatch.setattr(wt, "_record_cluster_sighting", lambda sighting: None)
    monkeypatch.setattr(
        "celery.current_app.control.revoke",
        lambda task_id, terminate=False, signal=None, **kw: seen[
            "revoked"
        ].append(task_id),
        raising=False,
    )
    monkeypatch.setattr(
        wt, "dispatch_scrape_job",
        lambda jid, **kw: seen["dispatched"].append(jid),
    )
    return seen


class TestHeldRowKeepsItsBeat:
    """[wave-74 C2] The hold path must write the T1 worker-alive beat BEFORE
    raising ``self.retry``. The held row — claimed-RUNNING, started_at=None,
    zero SessionLog rows, task id stamped — is EXACTLY the watchdog's
    pre-graph candidate shape (``cleanup_stuck_jobs`` filters RUNNING), and
    once the retry lives in celery's ETA scheduler the child is invisible to
    ``inspect.active()``. The beat key is the only live signal the Q5 belt
    can see; without it every tick past the 300s grace re-drives (then
    fast-fails) a merely-patient row."""

    def _seed_held_row(self):
        """Drive the hold path once for a fresh PENDING dispatch: the row is
        claimed RUNNING and the retry is published to celery's ETA queue.
        Then age the row past the 300s pre-graph grace so the candidate
        shape is live for the NEXT watchdog tick (minutes later in prod)."""
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_RUNNING)
        job_url = "https://www.amazon.in/dp/B0DFZ61P4X"
        with pytest.raises(Retry):
            _run_guard(url=job_url)
        job = _job_by_url(job_url)
        ScrapeJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - timezone.timedelta(seconds=400),
        )
        return job

    @pytest.mark.django_db
    def test_watchdog_spares_a_patient_held_row(self, monkeypatch, _quiet_watchdog):
        kv = _install_fake_worker_alive(monkeypatch)
        store = _install_recording_lock(monkeypatch)
        job = self._seed_held_row()
        import scraper.tasks as wt

        wt.cleanup_stuck_jobs.__wrapped__()
        job.refresh_from_db()
        assert kv.get(f"scraper:worker-alive:{job.id}"), (
            "the hold path must leave a fresh worker-alive beat behind — it "
            "is the only live signal while the retry sits in the ETA queue"
        )
        assert job.status == STATUS_RUNNING, (
            "a held row with a fresh worker-alive beat is a LIVE child (the "
            "1222 shape), not a pre-graph corpse — the watchdog must keep it"
        )
        assert _quiet_watchdog["dispatched"] == [], (
            "sparing the row must not re-dispatch it (the retry is already "
            "queued)"
        )
        assert store.kv == {}, "the released lock must stay released"

    @pytest.mark.django_db
    def test_hold_exhaustion_fails_the_row_honestly(self, monkeypatch):
        """Companion pin (green-on-base): when the per-call hold budget is
        spent, ``self.retry`` RAISES ``MaxRetriesExceededError`` past the
        hold — the row must finalize FAILED with the honest same-site note
        instead of stranding claimed-RUNNING forever."""
        from celery.exceptions import MaxRetriesExceededError

        _install_fake_worker_alive(monkeypatch)
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_RUNNING)
        job_url = "https://www.amazon.in/dp/B0DFZ61P4X"
        result = _run_guard(
            url=job_url, retry_exc=MaxRetriesExceededError("hold budget spent")
        )
        assert result == "failed"
        assert "Same-site requeue exhausted" in _job_error_message(
            _job_by_url(job_url)
        )

    @pytest.mark.django_db
    def test_non_integer_hold_budget_falls_back_to_the_default(self, monkeypatch):
        """[wave-74 C2] A malformed ``SAME_SITE_HOLD_MAX_RETRIES`` must not
        crash the hold path (holding is the COMMON dispatch under slug
        scope) — the same parse guard as ``_rearm_budget`` falls back to the
        180-retry default."""
        _install_fake_worker_alive(monkeypatch)
        monkeypatch.setenv("SAME_SITE_HOLD_MAX_RETRIES", "abc")
        _seed_job(url="https://www.amazon.in/dp/B0D3DVC6FF", status=STATUS_RUNNING)
        capture = {}
        with pytest.raises(Retry):
            _run_guard(url="https://www.amazon.in/dp/B0DFZ61P4X", capture=capture)
        kwargs = capture["retry"].call_args.kwargs
        assert kwargs["max_retries"] == 180, (
            "the guard must fall back to the documented default, not crash"
        )
        assert kwargs["countdown"] == 60
