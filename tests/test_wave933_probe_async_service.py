"""[wave-93.3 D1 — SERVICE side] /probe-single async submit+poll lane.

Worker commit 0fbd653 landed the poll/replay contract
(``webapp/agents/tools/probe_tools.py:_probe_rung_async``):

    POST /probe-single/async  → 202 {"pending": true, "poll_id", "poll_after_s"}
                                (404/501 latch the worker to the legacy sync
                                path; 429 re-raised for park precedence)
    GET  /probe-single/poll/{id} → 202 pending {"pending", "poll_id", "age_s",
                                "poll_after_s"} | terminal ANY-status REPLAY
                                (200 genuine / 504 deadline / 500 exception —
                                the worker's raise_for_status() then classifies
                                byte-identically, the B1 contract) | 404
                                {"success": false, "pending": false,
                                "expired": true} for unknown/expired ids.

The service side is a stdlib-only registry (``browser_service/probe_async.py``)
plus routes in ``browser_service/server.py``. Loads:

- GAP A (single-owner slot release): the per-entry ``released`` flag is the
  ONLY gate on ``_probe_slot_release`` — the executor-thread settle, the poll
  terminal pop and the reaper each consult+flip it under probe_async's
  ``_SLOT_LOCK``, so double release is impossible by construction
  (capacity.py:89-92 ``max(0, -1)`` underflow → over-admission was the
  hazard). Every async-lane slot-counter mutation (submit acquire AND every
  release) runs under the same lock; the sync lane stays event-loop-only.
- EXECUTOR PARITY (B3): the probe fn runs via ``_run_with_sustain_budget``
  INSIDE the worker thread (wave-92 contextvar semantics preserved) behind a
  ``future.result(timeout=request_timeout + 30)`` deadline arm — on deadline:
  ``_ephemeral_abandon`` + 504-deadline cache + single-owner release, exactly
  the legacy sync arm's shape.
- REAPER: 15s lifespan task; a not-done rung whose last activity
  (max(created, last_poll)) + payload_timeout + TTL_EXTRA has passed is
  abandoned and its entry caches the 504 shape so a LATE POLL replays the 504
  exactly like the sync deadline arm (R13 #18: a recently-polled live rung is
  never killed); done-but-never-polled entries drop past CLAIM_GRACE.

Legacy ``/probe-single`` must stay byte-identical: the method_map construction
is a PURE HOIST into ``_build_probe_method_map(request, call_id)`` shared by
both routes — the six pinned outcome shapes (200 / 200-None-blocked / 400 /
429-memory / 429-slots / 504 / 500) keep their exact source.

probe_async.py is fastapi-free + stdlib-only, so it loads in the django test
image via the file-location harness (the selfheal W9 idiom — the stub package
is unnecessary for a module with no relative imports). server.py source is
pinned/​exec'd (f1/D5 pattern); no TestClient — fastapi is absent here and the
routes are pinned by source + the container E2E.

Run from repo root (SERIALIZED — never two concurrent pytest runs):
    flock /tmp/wave933_pytest.lock -c 'docker compose exec -T -w /app/webapp \
        django python -m pytest ../tests/test_wave933_probe_async_service.py -q'
"""
from __future__ import annotations

import concurrent.futures
import importlib.util
import os
import pathlib
import re
import sys
import threading
import time
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE_ASYNC_PATH = os.path.join(ROOT, "browser_service", "probe_async.py")
SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")
CAPACITY_PATH = os.path.join(ROOT, "browser_service", "capacity.py")

POLL_AFTER_S = 3

# B2: the async route reuses SingleProbeRequest VERBATIM (ge=10 le=300) — no
# second request model may appear.
ACCEPT_ENV = "SCRAPER_PROBE_ASYNC_ACCEPT"
MAX_PENDING_ENV = "SCRAPER_PROBE_ASYNC_MAX_PENDING"
TTL_EXTRA_ENV = "SCRAPER_PROBE_ASYNC_TTL_EXTRA_S"
CLAIM_GRACE_ENV = "SCRAPER_PROBE_ASYNC_CLAIM_GRACE_S"

# The legacy None-result 200 shape (server.py probe_single) — the async lane's
# cached 200 for a None verdict must carry the SAME keys/values.
LEGACY_NONE_SHAPE = {
    "success": False,
    "proxy_tier": "none",
    "status_code": 0,
    "title": "",
    "body_length": 0,
    "needs_browser": True,
    "blocked": True,
    "jsonld": [],
    "meta": {},
    "selector_results": {},
    "error": "Method returned no result",
}


def _server_src() -> str:
    return pathlib.Path(SERVER_PATH).read_text(encoding="utf-8")


def _capacity_src() -> str:
    return pathlib.Path(CAPACITY_PATH).read_text(encoding="utf-8")


# ── probe_async file-location harness (stdlib-only module, no fastapi) ──────

_SEQ = iter(range(10000))


def _load_probe_async() -> types.ModuleType:
    """Load browser_service/probe_async.py BY PATH (fresh module each call —
    registry state and injected hooks are module-level, so tests never share
    them). browser_service/__init__ imports server → fastapi (absent in this
    image), which is exactly why the module itself must stay fastapi-free."""
    if not os.path.exists(PROBE_ASYNC_PATH):
        pytest.fail(
            "browser_service/probe_async.py does not exist yet "
            "(wave-93.3 D1 service side not implemented)"
        )
    spec = importlib.util.spec_from_file_location(
        f"probe_async_w933_{next(_SEQ)}", PROBE_ASYNC_PATH
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RegistryHarness:
    """Fresh probe_async module + counting hooks for the single-owner pin."""

    def __init__(self):
        self.mod = _load_probe_async()
        self.releases: list[str] = []
        self.abandons: list[str] = []
        self.mod.async_configure(
            slot_release=lambda: self.releases.append("r"),
            abandon=lambda call_id: self.abandons.append(call_id) or 1,
        )

    def future(self) -> concurrent.futures.Future:
        return concurrent.futures.Future()

    def submit(self, poll_id, future, call_id=None, payload_timeout=90.0, method=None):
        self.mod.async_submit(poll_id, future, call_id, payload_timeout, method=method)
        return poll_id

    def entry(self, poll_id) -> dict:
        entry = self.mod._ASYNC_PROBES.get(poll_id)
        assert entry is not None, f"entry {poll_id} missing from the registry"
        return entry

    def age(self, poll_id, by_s: float) -> None:
        """Backdate an entry's activity so the reaper's deadline math fires."""
        now = time.monotonic()
        e = self.entry(poll_id)
        e["created"] = now - by_s
        if e["last_poll"]:
            e["last_poll"] = now - by_s
        if e.get("settled_at"):
            e["settled_at"] = now - by_s


@pytest.fixture
def reg() -> RegistryHarness:
    return RegistryHarness()


# ── 1. submit / poll-pending / poll-terminal lifecycle ──────────────────────


class TestSubmitPollLifecycle:
    def test_submit_then_poll_is_pending_and_keeps_the_entry(self, reg):
        pid = reg.submit("p1", reg.future())
        kind, age_s = reg.mod.async_poll(pid, time.monotonic())
        assert kind == "pending"
        assert age_s >= 0
        assert pid in reg.mod._ASYNC_PROBES, (
            "a pending poll must RE-INSERT the entry (pop-then-reinsert keeps "
            "single-owner semantics under the lock)"
        )
        assert reg.entry(pid)["last_poll"] > 0, "last_poll must stamp activity"

    def test_pending_body_shape_matches_worker_contract(self, reg):
        pid = reg.submit("p2", reg.future())
        kind, _ = reg.mod.async_poll(pid, time.monotonic())
        assert kind == "pending"  # the ROUTE adds poll_id/poll_after_s

    def test_terminal_poll_returns_cached_status_and_body(self, reg):
        pid = reg.submit("p3", reg.future(), method="cloak_residential")
        assert reg.mod.async_settle(pid, 200, {"success": True, "method": "cloak_residential"})
        outcome = reg.mod.async_poll(pid, time.monotonic())
        assert outcome[0] == "terminal"
        assert outcome[1] == 200
        assert outcome[2] == {"success": True, "method": "cloak_residential"}
        # terminal pop: a second poll of the same id is unknown/expired
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "missing"

    def test_poll_after_future_done_without_settle_crash_pulls_the_future(self, reg):
        """Wrapper-crash belt: a done future with no cached result pulls the
        exception into the legacy 500 arm's shape (raise_for_status still
        classifies infra byte-identically)."""
        fut = reg.future()
        pid = reg.submit("p4", fut, method="uc_residential")
        fut.set_exception(ValueError("boom"))
        outcome = reg.mod.async_poll(pid, time.monotonic())
        assert outcome[0] == "terminal"
        assert outcome[1] == 500
        body = outcome[2]
        assert body["success"] is False
        assert body["method"] == "uc_residential"
        assert "boom" in body["error"]

    def test_missing_poll_id_is_missing(self, reg):
        assert reg.mod.async_poll("nope", time.monotonic())[0] == "missing"

    def test_worker_can_never_outrun_its_registration(self, reg):
        """REGRESSION (live-stack smoke): an instant rung (fingerprint* fails
        in ms) used to settle — or hit the settled-bail — while the route was
        still between executor-submit and registration, leaving a cacheless
        done future that crash-pulled a 500. The route now registers FIRST
        (placeholder future) and attaches the real future synchronously
        before the 202."""
        pid = reg.submit("race1", None, method="fingerprint_chrome_none")
        # the worker races ahead: settles BEFORE the attach
        assert reg.mod.async_settle(pid, 200, {"success": False, "blocked": True}) is True
        real = concurrent.futures.Future()
        real.set_result(None)  # executor future done (wrapper returned)
        reg.mod.async_attach_future(pid, real)
        outcome = reg.mod.async_poll(pid, time.monotonic())
        assert outcome == ("terminal", 200, {"success": False, "blocked": True}), (
            "the cached settle must win over the bare done future"
        )

    def test_placeholder_future_polls_pending_until_attach(self, reg):
        pid = reg.submit("race2", None)
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "pending", (
            "a placeholder future must read as pending, never terminal"
        )
        real = concurrent.futures.Future()
        reg.mod.async_attach_future(pid, real)
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "pending"


# ── 2. GAP A — single-owner slot release ────────────────────────────────────


class TestSingleOwnerRelease:
    def test_settle_then_poll_terminal_releases_exactly_once(self, reg):
        pid = reg.submit("s1", reg.future())
        assert reg.mod.async_settle(pid, 200, {"success": True})
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "terminal"
        assert reg.releases == ["r"], (
            "the poll-terminal path must see released=True and skip the slot "
            "release the executor settle already did (GAP A)"
        )

    def test_double_settle_is_one_release(self, reg):
        pid = reg.submit("s2", reg.future())
        assert reg.mod.async_settle(pid, 200, {"a": 1}) is True
        assert reg.mod.async_settle(pid, 504, {"b": 2}) is False, (
            "the second settle lost the single-owner race — no cache overwrite, "
            "no second release"
        )
        outcome = reg.mod.async_poll(pid, time.monotonic())
        assert outcome[1:] == (200, {"a": 1}), "the FIRST terminal cache wins"
        assert reg.releases == ["r"]

    def test_poll_terminal_releases_when_executor_lost_the_race(self, reg):
        """The inverted race: the entry reaches poll-terminal WITHOUT a settle
        (crash-pull path) — the poll is the release owner and the late settle
        is a no-op."""
        fut = reg.future()
        pid = reg.submit("s3", fut, method="cloak_none")
        fut.set_result({"success": True})
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "terminal"
        assert reg.releases == ["r"]
        assert reg.mod.async_settle(pid, 200, {"late": True}) is False

    def test_reaper_never_double_releases_a_settled_entry(self, reg):
        pid = reg.submit("s4", reg.future())
        reg.mod.async_settle(pid, 200, {"success": True})
        reg.age(pid, 10_000)
        reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert reg.releases == ["r"], "reaper must consult the released flag"

    def test_slot_acquire_serializes_through_the_same_lock(self, reg):
        acquires: list[int] = []

        def _acq():
            acquires.append(1)
            return True

        assert reg.mod.async_slot_acquire(_acq) is True
        assert acquires == [1]

        def _deny():
            return False

        assert reg.mod.async_slot_acquire(_deny) is False


# ── 3. reaper — TTL abandon, live-rung immunity, grace drops ────────────────


class TestReaper:
    def test_recent_live_rung_is_never_abandoned(self, reg):
        pid = reg.submit("r1", reg.future(), call_id="probe-single-async-1", payload_timeout=90.0)
        reg.age(pid, 60.0)  # well inside 90 + 120
        reg.mod.async_poll(pid, time.monotonic())  # stamp last_poll = NOW
        rep = reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert rep["abandoned"] == 0
        assert reg.abandons == [], "R13 #18: a recently-polled live rung is never killed"
        assert reg.mod.async_poll(pid, time.monotonic())[0] == "pending"

    def test_aged_unpolled_rung_is_abandoned_with_504_cache(self, reg):
        pid = reg.submit(
            "r2", reg.future(), call_id="probe-single-async-2",
            payload_timeout=90.0, method="uc_residential",
        )
        reg.age(pid, 90.0 + 120.0 + 1.0)  # past payload_timeout + ttl_extra
        reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert reg.abandons == ["probe-single-async-2"], "the abandon hook fires with call_id"
        assert reg.releases == ["r"], "the reaper releases the slot exactly once"
        outcome = reg.mod.async_poll(pid, time.monotonic())
        # B1: the late poll REPLAYS the 504 deadline shape exactly like sync
        assert outcome[0] == "terminal"
        assert outcome[1] == 504
        assert outcome[2] == {
            "success": False,
            "method": "uc_residential",
            "error": "Probe deadline exceeded",
        }

    def test_reaper_keeps_the_abandoned_entry_for_the_late_poll(self, reg):
        pid = reg.submit("r3", reg.future(), payload_timeout=90.0)
        reg.age(pid, 90.0 + 120.0 + 1.0)
        reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert pid in reg.mod._ASYNC_PROBES, (
            "the 504 cache is only replayable if the entry survives the reaper"
        )

    def test_http_rung_call_id_none_skips_the_abandon_hook(self, reg):
        pid = reg.submit("r4", reg.future(), call_id=None, payload_timeout=90.0)
        reg.age(pid, 90.0 + 120.0 + 1.0)
        reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert reg.abandons == [], "HTTP/fingerprint rungs launch nothing — no abandon"
        assert reg.releases == ["r"], "the slot exemption means no slot to release"

    def test_abandon_condition_keys_on_last_activity_not_created(self, reg):
        """created may be old; a FRESH last_poll keeps the rung alive — the
        condition is max(created, last_poll) + payload_timeout + ttl_extra."""
        pid = reg.submit("r5", reg.future(), payload_timeout=90.0)
        reg.age(pid, 1000.0)  # created far in the past
        reg.mod.async_poll(pid, time.monotonic())  # polled NOW
        rep = reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert rep["abandoned"] == 0, "the fresh poll resets the abandon deadline"

    def test_done_unclaimed_entry_drops_past_claim_grace(self, reg):
        pid = reg.submit("r6", reg.future(), payload_timeout=90.0)
        reg.mod.async_settle(pid, 200, {"success": True})  # done + never polled
        reg.age(pid, 301.0)
        rep = reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert rep["dropped"] == 1
        assert pid not in reg.mod._ASYNC_PROBES
        assert reg.releases == ["r"], "settle already released — reaper adds nothing"

    def test_crash_orphan_done_unreleased_force_releases_and_drops(self, reg):
        fut = reg.future()
        pid = reg.submit("r7", fut, payload_timeout=90.0)
        fut.set_exception(RuntimeError("worker thread died"))  # done, NEVER settled
        reg.age(pid, 301.0)
        rep = reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert rep["dropped"] == 1
        assert reg.releases == ["r"], "the reaper is the release owner of last resort"
        assert pid not in reg.mod._ASYNC_PROBES

    def test_within_grace_unclaimed_entry_survives(self, reg):
        pid = reg.submit("r8", reg.future(), payload_timeout=90.0)
        reg.mod.async_settle(pid, 200, {"success": True})
        reg.age(pid, 299.0)
        reg.mod.async_reap(time.monotonic(), ttl_extra=120.0, claim_grace=300.0)
        assert pid in reg.mod._ASYNC_PROBES, "claim grace must be honoured"


# ── 4. registry cap + snapshot + env helpers ────────────────────────────────


class TestRegistryCapAndEnv:
    def test_async_can_accept(self, reg):
        assert reg.mod.async_can_accept(1) is True
        reg.submit("c1", reg.future())
        assert reg.mod.async_can_accept(1) is False
        assert reg.mod.async_can_accept(2) is True

    def test_snapshot_is_log_safe(self, reg):
        reg.submit("n1", reg.future(), method="cloak_none")
        snap = reg.mod.async_snapshot()
        assert snap["pending"] == 1
        assert snap["entries"][0]["method"] == "cloak_none"
        assert snap["entries"][0]["released"] is False

    def test_ttl_extra_default_and_tolerance(self, reg, monkeypatch):
        monkeypatch.delenv(TTL_EXTRA_ENV, raising=False)
        assert reg.mod.async_ttl_extra_s() == 120.0
        for bad in ("", "junk", "-5", "0"):
            monkeypatch.setenv(TTL_EXTRA_ENV, bad)
            assert reg.mod.async_ttl_extra_s() == 120.0, f"{bad!r} → default"
        monkeypatch.setenv(TTL_EXTRA_ENV, "45")
        assert reg.mod.async_ttl_extra_s() == 45.0

    def test_claim_grace_default_and_tolerance(self, reg, monkeypatch):
        monkeypatch.delenv(CLAIM_GRACE_ENV, raising=False)
        assert reg.mod.async_claim_grace_s() == 300.0
        monkeypatch.setenv(CLAIM_GRACE_ENV, "junk")
        assert reg.mod.async_claim_grace_s() == 300.0
        monkeypatch.setenv(CLAIM_GRACE_ENV, "60")
        assert reg.mod.async_claim_grace_s() == 60.0

    def test_module_is_fastapi_free(self):
        src = pathlib.Path(PROBE_ASYNC_PATH).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:import|from)\s+(?:fastapi|asyncio)", src, re.M), (
            "probe_async must import STDLIB ONLY — fastapi is absent in the "
            "django test image and the registry has no loop dependency"
        )


# ── 5. executor parity (B3) — _run_async_probe_entry exec harness ───────────


def _grab_entry_src() -> str:
    src = _server_src()
    m = re.search(
        r"^(def _run_async_probe_entry\(.*?)(?=^def |^@app\.|^async def |\Z)",
        src,
        re.M | re.S,
    )
    if not m:
        pytest.fail("_run_async_probe_entry not found in server.py (D1 not implemented)")
    return m.group(1)


class EntryHarness:
    """Exec the grabbed worker-body into a namespace whose collaborators are
    recording doubles (f1/D5 pattern); probe_async itself is the REAL module
    (fresh per harness) so the terminal cache + single-owner flip are the
    production code paths."""

    def __init__(self, deadline_slack: float = 0.05):
        self.pa = _load_probe_async()
        self.releases: list[str] = []
        self.abandons: list[str] = []
        self.eph_releases: list[str] = []
        self.pa.async_configure(
            slot_release=lambda: self.releases.append("r"),
            abandon=lambda call_id: self.abandons.append(call_id) or 1,
        )
        self.budget_timeouts: list[float] = []
        self.thread_ids: list[int] = []

        def _budget(timeout_s, fn):
            self.budget_timeouts.append(timeout_s)
            self.thread_ids.append(threading.get_ident())
            return fn()

        def _eph_abandon(call_id):
            self.abandons.append(f"eph:{call_id}")
            return 1

        self.ns = {
            "__name__": "t_w933_d1_entry",
            "probe_async": self.pa,
            "time": time,
            "threading": threading,
            "concurrent": concurrent,
            "logger": __import__("logging").getLogger("t_w933_d1_entry"),
            "_PROBE_ASYNC_DEADLINE_SLACK_S": deadline_slack,
            "_run_with_sustain_budget": _budget,
            "_ephemeral_abandon": _eph_abandon,
            "_ephemeral_release": lambda call_id: self.eph_releases.append(call_id),
        }
        exec(_grab_entry_src(), self.ns)

    def run(self, poll_id, call_id, request_timeout, method_map, method):
        """Submit the entry THEN run the wrapper body synchronously — the
        production order (the route registers the entry before the executor
        thread can observe it; a bare direct call would bail as 'missing')."""
        self.pa.async_submit(
            poll_id, concurrent.futures.Future(), call_id, request_timeout, method=method
        )
        self.ns["_run_async_probe_entry"](poll_id, call_id, request_timeout, method_map, method)


class TestExecutorParity:
    def test_success_arm_caches_200_result_and_releases_once(self):
        h = EntryHarness()
        h.run("e1", None, 90.0, {"cloak_none": lambda: {"success": True}}, "cloak_none")
        outcome = h.pa.async_poll("e1", time.monotonic())
        assert outcome[0] == "terminal"
        assert outcome[1] == 200
        assert outcome[2]["success"] is True
        assert "elapsed" in outcome[2], "the legacy handler stamps elapsed on every 200"
        assert h.releases == ["r"]
        assert h.budget_timeouts == [90.0], "B3: sustain budget set INSIDE the thread"
        assert h.thread_ids and h.thread_ids[0] != threading.get_ident(), (
            "the probe fn must run OFF the caller thread (loop-free wrapper)"
        )

    def test_sustain_budget_runs_in_the_inner_probe_thread(self):
        h = EntryHarness()
        h.run("e1b", None, 90.0, {"cloak_none": lambda: {"success": True}}, "cloak_none")
        main = threading.get_ident()
        assert h.thread_ids[0] not in (main,), "contextvar set inside the worker thread"

    def test_none_result_caches_the_legacy_blocked_shape(self):
        h = EntryHarness()
        h.run("e2", None, 90.0, {"fingerprint_chrome_none": lambda: None}, "fingerprint_chrome_none")
        outcome = h.pa.async_poll("e2", time.monotonic())
        assert outcome[0] == "terminal"
        status, body = outcome[1], outcome[2]
        assert status == 200, "the legacy 200-None-blocked shape stays a 200"
        for key, val in LEGACY_NONE_SHAPE.items():
            assert body.get(key) == val, f"None-shape key {key} drifted from legacy"
        assert "elapsed" in body

    def test_exception_arm_caches_the_legacy_500_shape(self):
        h = EntryHarness()

        def _boom():
            raise ValueError("detonate")

        h.run("e3", "probe-single-async-x", 90.0, {"cloak_none": _boom}, "cloak_none")
        outcome = h.pa.async_poll("e3", time.monotonic())
        assert outcome[0] == "terminal"
        assert outcome[1] == 500
        body = outcome[2]
        assert body["success"] is False
        assert body["method"] == "cloak_none"
        assert body["error"] == "detonate"
        assert body["elapsed"] == 0
        assert h.releases == ["r"]

    def test_deadline_arm_abandons_and_caches_the_504_shape(self):
        h = EntryHarness(deadline_slack=0.05)

        def _slow():
            time.sleep(2.0)
            return {"success": True}

        started = time.monotonic()
        h.run("e4", "probe-single-async-4", 0.05, {"cloak_residential": _slow}, "cloak_residential")
        assert time.monotonic() - started < 1.5, "the deadline arm must not wait out the probe"
        assert h.abandons == ["eph:probe-single-async-4"], "deadline kills the launched roots"
        outcome = h.pa.async_poll("e4", time.monotonic())
        assert outcome[0] == "terminal"
        assert outcome[1] == 504
        assert outcome[2] == {
            "success": False,
            "method": "cloak_residential",
            "error": "Probe deadline exceeded",
        }
        assert h.releases == ["r"]

    def test_deadline_arm_on_http_rung_skips_abandon_but_still_504s(self):
        h = EntryHarness(deadline_slack=0.05)
        h.run("e5", None, 0.05, {"direct_http": lambda: time.sleep(2.0)}, "direct_http")
        assert h.abandons == [], "call_id None → nothing launched → nothing to kill"
        outcome = h.pa.async_poll("e5", time.monotonic())
        assert outcome[1:] == (
            504,
            {"success": False, "method": "direct_http", "error": "Probe deadline exceeded"},
        )

    def test_settled_entry_at_start_bails_without_launching(self):
        """A queued wrapper whose entry the reaper already settled must not
        launch a probe nobody will ever poll (legacy wait_for cancels queued
        work — this is that parity). Invokes the wrapper DIRECTLY: the
        harness's auto-submit would overwrite the pre-settled entry, while
        production's queued body always faces an ALREADY-registered one."""
        h = EntryHarness()
        h.pa.async_submit("e6", concurrent.futures.Future(), None, 90.0, method="cloak_none")
        h.pa.async_settle("e6", 504, {"success": False, "error": "Probe deadline exceeded"})
        assert h.releases == ["r"], "sanity: the settle owned the release"
        launched = []
        h.ns["_run_async_probe_entry"](
            "e6", "probe-single-async-6", 90.0,
            {"cloak_none": lambda: launched.append(1)}, "cloak_none",
        )
        assert launched == [], "a settled entry must not launch"
        assert h.releases == ["r"], "the bail must not add a second release"
        assert h.eph_releases == ["probe-single-async-6"], (
            "the bail still flows through the finally: the ephemeral entry is popped"
        )

    def test_ephemeral_release_runs_on_every_exit_path(self):
        for name, call_id, fn in (
            ("success", "probe-single-async-7", lambda: {"success": True}),
            ("exception", "probe-single-async-8", None),
            ("none", "probe-single-async-9", lambda: None),
        ):
            h = EntryHarness()
            if fn is None:
                def _boom():
                    raise RuntimeError("x")
                fn = _boom
            h.run(name, call_id, 90.0, {"cloak_none": fn}, "cloak_none")
            assert h.eph_releases == [call_id], (
                f"{name}: the wrapper finally releases the ephemeral entry like "
                "the legacy handler's finally"
            )


# ── 6. server.py source pins — routes, model, executor, lifespan ────────────


class TestServerSourcePins:
    def test_async_routes_exist(self):
        src = _server_src()
        assert '@app.post("/probe-single/async")' in src
        assert '@app.get("/probe-single/poll/{poll_id}")' in src

    def test_b2_async_route_uses_single_probe_request_verbatim(self):
        src = _server_src()
        m = re.search(
            r'@app\.post\("/probe-single/async"\)\nasync def (\w+)\(([^)]*)\)', src
        )
        assert m, "the async submit route handler is missing"
        assert "SingleProbeRequest" in m.group(2), (
            "B2: the async route must bind SingleProbeRequest VERBATIM "
            "(ge=10 le=300 — timeout=300 must not 422)"
        )
        assert not re.search(r"class \w*AsyncProbe\w*Request", src), (
            "no second request model — B2 forbids a divergent copy"
        )

    def test_async_executor_defined_beside_probe_executor(self):
        src = _server_src()
        m = re.search(
            r"^PROBE_ASYNC_EXECUTOR\s*=\s*ThreadPoolExecutor\(([^)]*)\)", src, re.M
        )
        assert m, "PROBE_ASYNC_EXECUTOR must be defined beside PROBE_EXECUTOR"
        assert "max_workers=2" in m.group(1), "parity with PROBE_EXECUTOR's 2 workers"
        assert 'thread_name_prefix="probe_async"' in m.group(1)

    def test_deadline_slack_constant_is_the_legacy_thirty(self):
        src = _server_src()
        m = re.search(r"^_PROBE_ASYNC_DEADLINE_SLACK_S\s*=\s*([0-9.]+)", src, re.M)
        assert m, "the deadline slack constant must be declared"
        assert float(m.group(1)) == 30.0, "legacy deadline arm is request.timeout + 30"

    def test_submit_returns_202_after_executor_commit(self):
        src = _server_src()
        m = re.search(r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )', src, re.S)
        assert m
        body = m.group(1)
        assert "PROBE_ASYNC_EXECUTOR.submit(" in body, (
            "NOT run_in_executor — nobody awaits the async lane's probe"
        )
        assert "async_submit(" in body
        assert '"pending": True' in body and '"poll_after_s"' in body

    def test_route_gate_order_400_memory_slots_cap(self):
        # [wave-93.5] the 501 kill-switch arm is deleted — gate order is now
        # 400 → memory → slots → registry cap, with no accept gate.
        src = _server_src()
        m = re.search(r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )', src, re.S)
        assert m
        body = m.group(1)
        assert "Unknown method:" in body, "400 mirrors the legacy body shape"
        assert "async_unsupported" not in body, "501 is never emitted"
        assert "_admit(" in body, "browser-launching rungs keep the memory gate"
        assert "memory_pressure" in body
        assert '_record_reject("probe_slots")' in body, "slot-429 reject parity"
        assert "probe_slots_busy" in body
        assert 'error_class="async_full"' in body
        assert "async_can_accept(" in body

    def test_poll_route_replays_original_status(self):
        src = _server_src()
        m = re.search(
            r'@app\.get\("/probe-single/poll/\{poll_id\}"\)(.*?)(?=\n@app\.|\n@app )', src, re.S
        )
        assert m
        body = m.group(1)
        assert "async_poll(" in body
        assert "expired" in body and '"pending": False' in body
        # B1: the terminal replay uses the CACHED status, not a hardcoded one
        assert "JSONResponse(status_code=" in body

    def test_capacity_comment_notes_the_async_lane_lock(self):
        src = _capacity_src()
        assert "probe_async" in src, (
            "capacity.py's slot-counter comment must note the async lane "
            "serializes through probe_async's _SLOT_LOCK"
        )

    def test_probe_async_slot_mutations_under_slot_lock(self):
        src = pathlib.Path(PROBE_ASYNC_PATH).read_text(encoding="utf-8")
        assert "with _SLOT_LOCK:" in src
        release = re.search(
            r"def _release_locked\(.*?(?=\ndef |\Z)", src, re.S
        )
        assert release, "_release_locked (the single-owner gate) must exist"
        assert "with _SLOT_LOCK:" in release.group(0)
        assert 'entry["released"] = True' in release.group(0)
        for fn in ("async_settle", "async_poll", "async_reap"):
            m = re.search(rf"def {fn}\(.*?(?=\ndef |\Z)", src, re.S)
            assert m and "_release_locked(" in m.group(0), (
                f"{fn} must consult+flip the released flag via _release_locked"
            )

    def test_async_route_acquire_goes_through_the_lock(self):
        src = _server_src()
        m = re.search(r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )', src, re.S)
        assert m
        assert "async_slot_acquire(" in m.group(1), (
            "GAP A: the submit-time slot acquire must serialize under "
            "probe_async's _SLOT_LOCK like every release"
        )

    def test_lifespan_registers_and_cancels_the_reaper_task(self):
        src = _server_src()
        assert "async def _periodic_async_probe_reap(" in src
        assert re.search(
            r"async_probe_reaper_task\s*=\s*asyncio\.create_task\(_periodic_async_probe_reap\(\)\)",
            src,
        ), "the reaper task is created in the grouped fast-lane lifespan region"
        assert re.search(r"async_probe_reaper_task\.cancel\(\)", src), (
            "the reaper is cancelled in the same finally"
        )
        assert "SCRAPER_PROBE_ASYNC_TTL_EXTRA_S" in src
        assert "SCRAPER_PROBE_ASYNC_CLAIM_GRACE_S" in src

    def test_env_knob_names_declared(self):
        # [wave-93.5] the ACCEPT switch is deleted (absence pin); the
        # registry-cap knob survives.
        src = _server_src()
        assert ACCEPT_ENV not in src, "SCRAPER_PROBE_ASYNC_ACCEPT is deleted"
        assert MAX_PENDING_ENV in src

    def test_dead_switch_accept_env_cannot_disable_the_lane(self, monkeypatch):
        """[wave-93.5] dead-switch regression: with the old revert value set,
        the route has no disabled arm to consult — 501 is never emitted and
        the accept path is unconditional."""
        monkeypatch.setenv(ACCEPT_ENV, "0")
        src = _server_src()
        assert "_probe_async_accept_enabled" not in src
        assert "async_unsupported" not in src
        route = re.search(
            r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )', src, re.S
        )
        assert route and "501" not in route.group(1)

    def test_server_wires_the_configure_hooks(self):
        src = _server_src()
        assert re.search(
            r"probe_async\.async_configure\(", src
        ), "server must inject slot_release=_probe_slot_release + abandon=_ephemeral_abandon"


# ── 7. legacy /probe-single stays byte-identical (pure-hoist proof) ─────────


def _grab_handler_src(pattern: str) -> str:
    src = _server_src()
    m = re.search(pattern, src, re.S)
    assert m, f"handler span not found for {pattern[:48]}"
    return m.group(1)


class TestLegacyHandlerPurity:
    LEGACY_SPAN = r'@app\.post\("/probe-single"\)(.*?)(?=\n@app\.post\("/probe-single/async"\))'

    def test_six_outcome_shapes_unchanged_in_the_legacy_handler(self):
        body = _grab_handler_src(self.LEGACY_SPAN)
        # 400 unknown method
        assert '"Unknown method: {method}. Valid: {list(method_map.keys())}"' in body
        # 429 memory gate
        assert '"memory pressure ({(verdict[\'mem_ratio\'] or 0):.0%} of cgroup "' in body
        assert 'error_class="memory_pressure"' in body
        # 429 slots
        assert "probe slots busy with concurrent " in body
        assert 'error_class="probe_slots_busy"' in body
        assert '_record_reject("probe_slots")' in body
        # 200 None-blocked shape — every key, byte-exact
        assert '"Method returned no result"' in body
        for key in ('"proxy_tier": "none"', '"needs_browser": True', '"blocked": True',
                    '"selector_results": {}'):
            assert key in body, f"legacy None-shape key {key} drifted"
        # 504 deadline
        assert '"error": "Probe deadline exceeded"' in body
        # 500 exception
        assert '"error": str(exc)[:500]' in body
        # finally releases
        assert "_ephemeral_release(call_id)" in body
        assert "_probe_slot_release()" in body

    def test_method_map_is_a_pure_hoist_shared_by_both_routes(self):
        src = _server_src()
        m = re.search(
            r"def _build_probe_method_map\(request[^)]*call_id[^)]*\).*?(?=\ndef |\nasync def |\Z)",
            src,
            re.S,
        )
        assert m, "_build_probe_method_map(request, call_id) must exist"
        builder = m.group(0)
        for key in (
            '"direct_http"', '"direct_http_datacenter"', '"direct_http_residential"',
            '"fingerprint_chrome_none"', '"fingerprint_safari184_residential"',
            '"playwright_none"', '"playwright_residential"',
            '"cloak_none"', '"cloak_datacenter"', '"cloak_residential"',
            '"uc_chrome_none"', '"uc_chrome_datacenter"', '"uc_chrome_residential"',
            '"uc_residential"',
        ):
            assert key in builder, f"the hoisted map lost {key}"
        assert "launch_hook" in builder, "launch hooks moved WITH the map"
        # both routes consume the builder; the legacy handler no longer inlines
        legacy = _grab_handler_src(self.LEGACY_SPAN)
        assert "_build_probe_method_map(" in legacy
        assert '"direct_http": lambda: _try_direct_http(' not in legacy, (
            "the dict literal must move — an inline copy would drift"
        )
        async_route = _grab_handler_src(
            r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )'
        )
        assert "_build_probe_method_map(" in async_route

    def test_no_route_shadowing(self):
        """FastAPI matches exact paths — the two POST decorators must be
        distinct literals so the async route can never swallow legacy traffic
        (the selfheal canary posts legacy directly)."""
        src = _server_src()
        assert src.count('@app.post("/probe-single")') == 1
        assert src.count('@app.post("/probe-single/async")') == 1
        assert src.count('@app.get("/probe-single/poll/{poll_id}")') == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
