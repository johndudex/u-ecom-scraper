"""[wave-96 B5] Claim-time browser-service pre-flight — park-not-burn.

Plan §3.5e + §8.7: ``run_scrape_task`` used to win its claim and march
straight into a 20-40 min graph run even when browser_service was hard-dead
(the Nov-24 24h-refused wedge queued jobs that fed a dead gateway for 8.5h).
B5 inserts ONE ``browser_service_healthy()`` GET right AFTER the winning
claim (a parked row must never occupy a claim slot twice) and BEFORE the
same-site serializer hold:

- healthy / degraded+browsable → proceed, byte-identical from here;
- refused / timeout / 503 / degraded-not-browsable (a definitive False) →
  ``park_job_for_browser_service`` (STATUS_BROWSER_UNAVAILABLE — the beat
  resumer reverses parks when /health recovers, bounded by
  ``PARKED_TIME_BUDGET_S=7200``) + release the exec lock + return;
- the release is LOAD-BEARING [R2-C2]: ``park_job_for_browser_service``
  does NOT touch the lock, and a missed release means the resumer's
  re-dispatch refuses at acquire and the row strands forever — invisible
  to the wave-15 sweep AND cleanup_stuck_jobs;
- kill switch ``BROWSER_PREFLIGHT_AT_CLAIM=0`` → no GET, byte-identical;
- fail-open: an exception inside the pre-flight must never take down
  healthy-job starts — park decisions only on a definitive False.

Run from repo root:
    PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave96_claim_preflight.py -v
"""

from __future__ import annotations

import inspect
import logging
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import agents.tools.browser_http as bh  # noqa: E402
import pytest  # noqa: E402

# Capture the REAL verdict parser before any conftest stub replaces it: the
# degraded-browsable and 503 tests drive the true /health body semantics
# (plan §8.7) end-to-end through the tasks-side wiring.
_REAL_BROWSER_SERVICE_HEALTHY = bh.browser_service_healthy

JOB_URL = "https://preflight-claim-test.example.com/p/1"
KILL_SWITCH = "BROWSER_PREFLIGHT_AT_CLAIM"


@pytest.fixture(autouse=True)
def _quiet_finalize(monkeypatch):
    """_finalize_job_failed recycles DB connections (F4) — under pytest that
    closes the TEST's transactional connection. Neutralize, like wave-96
    B1's suite."""
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)


@pytest.fixture(autouse=True)
def _preflight_env_defaults(monkeypatch):
    """Ambient operator env must not decide test outcomes: the kill switch
    is unset (= default ON) unless a test says otherwise."""
    monkeypatch.delenv(KILL_SWITCH, raising=False)


class RecordingLock:
    """Duck-typed JobExecutionLock recording every acquire/release, so tests
    can assert the park path releases with the claim's OWN owner token."""

    def __init__(self):
        self.acquires: list[tuple[int, str]] = []
        self.releases: list[tuple[int, str]] = []

    def acquire(self, job_id, owner):
        self.acquires.append((job_id, owner))
        return True

    def release(self, job_id, owner):
        self.releases.append((job_id, owner))

    def renew(self, job_id, owner):
        return True

    def is_held(self, job_id):
        return bool(self.acquires) and not self.releases


class Harness:
    """Recorders handed to each test: call-order events, park args, lock."""

    def __init__(self):
        self.events: list[str] = []
        self.health_gets: list[str] = []
        self.park_calls: list[tuple[int, str]] = []
        self.lock = RecordingLock()


def _make_pending_job():
    from scraper.models import ScrapeJob

    return ScrapeJob.objects.create(url=JOB_URL)  # default status PENDING


def _harness(
    monkeypatch,
    *,
    healthy=True,
    helper_raises=None,
    use_real_helper=False,
) -> Harness:
    """Wire ``run_scrape_task`` with recording fakes around the claim region.

    Patches (all additive, none touch production objects):
    - JobExecutionLock → RecordingLock (the task mints its own instance);
    - _admission_gate → False (hermetic: the real gate walks the probe
      ladder on a fresh PENDING row);
    - _route_job_lane → records "route" (the graph start boundary);
    - heartbeat / worker-alive loops → no-ops (hermetic threads);
    - _generate_slug → records "slug" (the serializer scan boundary);
    - browser_service_healthy → fake verdict (or the REAL helper when
      ``use_real_helper`` — driven by a patched ``httpx.get``).
    """
    import scraper.tasks as wt

    h = Harness()
    monkeypatch.setattr(wt, "JobExecutionLock", lambda *a, **k: h.lock)
    monkeypatch.setattr(wt, "_admission_gate", lambda job, rescrape=False: False)
    monkeypatch.setattr(
        wt, "_route_job_lane", lambda job, **kw: h.events.append("route")
    )
    monkeypatch.setattr(wt, "_exec_heartbeat_loop", lambda *a, **k: None)
    monkeypatch.setattr(wt, "_worker_alive_loop", lambda *a, **k: None)

    real_slug = wt._generate_slug

    def recording_slug(url):
        h.events.append("slug")
        return real_slug(url)

    monkeypatch.setattr(wt, "_generate_slug", recording_slug)

    real_park = bh.park_job_for_browser_service

    def recording_park(job_id, reason):
        h.events.append("park")
        h.park_calls.append((job_id, reason))
        return real_park(job_id, reason)

    monkeypatch.setattr(bh, "park_job_for_browser_service", recording_park)

    if use_real_helper:
        # conftest's autouse stub is skipped via @real_health_gates; drive
        # the real verdict parser against a patched http transport.
        def fake_get(url, timeout=None):
            h.health_gets.append(url)
            return h.http_response

        monkeypatch.setattr(
            bh, "browser_service_healthy", _REAL_BROWSER_SERVICE_HEALTHY
        )
        monkeypatch.setattr(bh.httpx, "get", fake_get)
    else:

        def fake_healthy():
            h.events.append("preflight")
            if helper_raises is not None:
                raise helper_raises
            return healthy

        monkeypatch.setattr(bh, "browser_service_healthy", fake_healthy)
    return h


def _healthy_response(status="ok", browsable=None):
    body = {"status": status}
    if browsable is not None:
        body["browsable"] = browsable
    return SimpleNamespace(status_code=200, json=lambda: body)


@pytest.mark.django_db
class TestClaimPreflight:
    def test_dead_service_parks_at_claim(self, monkeypatch):
        """Plan §4 B5 RED anchor: a definitive /health False parks the row at
        claim time, releases the exec lock with the claim's owner token
        [R2-C2], and returns BEFORE the serializer hold and the graph."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        h = _harness(monkeypatch, healthy=False)
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_BROWSER_UNAVAILABLE, (
            "a dead gateway must park the row (browser_unavailable), not run"
        )
        assert job.completed_at is None, (
            "park is NON-terminal — the beat resumer must be able to flip it"
        )
        assert h.events == ["preflight", "park"], (
            "order discipline: pre-flight fires once after the claim and the "
            "park/return precedes the serializer scan and the graph"
        )
        assert h.events.count("route") == 0, "the graph must never start"
        assert len(h.park_calls) == 1
        park_job_id, park_reason = h.park_calls[0]
        assert park_job_id == job.id
        assert "browser_service" in park_reason, "the park carries the outage reason"
        assert len(h.lock.acquires) == 1
        owner = h.lock.acquires[0][1]
        assert h.lock.releases == [(job.id, owner)], (
            "R2-C2 LOAD-BEARING: the park path must release the exec lock "
            "with the SAME owner token the claim minted — a missed release "
            "strands the row forever (resumer refuses at acquire)"
        )

    def test_healthy_proceeds_byte_identical(self, monkeypatch):
        """§3.5e: healthy verdict → exactly one GET, then the pre-B5 flow
        byte-identically (serializer scan runs, graph starts, the finally
        releases the lock once)."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        h = _harness(monkeypatch, healthy=True)
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING, (
            "a healthy gateway must not disturb the run"
        )
        assert h.events[0] == "preflight", "one GET right after the claim"
        assert h.events.count("preflight") == 1
        assert h.events.count("slug") == 2, (
            "serializer scan + invocation scope still run (byte-identical)"
        )
        assert h.events.index("preflight") < h.events.index("slug"), (
            "pre-flight precedes the serializer hold"
        )
        assert h.events.count("route") == 1
        assert h.park_calls == []
        owner = h.lock.acquires[0][1]
        assert h.lock.releases == [(job.id, owner)], (
            "the finally-release contract is intact, exactly once"
        )

    @pytest.mark.real_health_gates
    def test_degraded_browsable_body_proceeds(self, monkeypatch):
        """§8.7 degraded semantics through the REAL verdict parser: a 200
        body ``status=degraded browsable=true`` is healthy → proceed."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        h = _harness(monkeypatch, use_real_helper=True)
        h.http_response = _healthy_response(status="degraded", browsable=True)
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert h.health_gets == [f"{bh.BROWSER_SERVICE_URL}/health"], (
            "exactly one /health GET at claim time"
        )
        assert job.status == ScrapeJob.STATUS_RUNNING
        assert h.park_calls == []
        assert h.events.count("route") == 1, "degraded+browsable proceeds"

    @pytest.mark.real_health_gates
    def test_503_real_helper_parks(self, monkeypatch):
        """§8.7: a 503 (dead / degraded_persistent) reads False through the
        REAL parser → park-not-burn at claim."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        h = _harness(monkeypatch, use_real_helper=True)
        h.http_response = SimpleNamespace(
            status_code=503, json=lambda: {"status": "dead"}
        )
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_BROWSER_UNAVAILABLE
        assert len(h.park_calls) == 1
        assert h.events.count("route") == 0
        owner = h.lock.acquires[0][1]
        assert h.lock.releases == [(job.id, owner)], "R2-C2 release on park"

    def test_kill_switch_off_is_byte_identical(self, monkeypatch):
        """§3.5e kill switch: ``BROWSER_PREFLIGHT_AT_CLAIM=0`` → no /health
        GET, no park, task proceeds exactly as pre-B5 (helper wired to
        return False — if the gate leaked, this would park)."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        monkeypatch.setenv(KILL_SWITCH, "0")
        h = _harness(monkeypatch, healthy=False)
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert "preflight" not in h.events, "kill switch: no GET issued"
        assert h.health_gets == []
        assert h.park_calls == []
        assert h.events.count("route") == 1
        assert job.status == ScrapeJob.STATUS_RUNNING
        src = inspect.getsource(wt.run_scrape_task)
        assert "browser_service_healthy" in src, (
            "the pre-flight must be wired inside the task body itself"
        )
        gate_src = inspect.getsource(wt._browser_preflight_at_claim_enabled)
        assert KILL_SWITCH in gate_src, (
            "the kill switch helper must read BROWSER_PREFLIGHT_AT_CLAIM"
        )

    def test_helper_raise_fails_open(self, monkeypatch, caplog):
        """Fail-open discipline: an exception inside the pre-flight must
        never take down healthy-job starts — proceed loudly, never park on a
        non-verdict."""
        import scraper.tasks as wt
        from scraper.models import ScrapeJob

        h = _harness(monkeypatch, helper_raises=RuntimeError("probe exploded"))
        job = _make_pending_job()

        with caplog.at_level(logging.WARNING, logger="scraper.tasks"):
            wt.run_scrape_task(job.id)

        job.refresh_from_db()
        assert job.status == ScrapeJob.STATUS_RUNNING, "fail-open: proceed"
        assert h.events.count("route") == 1
        assert h.park_calls == [], "park decisions ONLY on a definitive False"
        assert any("[BROWSER-PREFLIGHT]" in r.getMessage() for r in caplog.records), (
            "the fail-open escape must be loud"
        )

    def test_release_owner_matches_claim_even_after_park(self, monkeypatch):
        """Pin the exact owner-guarded release call shape: release is called
        with (job_id, owner) where owner is the pid:hex token minted at
        claim — verifiable only because the fake lock records both sides."""
        import scraper.tasks as wt

        h = _harness(monkeypatch, healthy=False)
        job = _make_pending_job()

        wt.run_scrape_task(job.id)

        assert len(h.lock.acquires) == 1 and len(h.lock.releases) == 1, (
            "park path: exactly one acquire (the claim) and one release — "
            "the try/finally release must NOT also run"
        )
        assert h.lock.releases[0][0] == job.id
        assert h.lock.releases[0][1] == h.lock.acquires[0][1]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
