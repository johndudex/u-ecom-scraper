import asyncio
import concurrent.futures
import glob
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import functools  # F1: run_in_executor takes no kwargs — bind via partial

from typing import Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from . import probe_async
from .browser_pool import browser_pool
from .capacity import (
    GLOBAL_MEMORY_GATE_RATIO,
    PROBE_MAX_CONCURRENT,
    _cgroup_memory_ratio,
    _probe_slot_release,
    _probe_slot_try_acquire,
    probe_slots_in_use,
)
from .config import get_proxy_config
from .probe import (
    _hard_kill_tree,
    _launch_health_snapshot,
    _thread_pool_name,
    bump_launch_generation,
    launch_poison_snapshot,
    launch_window_stats,
    run_probe,
    render_page,
    sustain_caller_budget_s,
)
from .recycle_policy import (
    BROWSER_PROACTIVE_RECYCLE,
    BROWSER_RECYCLE_RATIO,
    BROWSER_RECYCLE_SUSTAINED_S,
    MCP_IDLE_RECYCLE,
    MCP_IDLE_RECYCLE_COOLDOWN_S,
    SustainedPressureTracker,
    mcp_recycle_due,
)
from .render_gate import render_gate_arm, render_gate_note, render_gate_satisfied as _render_gate_satisfied
from .scraper_runner import run_scraper_script

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)

PROBE_LOCK = asyncio.Lock()

CLEANUP_INTERVAL = 1800
CDP_LIVENESS_INTERVAL = 15
# Require N consecutive probe misses before restarting Chrome. The old value of
# 1 meant a single transient 3s-timeout probe blip (Chrome busy serving a real
# /scrape, or a momentary stall) SIGTERM'd a healthy Chrome — and since the
# liveness loop is NOT gated on /scrape activity, this manufactured a ~30-min
# restart storm that showed up as "CDP liveness DOWN" in 81 events with ZERO
# real Chrome crashes in 111 jobs. 3 tolerates blips without masking a real
# sustained death (3 × 15s = 45s of confirmed unresponsiveness).
CDP_MAX_CONSECUTIVE_FAILURES = 3

PERSISTENT_CHROME_PIDS: set[int] = set()
mcp_process: Optional[subprocess.Popen] = None

# ── /navigate config ─────────────────────────────────────────────────────
# Process start (wall clock) — /health's uptime. time.monotonic() was WRONG
# there: it reads as time since an arbitrary epoch (host boot), so the metric
# reported the RAILWAY HOST's uptime, not this process's (a 97-day "uptime"
# on a service deployed yesterday). Restarts are now actually visible.
PROCESS_START = time.time()
# Independent of PROBE_LOCK and /scrape. Bounds concurrent ephemeral browsers
# to the memory budget; excess callers get 429 + retry_after.
NAVIGATE_MAX_CONCURRENT = int(os.environ.get("NAVIGATE_MAX_CONCURRENT", "3"))
NAVIGATE_MAX_QUEUE = int(os.environ.get("NAVIGATE_MAX_QUEUE", "4"))
MAX_NAVIGATE_HTML = 2_000_000
MAX_NAVIGATE_ACTIONS = 20
NAVIGATE_SEMAPHORE = asyncio.Semaphore(NAVIGATE_MAX_CONCURRENT)
# [wave-93.3 D2 groundwork] Lock shared by _record_nav_outcome (append side,
# /navigate request threads) and _nav_outcome_summary's prune+count region
# (fast health lane thread — pop-during-iteration is the hazard). Placed in
# the top-of-module block deliberately: source-exec test harnesses grab
# def-to-def spans and would swallow (and NameError on) any statement that
# references a name their namespace doesn't supply — nothing is grabbed
# before the first def.
_NAV_OUTCOMES_LOCK = threading.Lock()

# ── W4: dedicated executors ──────────────────────────────────────────────
# The default executor shared ONE pool between /navigate (multi-minute
# browser launches), /scrape (multi-minute subprocesses), /health's liveness
# probe, and the restart path. Under load, navigate/scrape work filled the
# pool and /health's probe NEVER RAN (dispatch on a saturated executor) —
# the blind-by-construction failure mode from the 502-window post-mortem.
# POOL INVARIANT: no endpoint may block on a call that itself runs on the
# same pool. The live instance is scraper_runner's crash-retry path POSTing
# /restart-cdp from inside a SCRAPE worker: /restart-cdp must therefore
# never share a pool with /scrape (it gets its own single thread; a restart
# is rare and serialized by browser_pool._restart_lock anyway).
NAVIGATE_EXECUTOR = ThreadPoolExecutor(
    max_workers=NAVIGATE_MAX_CONCURRENT, thread_name_prefix="navigate"
)
# W4 admission control: /scrape is admit-or-429 (no queueing — a queued
# caller's timeout clock lies because it starts at admission, not arrival).
SCRAPE_MAX_CONCURRENT = int(os.environ.get("SCRAPE_MAX_CONCURRENT", "2"))
SCRAPE_MAX_QUEUE = 0
SCRAPE_EXECUTOR = ThreadPoolExecutor(
    max_workers=SCRAPE_MAX_CONCURRENT, thread_name_prefix="scrape"
)
MISC_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="misc")
RESTART_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="restart")
# [wave-16 B1] The old health pool is gone: W6 removed the per-request
# /health dispatch (cached liveness), and B1 moved the boot warm-up + the 15s
# liveness loop onto MAINT_EXECUTOR with beat stamps — nothing dispatches on a
# dedicated health executor any more, so a one-worker pool would only be dead
# weight (tests pin its absence by name; do not reintroduce it here).
# B1-2: two more dedicated pools, closing the H1 hole. MISC_EXECUTOR(4) was
# the poison pool: the liveness loop, the cleanup cycle, tab reapers AND every
# /probe//render shared it — four hung graceful closes starved the watchdog
# silently and /health echoed stale caches forever (prod: a zombie MCP Chrome
# reported "alive" for 8+h). Since then:
#   MAINT_EXECUTOR — ONLY the background hygiene loops (liveness probes,
#     cleanup cycle, tab reapers). A hung probe/render can never starve them.
#   PROBE_EXECUTOR — /probe, /probe-single, /render (serialized among
#     themselves by PROBE_LOCK; 2 workers = one hung call still admits the
#     next instead of deadlocking the ladder).
# MISC_EXECUTOR remains for one-shot helpers with no other home, and every
# maintenance dispatch goes through _maint_task() for queue-latency visibility
# + heartbeats (/health's maint gauge) so a future starvation is VISIBLE
# within one cycle instead of silent.
MAINT_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="maint")
PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe")
# [wave-93.3 D1] the async probe lane's own pool (NOT run_in_executor — nobody
# awaits it; the 202 is committed right after .submit() returns). 2 workers =
# PROBE_EXECUTOR parity: one hung probe still admits the next. The probe fn
# itself runs on a short-lived daemon thread spawned INSIDE the worker body so
# the pooled thread can enforce the legacy `timeout + 30` deadline arm via
# future.result() — a thread poisoned by the sync-playwright guard dies with
# its run (fresh name every time), so the pool-swap machinery stays a sync-lane
# concern. The registry lives in the fastapi-free probe_async module.
PROBE_ASYNC_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe_async")

# [wave-93.3 D1] async lane knobs (call-time reads — flip without a redeploy).
# ACCEPT off → 501 async_unsupported (the worker latches to the legacy sync
# path on 501). MAX_PENDING caps the in-flight registry (429 async_full).
_ASYNC_ACCEPT_ENV = "SCRAPER_PROBE_ASYNC_ACCEPT"
_ASYNC_MAX_PENDING_ENV = "SCRAPER_PROBE_ASYNC_MAX_PENDING"
_ASYNC_OFF_VOCAB = {"0", "false", "no", "off"}
_ASYNC_MAX_PENDING_DEFAULT = 16
# The legacy deadline arm's slack: asyncio.wait_for(..., request.timeout + 30)
# in probe_single. Named so the exec-harness tests can shrink it; the value is
# the legacy contract and must not drift.
_PROBE_ASYNC_DEADLINE_SLACK_S = 30.0
# The 202/pending hint the worker clamps to [1, 10].
_PROBE_ASYNC_POLL_AFTER_S = 3
_ASYNC_REAP_INTERVAL_S = 15.0


def _probe_async_accept_enabled() -> bool:
    raw = (os.environ.get(_ASYNC_ACCEPT_ENV) or "").strip().lower()
    return raw not in _ASYNC_OFF_VOCAB


def _probe_async_max_pending() -> int:
    raw = (os.environ.get(_ASYNC_MAX_PENDING_ENV) or "").strip()
    if not raw:
        return _ASYNC_MAX_PENDING_DEFAULT
    try:
        val = int(raw)
    except ValueError:
        return _ASYNC_MAX_PENDING_DEFAULT
    return val if val > 0 else _ASYNC_MAX_PENDING_DEFAULT


# ── [wave-92] sustained-probe caller budget ────────────────────────────────
# The sustain phase's wall-clock cap DERIVES from the actual caller budget
# (request.timeout), never a constant: the phase cap =
# caller_budget − elapsed_since_rung_start − 10s margin (probe._sustain_
# budget_s). The var MUST be set INSIDE the worker callable — loop.run_in_
# executor does NOT propagate the caller's context into the worker thread —
# and PROBE_EXECUTOR/NAVIGATE_EXECUTOR threads are long-lived and pooled,
# so the set is token-reset in a finally: a missing reset would leak one
# request's budget into the NEXT request that pooled thread runs.
def _run_with_sustain_budget(caller_timeout_s: float, fn):
    token = sustain_caller_budget_s.set(float(caller_timeout_s or 0))
    try:
        return fn()
    finally:
        sustain_caller_budget_s.reset(token)

# ── [wave-33 D2] probe-slot admission ────────────────────────────────────────
# [wave-91] PROBE_MAX_CONCURRENT + the slot counter/acquire/release moved to
# fastapi-free browser_service/capacity.py (imported above) so probe.py can
# mirror the admission line without importing server (fastapi). The acquire/
# release call sites below are unchanged.


# ── [wave-33 E1] windowed rejection counters ─────────────────────────────────
# /health's reject telemetry: per-kind monotonic timestamps in a 1h window.
# A lifetime counter cannot distinguish "the storm self-cleared" from "still
# rejecting" — the same lesson as the launch windows (T33-3). Kinds:
#   memory_gate  — every _admit refusal (any surface)
#   scrape_reject — /scrape refusals (busy-cap OR memory gate)
#   probe_slots  — D2 probe-slot exhaustion
_REJECT_EVENTS: dict = defaultdict(deque)
_REJECT_LOCK = threading.Lock()
_REJECT_WINDOW_S = 3600.0


def _record_reject(kind: str) -> None:
    now = time.monotonic()
    with _REJECT_LOCK:
        q = _REJECT_EVENTS[kind]
        q.append(now)
        while q and now - q[0] > _REJECT_WINDOW_S:
            q.popleft()


def _reject_counts() -> dict:
    now = time.monotonic()
    with _REJECT_LOCK:
        return {
            kind: sum(1 for ts in q if now - ts <= _REJECT_WINDOW_S)
            for kind, q in _REJECT_EVENTS.items()
        }


def _effective_capacity() -> dict:
    """[wave-33 E1] configured vs usable launch capacity per pool.

    A3 swaps restore the configured size, but current-generation blacklisted
    threads reduce what can actually launch — that gap IS the effective
    capacity (the 09-14 storm ran pools at 5-6ms instant-fails with the pool
    nominally intact).
    """
    snap = launch_poison_snapshot()
    poisoned_by_pool: dict = {}
    for thread_name in snap["poisoned_threads"]:
        pool = _thread_pool_name(thread_name)
        poisoned_by_pool[pool] = poisoned_by_pool.get(pool, 0) + 1
    return {
        pool: {
            "configured": size,
            "poisoned": poisoned_by_pool.get(pool, 0),
            "effective": size - poisoned_by_pool.get(pool, 0),
        }
        for pool, size in _POOL_SPEC.items()
    }

# ── [wave-33 T33-3] poisoned-executor swap ────────────────────────────────
# A sync-playwright guard event poisons a thread FOREVER (the 09-14/09-15 RCA:
# 5-6ms instant-fails, zero successes for hours, restart_chrome cures nothing
# — only the container recycle did). The in-process equivalent of that recycle:
# retire → drain → rebuild the pool, then bump the probe-side generation so
# replacement threads with recycled names are not born-guilty. Per-thread
# routing inside a ThreadPoolExecutor is not implementable — the pool swap is.
# Only pools that launch in-process browsers are swappable; /scrape spawns
# Chrome in subprocesses and has nothing to poison.
_POOL_SPEC = {"navigate": NAVIGATE_MAX_CONCURRENT, "probe": 2}
_SWAP_COOLDOWN_S = float(os.environ.get("EXECUTOR_SWAP_COOLDOWN_S", "600"))
_SWAP_LOCK = threading.Lock()
_LAST_SWAP_TS: dict[str, float] = {}
_SWAP_COUNTS: dict[str, int] = {}


def _swap_executor(name: str, reason: str) -> bool:
    """Rebuild a poisoned executor pool. Cooldown-gated (a launch-failure
    storm must not churn pools); one rebuild restores full pool capacity.

    Drain semantics: the old pool is shut down WITHOUT waiting — in-flight
    and queued tasks keep running to completion on the retired object (they
    are on threads that were never poisoned); new dispatch lands on the
    rebuild because call sites read the module global at dispatch time.
    """
    if name not in _POOL_SPEC:
        return False
    with _SWAP_LOCK:
        now = time.monotonic()
        if now - _LAST_SWAP_TS.get(name, float("-inf")) < _SWAP_COOLDOWN_S:
            logger.warning(
                "executor swap for %s skipped — inside %.0fs cooldown (%s)",
                name,
                _SWAP_COOLDOWN_S,
                reason,
            )
            return False
        old = globals().get(f"{name.upper()}_EXECUTOR")
        if old is None:  # defensive — spec and globals must agree
            return False
        rebuilt = ThreadPoolExecutor(
            max_workers=_POOL_SPEC[name], thread_name_prefix=name
        )
        globals()[f"{name.upper()}_EXECUTOR"] = rebuilt
        _LAST_SWAP_TS[name] = now
        _SWAP_COUNTS[name] = _SWAP_COUNTS.get(name, 0) + 1
    bump_launch_generation(name)  # recycled names must not stay blacklisted
    old.shutdown(wait=False, cancel_futures=False)
    logger.warning(
        "executor swap: %s pool rebuilt (gen bumped, %d threads) — %s; "
        "old pool draining",
        name,
        _POOL_SPEC[name],
        reason,
    )
    return True


def _maybe_swap_poisoned_pools() -> None:
    """Maintenance hook: swap the pool owning any current-generation poisoned
    thread. One swap per cycle — the generation bump covers the whole pool;
    the next cycle (15s) handles any other pool."""
    for thread_name in launch_poison_snapshot()["poisoned_threads"]:
        pool = _thread_pool_name(thread_name)
        if pool in _POOL_SPEC and _swap_executor(
            pool, f"poisoned thread {thread_name}"
        ):
            break

# B1-2 maintenance telemetry: submission stamps + completion heartbeats.
_MAINT_SUBMITTED: dict[str, float] = {}
_MAINT_BEATS: dict[str, float] = {}


def _maint_task(label: str, fn):
    """Wrap a maintenance callable for MAINT_EXECUTOR dispatch.

    Warns when the task sat queued >5s (pool-starvation signal — the H1
    failure mode, now loud), and stamps a completion heartbeat that /health
    surfaces as ``maint_beats_age_s``.
    """
    _MAINT_SUBMITTED[label] = time.monotonic()

    def _run():
        t0 = time.monotonic()
        waited = t0 - _MAINT_SUBMITTED.get(label, t0)
        if waited > 5.0:
            logger.warning(
                "maint: %s started %.1fs after submit — maintenance pool was saturated",
                label,
                waited,
            )
        try:
            return fn()
        finally:
            _MAINT_BEATS[label] = time.monotonic()

    return _run

# W4 /navigate pre-launch memory gate: refuse the fork when the cgroup is
# already near its ceiling — Errno 11 (fork EAGAIN) under pressure was the
# root cause of the prod 502 windows. Falls OPEN when the cgroup files are
# unreadable (non-Linux cgroup v2 layouts); set ≤0 to disable.
# [wave-91] GLOBAL_MEMORY_GATE_RATIO (the C1b gate for the OTHER browser
# surfaces) and the _cgroup_memory_ratio reader both moved to fastapi-free
# browser_service/capacity.py (imported above); _admit below is unchanged.
NAVIGATE_MEMORY_GATE_RATIO = float(os.environ.get("NAVIGATE_MEMORY_GATE_RATIO", "0.85"))


def _derived_retry_after(base: float | None = None) -> int:
    """Backpressure retry hint, clamped to [15, 60]s.

    The old hardcoded ``retry_after: 5`` manufactured retry storms: five
    seconds is inside the window where the memory pressure that caused the
    rejection is still building, so every client came back at the worst
    possible moment.
    """
    value = 15.0 if base is None else float(base)
    return int(min(max(value, 15.0), 60.0))


def _backpressure(
    status_code: int,
    error: str,
    retry_after: float | None = None,
    **extra,
) -> JSONResponse:
    """429/503 rejection with the retry hint in BOTH header and body.

    Older clients read only the body's ``retry_after``; the W8 template (and
    anything HTTP-standards-compliant) reads only the header. Emit both.
    """
    derived = _derived_retry_after(retry_after)
    content = {"success": False, "error": error, "retry_after": derived}
    content.update(extra)
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={"Retry-After": str(derived)},
    )


# ── W6/W7: /health truth — cached liveness, outcome counters, gauges ─────
# /health dispatches NOTHING: the 15s liveness loop owns the CDP probe and
# publishes each snapshot here; /health reads it synchronously. A per-request
# probe dispatch on a busy executor is what made /health blind by construction
# (dispatch on a saturated pool never ran). Warmed once in lifespan so the
# boot window isn't no_data.
_CDP_LIVENESS_CACHE: dict = {}
# [wave-14 job-133] MCP SERVER liveness — a separate question from "the MCP
# node process exists" (poll()) and "MCP Chrome's CDP answers" (mcp_cdp_alive):
# does the MCP server actually SERVE? A process can be up while wedged (the
# django agent sees tools/list hang → 0 tools → an agent phase burns its
# budget). The liveness loop issues a real HTTP probe of the SSE endpoint and
# publishes the verdict here; /health reads the cache and dispatches NOTHING.
# state ∈ {"up", "down", "unknown"} — unknown means "never probed", which is
# honest (it is NOT the same as down, and must not trip auto-restart logic).
_MCP_HTTP_CACHE: dict = {"state": "unknown", "checked_at": 0.0, "error": ""}
# [wave-14] periodic-hygiene gauge — how many browser tabs the shared MCP
# Chrome is holding. Tab pileup is a slow memory leak the tab reaper bounds;
# /health exposes the CURRENT count (updated by the reaper's cycle).
_MCP_PAGE_COUNT: dict = {"count": None, "checked_at": 0.0}

MCP_HTTP_PORT = int(os.environ.get("MCP_HTTP_PORT", "8111"))
MCP_HTTP_PROBE_TIMEOUT_S = float(os.environ.get("MCP_HTTP_PROBE_TIMEOUT_S", "5"))

# cloak binary info is static for the life of the container — computed once at
# startup (off the loop; the import + binary_info() call are not µs-cheap and
# used to run per /health request on the event loop).
_CLOAK_INFO_CACHE: dict = {}

# [wave-14] Pin the MCP server package. @latest made every container start a
# silent upgrade experiment: a bad upstream release changed tool schemas /
# defaults under a running fleet. Pin + env-override (ops can bump without a
# rebuild), same doctrine as curl_cffi==0.16.2. 0.0.78 = the version every
# container since the curl_cffi image has actually been running — the pin
# freezes today's known-good, it does not bump.
MCP_PACKAGE_SPEC = os.environ.get("MCP_PLAYWRIGHT_SPEC", "@playwright/mcp@0.0.78")

# [wave-14] tab-reaper budget (http(s) tabs kept on the persistent MCP Chrome)
# and stale run-dir age. Both generous by design — the reaper is a leak BOUND,
# not a working-set manager; it only ever closes excess beyond these.
MCP_TAB_KEEP = int(os.environ.get("MCP_TAB_KEEP", "4"))
# [wave-33 D1] EMERGENCY cap on the MCP Chrome's http tab count — past this
# the live-driver guard (skip_when=_mcp_client_connected) LOSES and the
# reaper runs anyway. The guard alone once let tabs pile up unbounded while
# any socket looked established (the slow memory leak that fed the OOM
# storms); the one-shot SSE session design also means "connected" is not a
# reliable driving signal. keep=4 is hygiene; 8 is the storm line.
MCP_TAB_HARD_CAP = int(os.environ.get("MCP_TAB_HARD_CAP", "8"))
RUN_DIR_MAX_AGE_S = float(os.environ.get("RUN_DIR_MAX_AGE_S", str(6 * 3600)))


def _probe_mcp_http() -> None:
    """One liveness-loop pass: does the MCP server actually SERVE over HTTP?

    Synchronous (runs on MAINT_EXECUTOR inside the 15s loop). /sse is an SSE
    stream: headers arrive at once, the body NEVER ends — so the verdict comes
    from whether the server ANSWERS AT ALL, and the connection is closed
    without reading the body (an eager body read — e.g. httpx.get — blocks
    forever and reports every healthy server as a read-timeout). Any answer,
    even an HTTP error status, proves the server accepts and serves; a
    connection refusal or header timeout does not. Publishes
    ``{"state": up|down|unknown, "checked_at", "error"}``; never raises (a
    probe bug must not kill the liveness loop).
    """
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"http://127.0.0.1:{MCP_HTTP_PORT}/sse",
        headers={"Accept": "text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=MCP_HTTP_PROBE_TIMEOUT_S):
            pass  # headers received — serving; the with-block closes the stream
        _MCP_HTTP_CACHE.clear()
        _MCP_HTTP_CACHE.update(
            {"state": "up", "checked_at": time.time(), "error": ""}
        )
    except urllib.error.HTTPError:
        # an HTTP *status* still proves the HTTP server is alive and answering
        _MCP_HTTP_CACHE.clear()
        _MCP_HTTP_CACHE.update(
            {"state": "up", "checked_at": time.time(), "error": ""}
        )
    except (OSError, ValueError) as exc:  # URLError/timeout/socket + decode
        _MCP_HTTP_CACHE.clear()
        _MCP_HTTP_CACHE.update(
            {
                "state": "down",
                "checked_at": time.time(),
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
        )
    except Exception as exc:  # probe itself failed — keep last known state
        logger.warning("mcp http probe: unavailable (%s)", exc)


# Rolling /navigate outcome window (W6 ephemeral-path truth + W7 counters).
# TIME-bounded, not count-bounded: at prod's 30-180s/page cadence a count of
# 20 outcomes spans 10-100 minutes — up to ~15+ min of total failure before it
# would say anything, then a poisoned window flaps 503 long after the pressure
# cleared. 600s (B1-8) spans a launch-failure storm plus its retry tail — at
# #210's cadence (71 502s in 90 min) 300s left most of the outage invisible.
NAV_WINDOW_S = 600.0
NAV_WINDOW_MIN_SAMPLES = 3
# outcome ∈ {ok, fail, throttled, crash, resource}; "resource" (launch-failure
# class: Errno 11 / OOM) also counts as fail in the rate. "throttled" (429
# backpressure) is EXCLUDED from the fail rate — 429 is the system WORKING.
# [wave-93.3 D5] Bounded at 4096: the 600s window needs 6.83 outcomes/s
# sustained to overflow, so eviction only ever drops entries that are already
# expired — while capping what was an unbounded (one-tuple-per-/navigate
# forever) leak.
_NAV_OUTCOMES: deque = deque(maxlen=4096)
_NAV_RESOURCE_FAILURES: deque = deque(maxlen=4096)
# (_NAV_OUTCOMES_LOCK lives in the top-of-module block above — grab-span
# safety; see the comment there.)


def _record_nav_outcome(outcome: str) -> None:
    now = time.monotonic()
    with _NAV_OUTCOMES_LOCK:
        _NAV_OUTCOMES.append((now, outcome))
        if outcome == "resource":
            _NAV_RESOURCE_FAILURES.append(now)


def _classify_nav_failure(exc_str: str) -> str:
    """Map a /navigate catch-all exception to a counter outcome.

    Resource-pressure strings (fork EAGAIN under memory pressure — the 502-
    window root cause) are launch-failure class: they mean the CONTAINER is
    out of air, not that the target site did anything. Kept 502 on the wire
    but counted separately so /health can degrade on them specifically.
    """
    low = (exc_str or "").lower()
    if (
        "resource temporarily unavailable" in low
        or "[errno 11]" in low
        or "cannot allocate memory" in low
    ):
        return "resource"
    return "fail"


def _nav_outcome_summary() -> dict:
    """Summarize the window for /health.

    B1-8: the old derivation demanded NAV_WINDOW_MIN_SAMPLES before saying
    ANYTHING — a window holding fail=2/total=2 (the prod wedge: a total
    navigate outage) reported ``no_data`` and /health returned 200 through the
    whole incident. The logic is inverted now: BAD evidence degrades at any
    sample size; the minimum sample count is required only to declare "ok".
    """
    now = time.monotonic()
    # [wave-93.3 D2 groundwork] globals().get keeps the w6/w7 exec-namespace
    # harness (which supplies the deques but no lock) byte-identical — in the
    # real module the lock always exists and both regions take it.
    _lock = globals().get("_NAV_OUTCOMES_LOCK")
    resource_n = 0

    def _prune_and_count() -> dict:
        nonlocal resource_n
        while _NAV_OUTCOMES and now - _NAV_OUTCOMES[0][0] > NAV_WINDOW_S:
            _NAV_OUTCOMES.popleft()
        while _NAV_RESOURCE_FAILURES and now - _NAV_RESOURCE_FAILURES[0] > NAV_WINDOW_S:
            _NAV_RESOURCE_FAILURES.popleft()
        counts = {"ok": 0, "fail": 0, "crash": 0, "resource": 0, "throttled": 0}
        for _, outcome in _NAV_OUTCOMES:
            if outcome in counts:
                counts[outcome] += 1
        resource_n = len(_NAV_RESOURCE_FAILURES)
        return counts

    if _lock is not None:
        with _lock:
            counts = _prune_and_count()
    else:
        counts = _prune_and_count()
    total = sum(counts.values())
    if total == 0:
        return {**counts, "total": 0, "state": "no_data", "fail_rate": None}
    judged = total - counts["throttled"]  # throttled excluded from the rate
    bad = counts["fail"] + counts["crash"] + counts["resource"]
    fail_rate = bad / judged if judged else None
    if judged == 0:
        # Only 429s in-window: backpressure working as designed — says nothing
        # about browser health, falls through to the persistent-AND.
        state = "no_data"
    elif (fail_rate is not None and fail_rate >= 0.5 and judged >= 2) or (
        resource_n > 3
    ):
        state = "degraded"
    elif total >= NAV_WINDOW_MIN_SAMPLES:
        state = "ok"
    else:
        state = "insufficient_data"  # quiet + mixed — persistent-AND decides
    return {
        **counts,
        "total": total,
        "state": state,
        "fail_rate": round(fail_rate, 3) if fail_rate is not None else None,
    }


def _url_host(url: str) -> str:
    """Host only — /navigate outcome logs must never carry the full
    querystring (which can embed session keys / search terms)."""
    try:
        from urllib.parse import urlparse

        return urlparse(url).hostname or ""
    except (TypeError, ValueError):
        return ""


def _log_nav_outcome(
    outcome: str, http_status: int, url: str, elapsed_ms: float, error_class: str = "-"
) -> None:
    """The single per-outcome correlation line (W7). Plain text — the operator
    tails the Railway log UI; access logs stay OFF, so THIS is the surface."""
    logger.info(
        "navigate outcome=%s http=%d host=%s elapsed_ms=%d error_class=%s",
        outcome,
        http_status,
        _url_host(url) or "-",
        int(elapsed_ms),
        error_class or "-",
    )


def _memory_stat_fields() -> dict:
    """cgroup memory.stat decomposition (B1-8).

    ``memory.current`` includes page cache and /dev/shm — the prod 80%
    "plateau" was part file cache + shm, invisible in a single number and
    indistinguishable from a leak. Keys: ``anon`` (real heap pressure),
    ``file`` (reclaimable page cache), ``shmem`` (tmpfs — cloak browsers
    without --disable-dev-shm-usage land here), ``sock``. Best-effort: {}
    when unreadable (v1 layout differs).
    """
    fields: dict[str, int] = {}
    try:
        with open("/sys/fs/cgroup/memory.stat") as fh:
            for line in fh:
                k, _, v = line.partition(" ")
                try:
                    fields[k.strip()] = int(v.strip())
                except ValueError:
                    continue
    except OSError:
        return {}
    return {k: fields[k] for k in ("anon", "file", "shmem", "sock") if k in fields}


def _read_memory_gauge() -> dict:
    """Memory gauge for /health: cgroup v2 → v1 → /proc/meminfo fallback.

    Returns {current, limit, ratio, source}; keys go null when undeterminable
    (a gauge that can't be read must never fail /health). Cgroup sources also
    carry the memory.stat decomposition under ``stat``.
    """

    def _attach_stat(gauge: dict) -> dict:
        stat = _memory_stat_fields()
        if stat:
            gauge["stat"] = stat
        return gauge

    try:
        with open("/sys/fs/cgroup/memory.current") as fh:
            current = int(fh.read().strip())
        with open("/sys/fs/cgroup/memory.max") as fh:
            raw = fh.read().strip()
        if raw != "max":
            limit = int(raw)
            return _attach_stat({
                "current": current,
                "limit": limit,
                "ratio": round(current / limit, 4) if limit > 0 else None,
                "source": "cgroup_v2",
            })
    except (OSError, ValueError):
        pass
    try:
        with open("/sys/fs/cgroup/memory/memory.usage_in_bytes") as fh:
            current = int(fh.read().strip())
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes") as fh:
            limit = int(fh.read().strip())
        if 0 < limit <= (1 << 60):
            return _attach_stat({
                "current": current,
                "limit": limit,
                "ratio": round(current / limit, 4),
                "source": "cgroup_v1",
            })
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo") as fh:
            fields = {}
            for line in fh:
                k, _, v = line.partition(":")
                fields[k.strip()] = int(v.strip().split()[0])  # kB
            total = fields.get("MemTotal")
            avail = fields.get("MemAvailable")
            if total and avail is not None and total > 0:
                used = total - avail
                return {
                    "current": used * 1024,
                    "limit": total * 1024,
                    "ratio": round(used / total, 4),
                    "source": "meminfo",
                }
    except (OSError, ValueError, IndexError):
        pass
    return {"current": None, "limit": None, "ratio": None, "source": None}


def _count_chrome_processes() -> int:
    """Chrome process count via /proc (no pgrep subprocess, no dispatch)."""
    n = 0
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/comm", "rb") as fh:
                    if fh.read().decode("utf-8", "replace").strip().startswith("chrome"):
                        n += 1
            except OSError:
                continue
    except OSError:
        return 0
    return n


def _proc_rss_kb(pid: int) -> Optional[int]:
    """VmRSS in kB from /proc/<pid>/status, or None when unreadable/gone."""
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _chrome_tree_rss_kb(root_pid: Optional[int]) -> Optional[int]:
    """Sum of VmRSS over a Chrome's whole process tree (B1-8).

    The two resident Chromes are the bulk of the container's resident memory;
    a single cgroup number couldn't attribute growth to a zombie. Depth- and
    count-bounded; None when the root is gone.
    """
    if not root_pid:
        return None
    total = 0
    seen: set[int] = set()
    frontier = [root_pid]
    for _ in range(32):
        if not frontier:
            break
        nxt: list[int] = []
        for pid in frontier:
            if pid in seen:
                continue
            seen.add(pid)
            kb = _proc_rss_kb(pid)
            if kb:
                total += kb
            nxt.extend(_proc_children(pid))
        frontier = list(set(nxt) - seen)
    return total if seen else None


def _health_gauges(deadline: float) -> dict:
    """Inline µs-scale gauges under a hard deadline (W6): any gauge that
    can't make the ~2s budget degrades to null — /health is always fast and
    never fails because its own instrumentation failed."""
    gauges = {
        "memory": None,
        "fd_count": None,
        "chrome_processes": None,
        "navigate_active_pids": len(NAVIGATE_ACTIVE_PIDS),
        # [wave-93.3 D2 groundwork] copy-first snapshots: the generator /
        # dict-comp iterations below interleave with executor-thread writes
        # once the fast health lane calls this off the event loop — a
        # resize mid-iteration is a RuntimeError that would 503 a healthy
        # service. C-level list()/dict() copies are atomic under the GIL.
        "scrape_busy": sum(
            1 for dl in list(SCRAPE_IN_FLIGHT.values()) if dl > time.monotonic()
        ),
        "stale_run_dirs": None,
        "misc_queue": MISC_EXECUTOR._work_queue.qsize(),
        "restart_queue": RESTART_EXECUTOR._work_queue.qsize(),
        # B1-2: maintenance-pool visibility — queue depth + heartbeat ages.
        "maint_queue": MAINT_EXECUTOR._work_queue.qsize(),
        "maint_beats_age_s": {
            label: (round(time.monotonic() - ts, 1) if ts else None)
            for label, ts in dict(_MAINT_BEATS).items()
        },
        "probe_queue": PROBE_EXECUTOR._work_queue.qsize(),
        # B1-8: memory attributed per resident Chrome tree (kB).
        "mcp_chrome_rss_kb": None,
        "scraper_chrome_rss_kb": None,
        "xvfb_alive": browser_pool.xvfb_alive(),
    }
    try:
        if time.monotonic() < deadline:
            gauges["memory"] = _read_memory_gauge()
        if time.monotonic() < deadline:
            gauges["fd_count"] = len(os.listdir("/proc/self/fd"))
        if time.monotonic() < deadline:
            gauges["chrome_processes"] = _count_chrome_processes()
        if time.monotonic() < deadline:
            gauges["stale_run_dirs"] = sum(
                1 for n in os.listdir("/tmp") if n.startswith("scrape_")
            )
        pool_health = browser_pool.health()
        if time.monotonic() < deadline:
            gauges["mcp_chrome_rss_kb"] = _chrome_tree_rss_kb(pool_health.get("mcp_pid"))
        if time.monotonic() < deadline:
            gauges["scraper_chrome_rss_kb"] = _chrome_tree_rss_kb(
                pool_health.get("scraper_pid")
            )
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        # a gauge bug must degrade /health's numbers, never the endpoint itself
        logger.exception("health: gauge computation failed (gauges degraded to null)")
    return gauges

# PIDs of chrome processes belonging to in-flight /navigate calls. The orphan
# killer (every CLEANUP_INTERVAL) must not SIGKILL these. Timestamped
# (monotonic) so the gate can distinguish a live browser from a leaked entry —
# the in-flight counter alone is decremented by the endpoint's finally, which
# runs on wait_for timeout while the executor thread's browser is STILL
# RUNNING (prod observed a 92.7s response against a 75s deadline).
NAVIGATE_ACTIVE_PIDS: dict[int, float] = {}
# How long a tracked PID stays protective: the per-call ceiling (NavigateRequest
# timeout ≤ 180s, + 30s wait_for slack) plus grace. Past this the entry is a
# leak and stops protecting (same deadline-failsafe shape as SCRAPE_PROTECTION_GRACE_S).
_NAVIGATE_PID_MAX_AGE_S = 180 + 120
# Active + queued navigate calls (for queue-full backpressure and the orphan
# killer safety gate).
_navigate_in_flight = 0


def _track_navigate_pids(pids) -> None:
    """Register /navigate session PIDs (timestamped)."""
    now = time.monotonic()
    for pid in pids:
        NAVIGATE_ACTIVE_PIDS[int(pid)] = now


def _untrack_navigate_pids(pids) -> None:
    """Release /navigate session PIDs after their browser is closed."""
    for pid in pids:
        NAVIGATE_ACTIVE_PIDS.pop(int(pid), None)


def _proc_state(pid: int) -> Optional[str]:
    """Single-char process state from /proc/<pid>/stat, or None if gone.

    Zombie-aware: a zombie still satisfies ``os.kill(pid, 0)``, so liveness
    checks must read the state field instead (a zombie holds its PID until
    reaped — with uvicorn as PID 1 pre-tini that can be indefinitely).
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
        # comm can contain spaces/parens — everything after the LAST ')' is fixed-format.
        return data.rsplit(")", 1)[1].strip().split()[0]
    except (OSError, IndexError):
        return None


def _navigate_protection_active() -> bool:
    """True while any /navigate may still own a live ephemeral browser.

    Two layers:
    - the in-flight counter (covers queued calls),
    - the per-PID registry with liveness + age checks (covers the
      counter-decrement race above — the browser outliving its HTTP call).

    Dead PIDs (gone or zombie) are pruned as a side effect; entries older
    than ``_NAVIGATE_PID_MAX_AGE_S`` are treated as leaked and stop
    protecting so a bug can never permanently disable the orphan killer.
    """
    now = time.monotonic()
    dead: list[int] = []
    for pid, ts in NAVIGATE_ACTIVE_PIDS.items():
        if now - ts > _NAVIGATE_PID_MAX_AGE_S:
            logger.warning(
                "navigate pid registry: PID %d tracked %.0fs (max %ds) — treating as leaked",
                pid,
                now - ts,
                _NAVIGATE_PID_MAX_AGE_S,
            )
            dead.append(pid)
            continue
        state = _proc_state(pid)
        if state is None or state == "Z":
            dead.append(pid)
    for pid in dead:
        NAVIGATE_ACTIVE_PIDS.pop(pid, None)
    return _navigate_in_flight > 0 or bool(NAVIGATE_ACTIVE_PIDS)


# ── [wave-33 T33-4] per-call ephemeral browser registry ───────────────────
# Caller-timeout arms (navigate 408, probe 504) used to return with NO worker
# signal: the executor thread kept its browser RUNNING, and the orphan reaper
# skipped its whole cycle while any navigate was live — up to 10 unreaped
# browsers stacked on the persistent ones (the sole genuine-OOM producer;
# prod restarts 09-14/09-15). Every browser-launching call now registers its
# tree roots here as (pid, starttime); the timeout arm kills them (PID-reuse
# guarded) and flags the call abandoned so the probe ladder stops launching
# new browsers for a caller that is gone. The orphan reaper consumes the same
# snapshot (T33-5).
_EPHEMERAL_CALLS: dict[str, dict] = {}
_EPHEM_LOCK = threading.Lock()


def _ephemeral_register(call_id: str, label: str) -> None:
    with _EPHEM_LOCK:
        _EPHEMERAL_CALLS[call_id] = {
            "label": label,
            "abandoned": False,
            "roots": {},
            "created": time.monotonic(),
        }


def _ephemeral_track(call_id: str, pids) -> None:
    """Record launched roots with their /proc starttime (the PID-reuse guard)."""
    with _EPHEM_LOCK:
        call = _EPHEMERAL_CALLS.get(call_id)
        if call is None:
            return
        for pid in pids:
            if not pid:
                continue
            pid = int(pid)
            if pid > 0:
                call["roots"][pid] = _proc_starttime(pid)


def _ephemeral_release(call_id: str) -> None:
    with _EPHEM_LOCK:
        _EPHEMERAL_CALLS.pop(call_id, None)


def _ephemeral_is_abandoned(call_id: str) -> bool:
    with _EPHEM_LOCK:
        call = _EPHEMERAL_CALLS.get(call_id)
        return bool(call and call["abandoned"])


def _kill_tracked_roots(roots: dict) -> int:
    """SIGKILL each tracked tree whose starttime still matches.

    A changed starttime means the PID was recycled onto an innocent process —
    never kill it. A root tracked WITHOUT a readable starttime has
    unverifiable identity — the timeout arm must not kill it (the orphan
    killer owns it instead). Already-dead roots are skipped.
    """
    killed = 0
    for pid, born in roots.items():
        now_st = _proc_starttime(pid)
        if now_st is None:
            continue  # already gone
        if born is None or now_st != born:
            continue  # unverifiable at track time, or reused — spare
        killed += _hard_kill_tree(pid)
    return killed


def _ephemeral_abandon(call_id: str) -> int:
    """Flag the call abandoned (the ladder's stop-check) and kill its live
    trees. Returns the number of processes signalled."""
    with _EPHEM_LOCK:
        call = _EPHEMERAL_CALLS.get(call_id)
        if call is None:
            return 0
        call["abandoned"] = True
        label = call["label"]
        roots = dict(call["roots"])
    killed = _kill_tracked_roots(roots)
    if roots:
        logger.warning(
            "ephemeral call %s (%s) abandoned by caller — %d process(es) "
            "signalled across %d tracked root(s)",
            call_id,
            label,
            killed,
            len(roots),
        )
    return killed


def _ephemeral_snapshot() -> dict:
    """Reaper/health view of live per-call browser roots."""
    with _EPHEM_LOCK:
        return {
            cid: {
                "label": c["label"],
                "abandoned": c["abandoned"],
                "roots": dict(c["roots"]),
                "age_s": round(time.monotonic() - c["created"], 1),
            }
            for cid, c in _EPHEMERAL_CALLS.items()
        }


def _ephemeral_protected_pids() -> set[int]:
    """T33-5: full descendant trees of every LIVE call's tracked roots.

    A reused PID (starttime drifted since track) protects nothing — it no
    longer belongs to the call. An abandoned call protects nothing by
    definition: its caller is gone, and any root the timeout arm failed to
    kill is exactly what the orphan reaper exists for.
    """
    protected: set[int] = set()
    for call in _ephemeral_snapshot().values():
        if call["abandoned"]:
            continue
        for pid, born in (call["roots"] or {}).items():
            now_st = _proc_starttime(pid)
            if now_st is None:
                continue  # gone since track
            if born is not None and now_st != born:
                continue  # PID recycled onto an innocent process
            protected |= _tree_of(pid)
    return protected

# ── /scrape in-flight registry (F1) ────────────────────────────────────────
# A running scraper subprocess drives the SHARED scraper Chrome; the orphan
# killer must not reap that Chrome's children mid-run (prod 325/328/334).
# Keyed by request-id with a monotonic deadline: the endpoint wraps the run in
# wait_for(timeout+120) so the executor thread can outlive the HTTP response —
# the entry is released by the guarded runner only when the child is reaped,
# and the deadline is a failsafe so a wedged holder can never permanently
# disable the killer.
SCRAPE_IN_FLIGHT: dict[str, float] = {}
SCRAPE_PROTECTION_GRACE_S = 600.0

# [wave-93.3 D5] Kill switch for the ensure-skip guard in _run_scrape_guarded.
# RCA (memory, wave-93.3): uc/cloak drafts SELF-LAUNCH their own browser —
# they never touch the shared Scraper Chrome (scraper_runner pops
# BROWSER_CDP_ENDPOINT for exactly those flavors) — yet the unconditional
# ensure re-promoted a ~250-400MB idle Chrome floor after every uc run.
# Read at CALL time (no redeploy to flip): unset/"1"/anything-not-listed =
# skip enabled (default); "0"/"false"/"no"/"off" restores the legacy
# always-ensure behavior. NOTE: _run_scrape_guarded inlines the literal
# (f1 exec-harness self-containment) — the source pin in
# tests/test_wave933_d5_scraper_ensure_skip.py keeps the two in lockstep.
_SCRAPER_ENSURE_SKIP_STEALTH_ENV = "SCRAPER_ENSURE_SKIP_STEALTH"


def _scrape_protection_active() -> bool:
    now = time.monotonic()
    stale = [rid for rid, dl in SCRAPE_IN_FLIGHT.items() if now > dl]
    for rid in stale:
        SCRAPE_IN_FLIGHT.pop(rid, None)
        logger.warning("scrape protection for %s expired (leaked holder?)", rid)
    return bool(SCRAPE_IN_FLIGHT)


def _run_scrape_guarded(rid: str, **kwargs):
    """Executor wrapper: hold the kill-cycle protection until the child exits.

    W9: also owns the lazy Scraper Chrome launch — blocking (multi-second)
    startup is fine on the executor thread, never on the event loop. Already-
    up is a µs state check.
    B1-6: stamps the scraper-busy clock on entry + exit so the idle recycler
    never tears the Chrome down under (or right after) a run.
    """
    _SCRAPER_LAST_BUSY[0] = time.monotonic()
    try:
        # STEALTH_SELF_LAUNCH_FLAVORS is single-sourced runner-side (server
        # imports runner, never the reverse — runner must stay fastapi-free).
        from .scraper_runner import STEALTH_SELF_LAUNCH_FLAVORS, run_scraper_script

        # [wave-93.3 D5] uc/cloak drafts self-launch their own browser and
        # never touch the shared Scraper Chrome — ensuring it here was pure
        # waste that re-promoted a ~250-400MB idle floor after every uc run.
        # Call-time env read, inlined (f1 exec-harness self-containment).
        _eo = kwargs.get("env_overrides") or {}
        _stealth = (_eo.get("STEALTH_BROWSER", "") or "").strip().lower()
        _ensure_skip = os.environ.get("SCRAPER_ENSURE_SKIP_STEALTH", "1")
        if (
            _stealth in STEALTH_SELF_LAUNCH_FLAVORS
            and _ensure_skip.strip().lower() not in ("0", "false", "no", "off")
        ):
            logger.info(
                "D5: STEALTH_BROWSER=%s draft self-launches — Scraper Chrome ensure skipped",
                _stealth,
            )
        elif not browser_pool.ensure_scraper_chrome():
            return {
                "returncode": -1,
                "stderr": "Scraper Chrome failed to launch (lazy start) — see browser_service logs",
                "stdout": "",
                "output_content": "",
                "output_name": "",
                "product_count": 0,
                "duration": 0,
            }
        return run_scraper_script(rid=rid, **kwargs)
    finally:
        _SCRAPER_LAST_BUSY[0] = time.monotonic()
        SCRAPE_IN_FLIGHT.pop(rid, None)


def _cancel_late_scrape(rid: str, job_id: int = 0) -> None:
    """[wave-33 C2] Kill a /scrape run that outlived its caller's deadline.

    Armed via ``loop.call_later(request.timeout + 30)`` at admission: the
    caller's HTTP read gives up at ~request.timeout (post_scrape_with_retry's
    per-attempt timeout), so everything the run does after that is consumed
    by nobody — historically it kept a Chrome + SCRAPE_EXECUTOR slot for its
    full retry ladder (the orphan-storm mechanism).

    rid-ONLY on purpose: request_cancel fans job_id out to EVERY in-flight
    rid of the job, and a same-job retry POST (a new rid from the caller's
    ladder) must not be killed by the previous run's timer. A run that
    already finished answers unknown — entries are unregistered at reap —
    so the timer can never killpg a recycled PID.
    """
    try:
        from .scraper_runner import request_cancel

        report = request_cancel(rid=rid)
        if report.get("flagged") or report.get("unknown"):
            logger.warning(
                "C2 caller-deadline cancel rid=%s job=%s → flagged=%s killed=%s "
                "unknown=%s",
                rid,
                job_id,
                report.get("flagged"),
                report.get("killed"),
                report.get("unknown"),
            )
    except Exception:
        logger.exception("C2 caller-deadline cancel failed rid=%s", rid)


MCP_LOG_PATH = "/tmp/mcp-stdout.log"
MCP_LOG_MAX_BYTES = 10 * 1024 * 1024  # rotate past 10MB


def _rotate_mcp_log() -> str:
    """Append-mode target for the MCP server's stdout/stderr.

    The old open(path, "w") TRUNCATED the log on every MCP restart — including
    the restarts the liveness loop performs automatically — so the very log you
    needed to diagnose why MCP died was destroyed by the recovery that noticed.
    Append preserves history; this rotates the file aside (one generation) when
    it grows past MCP_LOG_MAX_BYTES so a chatty server can't fill /tmp.
    """
    try:
        if os.path.getsize(MCP_LOG_PATH) > MCP_LOG_MAX_BYTES:
            rotated = MCP_LOG_PATH + ".1"
            try:
                os.replace(MCP_LOG_PATH, rotated)
            except OSError:
                pass
    except OSError:
        pass  # no log yet — first boot
    return MCP_LOG_PATH


async def _start_mcp_process() -> bool:
    """Start (or restart) the Playwright MCP server process.
    Returns True on success, False on failure. Sets module-level ``mcp_process``."""
    global mcp_process
    try:
        if mcp_process and mcp_process.poll() is None:
            logger.info("Stopping stale MCP process (PID %d)...", mcp_process.pid)
            try:
                os.killpg(os.getpgid(mcp_process.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                mcp_process.kill()
            try:
                mcp_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(mcp_process.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    mcp_process.kill()
        mcp_process = None

        mcp_internal_port = os.environ.get("MCP_CDP_PORT", "19222")
        mcp_cmd = [
            "npx",
            MCP_PACKAGE_SPEC,
            "--cdp-endpoint",
            f"http://127.0.0.1:{mcp_internal_port}",
            "--port",
            "8111",
            "--host",
            "0.0.0.0",
            "--allowed-hosts",
            "*",
            # Defense-in-depth: explicit Playwright timeouts so the MCP server
            # returns a proper error (fast) on stuck actions/navigations instead
            # of hanging until the SSE client's 90s backstop. NOTE: these do NOT
            # cover `evaluate()` or `browser_snapshot` (no Playwright default) —
            # those are bounded client-side by the SSE timeout.
            "--timeout-action", "10000",      # 10s for click/fill/check
            "--timeout-navigation", "45000",   # 45s for page.goto/waitForURL
        ]
        logger.info("Starting Playwright MCP: %s", " ".join(mcp_cmd))
        mcp_log = open(_rotate_mcp_log(), "a")
        mcp_process = subprocess.Popen(
            mcp_cmd,
            stdout=mcp_log,
            stderr=mcp_log,
            start_new_session=True,
        )
        await asyncio.sleep(3)
        if mcp_process.poll() is not None:
            mcp_log.close()
            try:
                with open("/tmp/mcp-stdout.log") as f:
                    stderr_output = f.read()
            except Exception:
                stderr_output = "(no log)"
            logger.error(
                "Playwright MCP failed to start (exit %d): %s",
                mcp_process.returncode,
                stderr_output[:500],
            )
            mcp_process = None
            return False
        else:
            logger.info(
                "Playwright MCP started (PID %d) on 0.0.0.0:8111 -> CDP 127.0.0.1:%s",
                mcp_process.pid,
                mcp_internal_port,
            )
            return True
    except Exception as e:
        logger.error("Failed to start Playwright MCP: %s", e)
        mcp_process = None
        return False


async def _periodic_cleanup():
    # B1-2: everything here runs on MAINT_EXECUTOR (never MISC_EXECUTOR — the
    # old poison pool a hung probe could starve) via _maint_task, so each
    # cycle's health is visible in /health's maint gauge instead of silent.
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL)
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("cleanup_chrome_artifacts", _cleanup_chrome_artifacts_sync),
            )
        except Exception:
            logger.exception("Periodic cleanup failed")
        # [wave-14] MCP tab reaper — the memory-hygiene piece. Every abandoned
        # agent tab (browser_tab_new without browser_tab_close, crashed SSE
        # sessions) keeps a live Chrome renderer: ~50-150MB each. Left alone the
        # persistent MCP Chrome's RSS climbs for the life of the container.
        try:
            await loop.run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("reap_mcp_tabs", _reap_mcp_tabs_sync),
            )
        except Exception:
            logger.exception("Periodic MCP tab reap failed")
        # B1-5: the Scraper Chrome gets the same hygiene when it is up and no
        # run is driving it — keep=0 closes every http(s) tab (its original
        # about:blank start tab is not http and survives the filter).
        if (
            browser_pool.scraper_chrome_state() == "up"
            and not _scrape_protection_active()
        ):
            try:
                await loop.run_in_executor(
                    MAINT_EXECUTOR,
                    _maint_task(
                        "reap_scraper_tabs",
                        lambda: _reap_tabs_sync(SCRAPER_CDP_PORT, 0, "scraper"),
                    ),
                )
            except Exception:
                logger.exception("Periodic Scraper Chrome tab reap failed")
        # [wave-14] stale run-dir sweep — /scrape's finally reaps its own dir,
        # but a container OOM-kill / hard restart mid-run leaves /tmp/scrape_*
        # behind forever (and /tmp is inside the container's writable layer).
        try:
            await loop.run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("sweep_run_dirs", _sweep_stale_run_dirs),
            )
        except Exception:
            logger.exception("Periodic stale run-dir sweep failed")
        # B1-6: idle recycling of the promoted Scraper Chrome.
        try:
            await loop.run_in_executor(
                RESTART_EXECUTOR,
                _maint_task("recycle_scraper_chrome", _maybe_recycle_scraper_chrome),
            )
        except Exception:
            logger.exception("Periodic Scraper Chrome recycle failed")
        # [wave-42 T2] idle recycling of the MCP Chrome — flag-off by default;
        # a no-op until MCP_IDLE_RECYCLE=1 is consciously set.
        try:
            await _maybe_recycle_mcp_chrome()
        except Exception:
            logger.exception("Periodic MCP Chrome recycle failed")
        # B1-8/H10: Xvfb had no repair path — a dead Xvfb left both headed
        # Chromes "running" against a dead display while every launch failed
        # cryptically. Restart it here; the CDP liveness loop's existing
        # auto-restart then brings any Chrome back onto the new display.
        try:
            await loop.run_in_executor(
                MAINT_EXECUTOR, _maint_task("repair_xvfb", _repair_xvfb)
            )
        except Exception:
            logger.exception("Periodic Xvfb repair failed")


# B1-6: last time a /scrape was admitted or finished (boxed for closure-free
# mutation from both the endpoint thread and the guarded runner).
_SCRAPER_LAST_BUSY: list[float] = [time.monotonic()]

# [wave-37 W37-OPS] Opt-in sustained-pressure recycle (Task 10, flag-off by
# default): memory re-saturates within ~24h under batch load and the reactive
# gate sheds 429s at 0.90 — this recycles the SCRAPER Chrome between
# navigations once pressure has been SUSTAINED, buying headroom before the
# gate trips. MCP Chrome is never touched here (analyzer/tester sessions ride
# it). Track the dwell in module state (the tracker), armed/consumed by the
# maintenance cycle.
_PRESSURE_TRACKER = SustainedPressureTracker(
    BROWSER_RECYCLE_RATIO, BROWSER_RECYCLE_SUSTAINED_S, BROWSER_PROACTIVE_RECYCLE,
)


def _maybe_recycle_scraper_chrome() -> None:
    """Stop the resident Scraper Chrome after a long idle period (B1-6).

    H5: once promoted by a /scrape it stayed resident forever, holding its
    pages' memory as the container's floor even when nothing used it. After
    SCRAPER_RECYCLE_IDLE_S with no in-flight run it is stopped and returned to
    the lazy state — ``ensure_scraper_chrome()`` relaunches it on the next
    /scrape, so recycling is invisible to callers. Runs on RESTART_EXECUTOR
    (it holds the restart lock for the teardown).

    [wave-37 W37-OPS] Same teardown, second trigger: when
    ``BROWSER_PROACTIVE_RECYCLE`` is enabled and the cgroup ratio has stayed
    >= ``BROWSER_RECYCLE_RATIO`` for ``BROWSER_RECYCLE_SUSTAINED_S``, stop
    the Scraper Chrome even WITHOUT idle — behind the same scrape guard (a
    run in flight postpones, and the dwell keeps accumulating so the recycle
    fires as soon as the guard lifts). Flag-off keeps this a no-op.
    """
    from .browser_pool import SCRAPER_RECYCLE_IDLE_S

    if browser_pool.scraper_chrome_state() != "up":
        return
    if _scrape_protection_active():
        _SCRAPER_LAST_BUSY[0] = time.monotonic()  # busy now — reset the idle clock
        return
    if _PRESSURE_TRACKER.observe(_cgroup_memory_ratio(), time.monotonic()):
        logger.warning(
            "recycle: cgroup memory >= %.2f sustained %.0fs — proactive "
            "Scraper Chrome recycle (W37-OPS; lazy relaunch on next /scrape; "
            "MCP Chrome untouched)",
            BROWSER_RECYCLE_RATIO, BROWSER_RECYCLE_SUSTAINED_S,
        )
        browser_pool.stop_scraper_chrome()
        _SCRAPER_LAST_BUSY[0] = time.monotonic()
        return
    idle_s = time.monotonic() - _SCRAPER_LAST_BUSY[0]
    if idle_s < SCRAPER_RECYCLE_IDLE_S:
        return
    logger.info(
        "recycle: Scraper Chrome idle %.0fs ≥ %.0fs — stopping (lazy relaunch on next /scrape)",
        idle_s, SCRAPER_RECYCLE_IDLE_S,
    )
    browser_pool.stop_scraper_chrome()
    _SCRAPER_LAST_BUSY[0] = time.monotonic()


# [wave-42 T2] MCP idle-recycle state. The claim window is stamped by
# /mcp/walk-claim (celery fires it at the top of the traversal node with the
# node's whole budget as TTL); monotonic() 0.0 = never claimed.
_MCP_WALK_CLAIMED_UNTIL: list[float] = [0.0]
_MCP_LAST_RECYCLE: list[float] = [0.0]
MCP_WALK_CLAIM_MAX_TTL_S = 14400.0  # 4h clamp — far beyond any node budget


async def _maybe_recycle_mcp_chrome() -> None:
    """[wave-42 T2] Idle recycle of the MCP Chrome (flag-off by default).

    The MCP Chrome had NO idle lever — its floor (~250-400MB) plus the
    never-disposed walk-tab renderers rode the container for its whole life
    (the bimodal 0.5-2.5GB idle band in the Railway RAM series). With
    MCP_IDLE_RECYCLE=1 the maintenance cycle restarts it ONLY when the
    walk-claim window is clear AND no MCP tool call is in flight AND the
    cooldown has elapsed (mcp_recycle_due). The restart sequence mirrors the
    CDP-liveness auto-restart exactly (restart_chrome → sleep → MCP
    re-attach); restart_chrome holds _restart_lock, and a liveness probe
    landing in the dead window adds 1 of 3 required consecutive failures —
    well inside tolerance. A tiny decision→restart race window remains (a
    claim POSTing between the two): the affected walk degrades to the retry
    ladder, never to a wrong result.
    """
    due = await asyncio.get_event_loop().run_in_executor(
        MAINT_EXECUTOR,
        _maint_task(
            "recycle_mcp_decision",
            lambda: mcp_recycle_due(
                MCP_IDLE_RECYCLE,
                _MCP_WALK_CLAIMED_UNTIL[0],
                time.monotonic(),
                _MCP_LAST_RECYCLE[0],
                MCP_IDLE_RECYCLE_COOLDOWN_S,
                _mcp_client_connected(),
            ),
        ),
    )
    if not due:
        return
    logger.warning(
        "recycle: MCP Chrome idle (no walk claim, no client, cooldown %.0fs "
        "elapsed) — restarting + MCP re-attach (wave-42; next walk lands on "
        "a fresh blank tab)",
        MCP_IDLE_RECYCLE_COOLDOWN_S,
    )
    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(RESTART_EXECUTOR, browser_pool.restart_chrome, "mcp")
    if res.get("errors"):
        logger.error(
            "recycle: MCP Chrome restart failed: %s — liveness auto-restart "
            "remains the backstop", res["errors"],
        )
        return
    _MCP_LAST_RECYCLE[0] = time.monotonic()
    await asyncio.sleep(2)
    if not await _start_mcp_process():
        logger.error(
            "recycle: MCP process failed to re-attach after idle restart — "
            "the CDP liveness loop will retry"
        )


def _repair_xvfb() -> bool:
    """Restart a dead Xvfb once per cleanup cycle (H10). Headed mode only —
    in a CHROME_HEADLESS deployment there is nothing to repair."""
    # [prod 2026-09-02/03 outage RCA] this import used to name MCP_HEADLESS
    # only, while the body reads the bare DISPLAY global from browser_pool —
    # every cleanup cycle the repair crashed NameError before doing anything,
    # so a dead Xvfb sat unrepaired for ~9h while headed ephemeral launches
    # (playwright_*/cloak_*) returned instant None and every liveness gauge
    # stayed green (persistent Chromes answer CDP with a dead display).
    from .browser_pool import DISPLAY, MCP_HEADLESS

    if MCP_HEADLESS or not DISPLAY:
        return False
    if browser_pool.xvfb_alive():
        return False
    logger.warning("repair: Xvfb is dead — restarting (CDP liveness will re-derive Chrome state)")
    errors: list = []
    browser_pool._start_xvfb(errors)
    if errors:
        logger.error("repair: Xvfb restart failed: %s", errors)
        return False
    return True


def _mcp_client_connected() -> bool:
    """True while any MCP client holds an ESTABLISHED connection to the MCP
    server's HTTP port — i.e. a django agent phase may be mid-browse. Cheap
    read of /proc/net/tcp{,6}; unparsable ⇒ True (fail CLOSED: never reap
    under uncertainty)."""
    try:
        port_hex = f"{MCP_HTTP_PORT:04X}"
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(path) as fh:
                    next(fh)  # header
                    for line in fh:
                        fields = line.split()
                        if len(fields) < 4:
                            continue
                        local = fields[1]
                        if local.rsplit(":", 1)[-1].upper() == port_hex and fields[3] == "01":
                            return True
            except OSError:
                continue
    except Exception:
        return True
    return False


def _reap_tabs_sync(
    port: int,
    keep: int,
    label: str,
    skip_when=None,
    page_count_sink: Optional[dict] = None,
    hard_cap: int = 0,
) -> dict:
    """Close excess http(s) tabs on a persistent Chrome via its CDP HTTP API
    (``/json/list`` + ``/json/close/{id}`` — no CDP websocket needed).

    B1-5: parameterized by port. It was MCP-Chrome-only — the Scraper Chrome
    (9223) had NO tab hygiene, so every killed/slow scraper subprocess left its
    leaked contexts there forever.

    Policy: preserve list order (creation order — oldest first), never close
    the FIRST tab (the server's original tab), keep at most ``keep`` http(s)
    tabs. ``skip_when`` (a zero-arg predicate) skips the cycle entirely while
    it returns True — a reaper that closes the tab an agent is actively
    driving is worse than the leak it fixes (the MCP Chrome passes
    ``_mcp_client_connected``; the Scraper Chrome is only reaped when idle).
    ``page_count_sink`` receives ``{"count", "checked_at"}`` for /health.

    [wave-33 D1] ``hard_cap`` > 0 is the EMERGENCY line: past it the guard
    predicate loses and the reaper runs anyway (down to ``hard_cap``). The
    guard alone let tabs pile up unbounded while any MCP socket looked
    established — the pileup is the memory storm, not hygiene.
    """
    import json as _json
    import urllib.request

    targets: list = []
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=5
        ) as resp:
            targets = _json.loads(resp.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:  # URLError/socket + JSON decode
        if page_count_sink is not None:
            page_count_sink.clear()
            page_count_sink.update({"count": None, "checked_at": time.time()})
        logger.debug("tab reaper(%s): CDP /json/list unavailable (%s)", label, exc)
        return {"skipped": "cdp_unavailable"}

    pages = [
        t for t in targets
        if t.get("type") == "page"
        and str(t.get("url", "")).startswith(("http://", "https://"))
    ]
    if page_count_sink is not None:
        page_count_sink.clear()
        page_count_sink.update({"count": len(pages), "checked_at": time.time()})

    if len(pages) <= keep:
        return {"kept": len(pages), "closed": 0}
    effective_keep = keep
    emergency = False
    if skip_when is not None and skip_when():
        if hard_cap <= 0 or len(pages) <= hard_cap:
            # fail-closed: a live driver beats tab hygiene; the next cycle reaps.
            logger.info(
                "tab reaper(%s): %d http tabs > keep=%d, but the guard predicate held — skipping",
                label, len(pages), keep,
            )
            return {"skipped": "guard_active", "kept": len(pages), "excess": len(pages) - keep}
        # [wave-33 D1] EMERGENCY: past the hard cap the guard loses — the
        # pileup IS the storm, and "connected" is not a driving signal.
        effective_keep = hard_cap
        emergency = True
        logger.warning(
            "tab reaper(%s): EMERGENCY tab cap — %d http tabs > hard_cap=%d "
            "despite the live-driver guard; reaping to %d",
            label, len(pages), hard_cap, hard_cap,
        )

    closed = 0
    for t in pages[effective_keep:]:  # keep the OLDEST — newest excess is abandoned work
        tid = t.get("id")
        if not tid:
            continue
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/close/{tid}", timeout=5
            ) as resp:
                resp.read()
            closed += 1
        except OSError:
            continue  # refused/gone — the count log below still reports the cycle
    if closed:
        logger.info(
            "tab reaper(%s): closed %d excess tab(s) (had %d, keep %d%s)",
            label, closed, len(pages), effective_keep,
            ", EMERGENCY" if emergency else "",
        )
    report = {"kept": min(len(pages), effective_keep), "closed": closed}
    if emergency:
        report["emergency"] = True
    return report


def _reap_mcp_tabs_sync(keep: int = 0) -> dict:
    """Back-compat wrapper: the MCP-Chrome leg of the tab reaper."""
    if keep <= 0:
        keep = MCP_TAB_KEEP
    return _reap_tabs_sync(
        MCP_CDP_PORT, keep, "mcp",
        skip_when=_mcp_client_connected, page_count_sink=_MCP_PAGE_COUNT,
        hard_cap=MCP_TAB_HARD_CAP,
    )


def _sweep_stale_run_dirs(max_age_s: float = 0.0) -> dict:
    """Delete ``/tmp/scrape_*`` run dirs older than ``max_age_s`` (default 6h).

    6h is far beyond any legitimate run (ScrapeRequest.timeout caps at 7200s)
    and far short of "forever". Best-effort per-dir; returns a small report.
    """
    if max_age_s <= 0:
        max_age_s = RUN_DIR_MAX_AGE_S
    now = time.time()
    swept = kept = 0
    try:
        names = os.listdir("/tmp")
    except OSError:
        return {"swept": 0, "kept": 0}
    for name in names:
        if not name.startswith("scrape_"):
            continue
        path = os.path.join("/tmp", name)
        expired = False
        try:
            expired = now - os.path.getmtime(path) > max_age_s
        except OSError as exc:
            logger.debug("run-dir sweep: skipping %s (%s)", path, exc)
        if expired:
            shutil.rmtree(path, ignore_errors=True)
            swept += 1
        else:
            kept += 1
    if swept:
        logger.info("run-dir sweep: removed %d stale /tmp/scrape_* dir(s), kept %d", swept, kept)
    return {"swept": swept, "kept": kept}


async def _periodic_cdp_liveness():
    """Background self-healing loop.

    Every ``CDP_LIVENESS_INTERVAL`` seconds we actually probe the CDP HTTP
    endpoints (not just process liveness). After ``CDP_MAX_CONSECUTIVE_FAILURES``
    consecutive failures we automatically restart the affected Chrome instance.
    """
    failures = {"mcp": 0, "scraper": 0}
    # W7: chatter downgrade — the DOWN warning fires on state CHANGE only, not
    # every 15s of a sustained outage (the escalation ERROR + the recovery
    # INFO bracket the incident; a repeated WARNING every interval just buried
    # the signal — 81 "CDP liveness DOWN" events, zero real crashes in 111 jobs).
    _was_alive = {"mcp": True, "scraper": True}
    while True:
        await asyncio.sleep(CDP_LIVENESS_INTERVAL)
        try:
            liveness = await asyncio.get_event_loop().run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("cdp_liveness", browser_pool.check_cdp_liveness),
            )
            # W6: publish for /health (which dispatches NOTHING).
            _CDP_LIVENESS_CACHE.clear()
            _CDP_LIVENESS_CACHE.update(liveness)

            # [wave-33 T33-3] The poison cure rides the liveness cadence: any
            # current-generation poisoned executor thread gets its pool
            # swapped here (cooldown-gated). Poison never self-clears and
            # restart_chrome cannot reach executor threads (RCA 2026-09-15) —
            # before this, the ONLY cure was a container recycle.
            await asyncio.get_event_loop().run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("poison_swap", _maybe_swap_poisoned_pools),
            )

            # [wave-14] Also answer "does the MCP node process actually SERVE?"
            # (poll()==alive + CDP-alive can both hold while the SSE server is
            # wedged — the django agent then sees tools/list hang → 0 tools).
            # Publishes _MCP_HTTP_CACHE for /health; deliberately NOT wired to
            # auto-restart yet: unknown-vs-down semantics are new and a wedged
            # SSE server restarts fine, but let an operator watch the gauge for
            # a cycle before it gains kill power.
            if mcp_process is not None and mcp_process.poll() is None:
                await asyncio.get_event_loop().run_in_executor(
                    MAINT_EXECUTOR, _maint_task("mcp_http_probe", _probe_mcp_http)
                )
            else:
                _MCP_HTTP_CACHE.clear()
                _MCP_HTTP_CACHE.update(
                    {"state": "down", "checked_at": time.time(), "error": "process dead"}
                )

            for label, alive, key in (
                ("mcp", liveness.get("mcp_cdp_alive"), "mcp"),
                ("scraper", liveness.get("scraper_cdp_alive"), "scraper"),
            ):
                # W7: a deliberately-unstarted lazy Scraper Chrome is not an
                # incident — never count failures or emit DOWN chatter for it.
                if key == "scraper" and browser_pool.scraper_not_required():
                    failures[key] = 0
                    _was_alive[key] = True
                    continue
                if alive:
                    if not _was_alive[key]:
                        _was_alive[key] = True
                        logger.info(
                            "CDP liveness: %s RECOVERED after %d failed probes",
                            label,
                            failures[key],
                        )
                    failures[key] = 0
                else:
                    failures[key] += 1
                    if _was_alive[key]:
                        _was_alive[key] = False
                        logger.warning(
                            "CDP liveness: %s went DOWN (auto-restart after %d consecutive failures)",
                            label,
                            CDP_MAX_CONSECUTIVE_FAILURES,
                        )
                    if failures[key] >= CDP_MAX_CONSECUTIVE_FAILURES:
                        logger.error(
                            "CDP liveness: auto-restarting %s Chrome after %d consecutive failures",
                            label,
                            failures[key],
                        )
                        try:
                            res = await asyncio.get_event_loop().run_in_executor(
                                RESTART_EXECUTOR, browser_pool.restart_chrome, label
                            )
                            logger.info("CDP auto-restart %s result: %s", label, res)
                            # For MCP Chrome, also restart the Playwright MCP process
                            # so it gets a fresh CDP WebSocket to the new Chrome instance.
                            if label == "mcp" and not res.get("errors"):
                                await asyncio.sleep(2)
                                mcp_ok = await _start_mcp_process()
                                if not mcp_ok:
                                    logger.error("MCP process failed to restart after Chrome restart")
                                    res.setdefault("errors", []).append("mcp_restart_failed")
                            # reset counter on successful restart (errors list empty)
                            if not res.get("errors"):
                                failures[key] = 0
                        except Exception:
                            logger.exception("CDP auto-restart %s raised", label)

            # Also check MCP process liveness independent of CDP.
            # MCP node process can crash even when Chrome CDP is fine.
            if mcp_process is not None and mcp_process.poll() is not None:
                logger.error(
                    "CDP liveness: MCP process (PID %d) exited with code %d, restarting...",
                    mcp_process.pid, mcp_process.returncode,
                )
                await asyncio.sleep(1)
                await _start_mcp_process()

            # [wave-37 W37-OPS] Saturation gauges — one INFO line per cycle:
            # cgroup memory ratio + poison state + live ephemeral call count.
            # Today only the gate-trip logs exist, so the next memory
            # saturation (3 in 3 days at ~24h intervals) has no climb curve
            # to read from service logs alone. LAST in the cycle body: a
            # gauge bug must never skip the healing steps above it.
            try:
                _g_ratio = _cgroup_memory_ratio()
                _g_poison = launch_poison_snapshot()
                _g_ephem = len(_ephemeral_snapshot())
                logger.info(
                    "saturation gauge: mem_ratio=%s poisoned_threads=%d "
                    "poison_events_1h=%d ephemeral_calls=%d",
                    "n/a" if _g_ratio is None else f"{_g_ratio:.3f}",
                    len(_g_poison.get("poisoned_threads") or []),
                    int(_g_poison.get("poison_events_1h") or 0),
                    _g_ephem,
                )
            except Exception:
                logger.debug("saturation gauge failed", exc_info=True)

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("CDP liveness loop error")


def _cleanup_chrome_artifacts_sync():
    # F1: snapshot + kill atomically under the restart lock so a Chrome that
    # restarts mid-cycle can't have its fresh (un-allowlisted) PID killed.
    # T33-5: the old skip-if-restarting escape is gone — with every ephemeral
    # browser registry-tracked per-PID, waiting out an in-progress restart is
    # strictly better than skipping the whole cycle (orphans stacked exactly
    # behind that skip in the 09-14 storm). Blocking acquire: the restart
    # holder never waits on the cleanup pool, so this cannot deadlock.
    with browser_pool._restart_lock:
        _collect_persistent_pids()
        killed = _kill_orphan_chrome()
    cleaned = _clean_chrome_profile_cache()
    if killed or cleaned:
        logger.info(
            "Cleanup: killed %d orphan Chrome processes, cleaned %d profile dirs",
            killed,
            cleaned,
        )


# B1-2: the former _cleanup_chrome_artifacts() async wrapper (which dispatched
# onto MISC_EXECUTOR) is gone — _periodic_cleanup now dispatches
# _cleanup_chrome_artifacts_sync straight onto MAINT_EXECUTOR via _maint_task.


def _proc_children(pid: int) -> set[int]:
    """Direct children of pid via /proc (Linux). Empty on any failure."""
    kids: set[int] = set()
    try:
        for tid in os.listdir(f"/proc/{pid}/task"):
            try:
                with open(f"/proc/{pid}/task/{tid}/children") as fh:
                    kids.update(int(x) for x in fh.read().split())
            except OSError:
                continue
    except OSError:
        pass
    return kids


def _collect_persistent_pids():
    """F1: protect the FULL process tree of both persistent Chromes.

    The old version collected only the two top-level launcher PIDs — the
    orphan killer then SIGKILLed ~20 renderer/GPU/utility children every
    30-min cycle, CDP went DOWN, and both Chromes auto-restarted (prod's
    permanent kill→restart loop that crashed jobs 325/328/334 and hung
    272's product_analyzer mid-browse).
    """
    PERSISTENT_CHROME_PIDS.clear()
    try:
        h = browser_pool.health()
        roots = [h.get(k) for k in ("mcp_pid", "scraper_pid")]
        for root in roots:
            if not root:
                continue
            # BFS the process tree (children lists change as Chrome spawns
            # helpers; walk until fixpoint with a hard depth bound).
            seen: set[int] = set()
            frontier = [root]
            for _ in range(32):
                new = [p for p in frontier if p not in seen]
                if not new:
                    break
                for p in new:
                    seen.add(p)
                nxt: set[int] = set()
                for p in new:
                    nxt |= _proc_children(p)
                frontier = list(nxt - seen)
            for p in seen:
                PERSISTENT_CHROME_PIDS.add(p)
    except Exception:
        pass


def _proc_starttime(pid: int) -> Optional[int]:
    """Field 22 of /proc/<pid>/stat (clock ticks since boot), or None.

    Raw tick values are comparable BETWEEN processes without knowing the boot
    time or tick rate — enough to answer "was this process born before that
    one?", which is all the orphan killer needs.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
        fields = data.rsplit(")", 1)[1].split()
        return int(fields[19])  # state is index 0 (field 3); starttime = field 22
    except (OSError, ValueError, IndexError):
        return None


def _tree_of(pid: int) -> set[int]:
    """pid + all descendants (children BFS, depth-bounded)."""
    tree = {pid}
    frontier = [pid]
    for _ in range(32):
        if not frontier:
            break
        nxt: set[int] = set()
        for p in frontier:
            nxt |= _proc_children(p)
        frontier = list(nxt - tree)
        tree |= set(frontier)
    return tree


def _kill_orphan_chrome() -> int:
    """SIGKILL chrome processes that belong to no one.

    B1-4 (H3): the /scrape safety gate used to be BLANKET — any in-flight run
    suppressed the whole cycle for timeout×retries+600s (3.2-10.2h at prod
    settings), so orphans from earlier crashed runs sat untouched for half a
    day while memory flatlined. The gate is narrowed now: a live run protects
    only ITS OWN process tree, and only against processes born after the run
    started (a process OLDER than every live run cannot belong to any of
    them). Everything not protected by the persistent allowlist, the navigate
    registry, or a live run is killed, and the verdict is logged — no more
    silent swallows.

    T33-5: the whole-cycle navigate skip is gone too — "any navigate in
    flight → skip everything" was the blind spot that stacked ~10 unreaped
    orphan browsers behind ~4 legitimate ones during the 09-14 prod storm.
    Live callers now protect ONLY their registry-tracked trees
    (_ephemeral_protected_pids); a caller whose HTTP call already returned
    (abandoned) protects nothing, so the timeout arm and this sweep together
    close the loop.
    """
    killed = 0
    skipped_run_children = 0
    try:
        protected: set[int] = set()
        # T33-5: per-call ephemeral browsers (probe ladder + navigate sessions)
        protected |= _ephemeral_protected_pids()

        # F1 → B1-4: a live scrape run protects its own tree only. (Cloak-mode
        # browsers detach from the group by design — the starttime rule covers
        # them: anything born after the run began is left alone this cycle.)
        oldest_run_start: Optional[int] = None
        from .scraper_runner import active_runs_snapshot

        for run in active_runs_snapshot():
            run_pid = run.get("pid")
            if not run_pid:
                continue
            if _proc_state(run_pid) in (None, "Z"):  # gone/zombie — protect nothing
                continue
            protected |= _tree_of(run_pid)
            st = _proc_starttime(run_pid)
            if st is not None and (oldest_run_start is None or st < oldest_run_start):
                oldest_run_start = st

        result = subprocess.run(
            ["pgrep", "-f", "chrome"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                pid_str = line.strip()
                if not pid_str:
                    continue
                pid = int(pid_str)
                if (
                    pid in PERSISTENT_CHROME_PIDS
                    or pid == 1
                    or pid in NAVIGATE_ACTIVE_PIDS
                ):
                    continue
                if pid in protected:
                    skipped_run_children += 1
                    continue
                if oldest_run_start is not None:
                    born = _proc_starttime(pid)
                    if born is not None and born >= oldest_run_start:
                        # Born during a live run — may belong to it. Next cycle
                        # (run finished) decides with full information.
                        skipped_run_children += 1
                        continue
                try:
                    os.kill(pid, 9)
                    killed += 1
                except ProcessLookupError:
                    pass  # raced a normal exit — fine
                except PermissionError as exc:
                    logger.warning("kill_orphan_chrome: could not kill PID %d: %s", pid, exc)
    except Exception as exc:
        # B1-4: never swallow silently — a broken killer must at least be loud.
        logger.warning("kill_orphan_chrome: cycle aborted: %s", exc)
    if killed or skipped_run_children:
        logger.info(
            "kill_orphan_chrome: killed %d, spared %d protected process(es)",
            killed,
            skipped_run_children,
        )
    return killed


def _clean_chrome_profile_cache() -> int:
    cleaned = 0
    # W5: bound the whole sweep — a profile dir packed with Service Worker
    # storage used to rmtree for minutes (on the executor since the sync
    # extraction, on the LOOP before it). Whatever is left is caught next
    # cycle; this runs every CLEANUP_INTERVAL anyway.
    deadline = time.monotonic() + 20.0
    cache_dirs = [
        "Default/Cache",
        "Default/Code Cache",
        "Default/GPUCache",
        "Default/Service Worker/CacheStorage",
        "Default/Service Worker/ScriptCache",
    ]
    for profile_root in glob.glob("/tmp/chrome-profiles/*/"):
        for cache_dir in cache_dirs:
            if time.monotonic() > deadline:
                logger.warning(
                    "cleanup: profile cache sweep hit its 20s budget (%d dirs cleaned)",
                    cleaned,
                )
                return cleaned
            full_path = os.path.join(profile_root, cache_dir)
            if os.path.isdir(full_path):
                try:
                    shutil.rmtree(full_path)
                    cleaned += 1
                except Exception:
                    pass
    return cleaned


class ProbeRequest(BaseModel):
    url: str
    render_js: bool = True
    timeout: int = Field(default=120, ge=10, le=300)
    start_method: Optional[str] = Field(default=None)
    country: Optional[str] = Field(default=None)
    # Optional: restrict the escalation ladder to a single proxy tier
    # ("none" | "datacenter" | "residential") instead of walking all three.
    # Unset (the default, and what every current caller sends) = whole ladder.
    proxy_tier: Optional[str] = Field(default=None)


class SingleProbeRequest(BaseModel):
    url: str
    method: str = Field(
        description=(
            "One of: direct_http, direct_http_datacenter, direct_http_residential, "
            "fingerprint_chrome_none, fingerprint_chrome_datacenter, "
            "fingerprint_chrome_residential, fingerprint_safari184_none, "
            "fingerprint_safari184_datacenter, fingerprint_safari184_residential, "
            "playwright_none, playwright_datacenter, playwright_residential, "
            "cloak_none, cloak_datacenter, cloak_residential, uc_residential. "
            "(uc_chrome_* are accepted as deprecated aliases for cloak_*.)"
        )
    )
    # [wave-93] le 120 -> 300 (matching ProbeRequest): the django uc-step
    # floor sends payload timeout 300 (SCRAPER_PROBE_UC_STEP_TIMEOUT_S) and
    # a le=120 cap rejected it with 422 BEFORE any fetch — caught by the
    # live yeti E2E (both critique rounds verified the /probe model only).
    # The sustained-uc caller walls (the sustain caller-budget wrapper and
    # its +30 deadline) derive from this payload.
    timeout: int = Field(default=60, ge=10, le=300)
    country: Optional[str] = Field(default=None)


class ScrapeRequest(BaseModel):
    # Stateless /scrape: the caller sends the scraper SOURCE (not a filesystem
    # path). browser_service stages it to a private /tmp dir, runs it, and
    # returns the output CONTENT in the response — so it needs no shared volume
    # and no File Master access.
    scraper_source: str
    scraper_name: str = "scraper.py"   # filename to stage as (for SCRIPT_DIR output naming)
    # Sibling files the scraper reads (input_urls.json, discovery_config.json,
    # etc.) — staged alongside the scraper in the same /tmp dir. Without these,
    # url_list scrapers fail ("No such file: input_urls.json").
    extra_files: Optional[dict[str, str]] = Field(default_factory=dict)
    args: Optional[list[str]] = Field(default_factory=list)
    timeout: int = Field(default=3600, ge=30, le=7200)
    env_overrides: Optional[dict[str, str]] = Field(default_factory=dict)
    # Cap run_scraper_script's Chrome-crash retries. Callers that only need a
    # crash/not-crash signal (the code_tester discovery probe) pass max_retries=1
    # so a slow discovery doesn't fan out to 3×timeout of orphaned subprocess
    # work after the /scrape wait_for already returned — those orphans share the
    # single Scraper Chrome (port 9223) and wedge subsequent scrapers (run_execution).
    max_retries: int = Field(default=3, ge=1, le=5)
    # [wave-14 job-133] django job correlation: registered alongside the rid so
    # POST /cancel can reach a run by JOB id ("cancel everything for job 317")
    # without the caller ever knowing the /tmp run-dir name. Old callers omit
    # it (default 0 = no job alias).
    job_id: int = 0


class CancelRequest(BaseModel):
    """[wave-14] Cancel in-flight /scrape run(s) — by run id (the /tmp run-dir
    basename, as surfaced in /health's scraper_runs) or by the django job id
    stamped into the /scrape payload. At least one of the two."""
    rid: str = ""
    job_id: int = 0


class RenderRequest(BaseModel):
    url: str
    timeout: int = Field(default=120, ge=10, le=300)
    start_method: Optional[str] = Field(default=None)
    country: Optional[str] = Field(default=None)
    accept_language: Optional[str] = Field(default=None)


class NavigateAction(BaseModel):
    """A single action to perform after ``page.goto``. Applied in order.

    types: ``fill`` | ``select`` | ``click`` | ``wait`` | ``sleep`` | ``press``
    | ``evaluate``.
      - fill/select: ``selector`` + ``value``
      - click: ``selector``
      - wait: ``value`` = load state (domcontentloaded|load|networkidle)
      - sleep: ``value`` (ms, parsed as int) or ``timeout`` ms
      - press: ``selector`` (target, default body) + ``value`` (key, e.g. Enter)
      - evaluate: ``value`` = raw JS to ``page.evaluate``
    """

    type: str
    selector: Optional[str] = None
    value: Optional[str] = None
    timeout: Optional[int] = 10000  # ms


class NavigateRequest(BaseModel):
    url: str
    actions: list[NavigateAction] = Field(default_factory=list)
    extract: dict[str, str] = Field(default_factory=dict)  # name -> CSS selector
    method_hint: str = "auto"  # "auto" | "playwright" | "cloak" | "uc"
    stealth: str = "auto"  # "auto" | "cloak" | "none" | "uc"
    proxy_tier: str = "none"  # "none" | "datacenter" | "residential"
    country: Optional[str] = None
    timeout: int = Field(default=60, ge=5, le=180)  # seconds, per-call
    return_what: str = "all"  # "all" | "html" | "data" | "none"
    wait_until: str = "domcontentloaded"
    cookies: Optional[list[dict]] = None
    # [wave-17 S15] Render-completeness controls. The old endpoint settled a
    # FLAT 1.5s after domcontentloaded and returned whatever DOM existed at
    # that instant — a 14s-hydration SPA snapshot empty (prod 291: extraction
    # ran on pre-hydration shells the probe had proven fully hydrate). Now:
    #   settle_ms — floor settle before the first render probe (default 1.5s).
    #   wait_for  — CSS selector; if present, wait for it to ATTACH (precise,
    #               cheaper than blind sleeps) as part of the gate.
    # The gate then verifies actual content (JSON-LD Product/ItemList, anchor
    # count, price markers) and escalates bounded backoff waits until it is
    # satisfied or the settle budget is spent. See _render_settle().
    settle_ms: Optional[int] = Field(default=None, ge=0, le=45000)
    wait_for: Optional[str] = Field(default=None, max_length=500)


MCP_CDP_PORT = int(os.environ.get("MCP_CDP_PORT", "9222"))
SCRAPER_CDP_PORT = int(os.environ.get("SCRAPER_CDP_PORT", "9223"))
CDP_FORWARD_MCP = int(os.environ.get("CDP_FORWARD_MCP", "9222"))
CDP_FORWARD_SCRAPER = int(os.environ.get("CDP_FORWARD_SCRAPER", "9223"))


async def _tcp_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()


async def _start_cdp_proxy(public_port: int, internal_port: int, label: str):
    async def handle_client(client_reader, client_writer):
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                "127.0.0.1", internal_port
            )
            header_data = await client_reader.read(65536)
            if header_data:
                patched = header_data.replace(
                    b"Host: browser_service:", b"Host: localhost:"
                ).replace(
                    b"Host: u-ecom-scraper-browser_service-1:", b"Host: localhost:"
                )
                if b"Host:" not in header_data and b"GET " in header_data:
                    first_line = header_data.split(b"\r\n")[0]
                    patched = header_data.replace(first_line, first_line, 1)
                    patched = b"Host: localhost\r\n" + patched
                upstream_writer.write(patched)
                await upstream_writer.drain()
            await asyncio.gather(
                _tcp_proxy(client_reader, upstream_writer),
                _tcp_proxy(upstream_reader, client_writer),
            )
        except Exception:
            pass
        finally:
            client_writer.close()

    server = await asyncio.start_server(handle_client, "0.0.0.0", public_port)
    logger.info(
        "CDP proxy: 0.0.0.0:%d -> 127.0.0.1:%d (%s)", public_port, internal_port, label
    )
    return server


# ── [wave-93.3 D2] fast /health lane (:8004) ──────────────────────────────
# The main /health handler shares the uvicorn event loop with every /scrape,
# /probe and /navigate dispatch — a wedged loop (alive, never scheduling; the
# prod 11-24/25 shape) made /health unreachable exactly when the truth
# mattered. fast_health.py (stdlib-only, own OS thread) answers :8004 from
# the SAME cached snapshots via _fast_health_state_provider, while the
# _loop_heartbeat task stamps the event loop's freshness clock every second:
# a wedged loop stops stamping and the lane degrades/dead ON ITS OWN. The
# lane owns a SEPARATE degraded-since cell inside fast_health (_FAST_DEGRADED_SINCE)
# — the main _HEALTH_DEGRADED_SINCE cell below is never touched from the lane.
# Kill switch BROWSER_SERVICE_FAST_HEALTH=0. Selfheal stays on :8001.
_LOOP_HEARTBEAT: float = time.monotonic()
_LOOP_BEAT_N: int = 0
_FAST_HEALTH_LANE_INTERVAL_S = 1.0


async def _loop_heartbeat() -> None:
    """Stamp the loop heartbeat every 1.0s — the fast lane's freshness clock."""
    global _LOOP_HEARTBEAT, _LOOP_BEAT_N
    while True:
        await asyncio.sleep(_FAST_HEALTH_LANE_INTERVAL_S)
        _LOOP_HEARTBEAT = time.monotonic()
        _LOOP_BEAT_N += 1


def _fast_health_heartbeat() -> dict:
    """Age-since-last-stamp + beat count (read by the fast lane per request)."""
    return {
        "age_s": max(0.0, time.monotonic() - _LOOP_HEARTBEAT),
        "beat_count": _LOOP_BEAT_N,
    }


def _fast_health_state_provider() -> dict:
    """Cached-input pull for the fast lane — the SAME sources the /health
    handler reads (dispatches nothing; gauges under a 1.0s deadline, guarded
    per the D2 groundwork)."""
    h = browser_pool.health()
    liveness = dict(_CDP_LIVENESS_CACHE)
    config = get_proxy_config()
    return {
        "pool_health": h,
        "liveness": liveness,
        "scraper_not_required": browser_pool.scraper_not_required(),
        "mcp_process_alive": bool(mcp_process and mcp_process.poll() is None),
        "mcp_http_state": dict(_MCP_HTTP_CACHE).get("state", "unknown"),
        "nav_recent": _nav_outcome_summary(),
        "poison": launch_poison_snapshot(),
        "launch_recent": launch_window_stats(),
        "proxy_datacenter": (
            "available" if config.build_proxy_url("datacenter") else "not configured"
        ),
        "proxy_residential": (
            "available" if config.build_proxy_url("residential") else "not configured"
        ),
        "cloak": dict(_CLOAK_INFO_CACHE),
        "gauges": _health_gauges(time.monotonic() + 1.0),
        "persist_after_s": _DEGRADED_PERSIST_AFTER_S,
        "uptime_seconds": time.time() - PROCESS_START,
    }


def _start_fast_health_lane():
    """Start the lane thread; None on kill switch. Lazy import (stdlib-only
    module, no import cycle). Any failure logs loud and leaves :8001 the only
    /health — the lane is additive, never load-bearing for the main handler."""
    try:
        from . import fast_health

        handle = fast_health.start_fast_health(
            state_provider=_fast_health_state_provider,
            heartbeat_reader=_fast_health_heartbeat,
        )
        if handle is None:
            logger.info("fast health lane disabled (BROWSER_SERVICE_FAST_HEALTH=0)")
        else:
            logger.warning(
                "fast health lane listening: fast_lane=%d",
                handle[1].server_address[1],
            )
        return handle
    except Exception:
        logger.error(
            "fast health lane failed to start — :8001 remains the only /health",
            exc_info=True,
        )
        return None


def _stop_fast_health_lane(handle) -> None:
    if handle is None:
        return
    try:
        from . import fast_health

        fast_health.stop_fast_health(handle)
    except Exception:
        logger.error("fast health lane shutdown failed", exc_info=True)


async def _periodic_async_probe_reap() -> None:
    """[wave-93.3 D1] the async probe registry's orphan sweep — the third
    task in this grouped region. Abandons rungs past
    last_activity + payload_timeout + SCRAPER_PROBE_ASYNC_TTL_EXTRA_S (the
    worker's poll deadline fires first in the common case; this is the
    no-poller/no-completion backstop), caches the 504 deadline shape so the
    late poll replays it (B1), and drops done-unclaimed entries past
    SCRAPER_PROBE_ASYNC_CLAIM_GRACE_S."""
    while True:
        await asyncio.sleep(_ASYNC_REAP_INTERVAL_S)
        try:
            report = probe_async.async_reap(
                time.monotonic(),
                ttl_extra=probe_async.async_ttl_extra_s(),
                claim_grace=probe_async.async_claim_grace_s(),
            )
            if report["abandoned"] or report["dropped"]:
                logger.warning(
                    "async probe reaper: %d abandoned (504 cached), %d dropped, "
                    "%d still pending",
                    report["abandoned"],
                    report["dropped"],
                    report["pending"],
                )
        except Exception:
            logger.exception("async probe reaper cycle failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # [wave-33 E1] the boot line — the cheapest deploy-vs-crash discriminator.
    # A container recycle (OOM kill, deploy, manual restart) is invisible in
    # the log stream unless something stamps the process identity at startup;
    # Railway injects the commit/deployment env into every service.
    logger.warning(
        "[BROWSER-BOOT] commit=%s deployment=%s service=%s health_strict=%s "
        "boot=%s pid=%d",
        os.environ.get("RAILWAY_GIT_COMMIT_SHA", "") or "local",
        os.environ.get("RAILWAY_DEPLOYMENT_ID", "") or "-",
        os.environ.get("RAILWAY_SERVICE_NAME", "") or "-",
        os.environ.get("HEALTH_STRICT", "") or "unset",
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        os.getpid(),
    )
    logger.info("Starting browser_service...")
    startup_result = browser_pool.startup()
    if startup_result.get("errors"):
        logger.warning("Browser pool started with errors: %s", startup_result["errors"])
    else:
        logger.info("Browser pool started successfully")

    # [wave-93.3 D1] wire the async probe registry's collaborators (idempotent,
    # once per process): slot releases serialize under probe_async's _SLOT_LOCK
    # (GAP A), and the reaper's abandon arm kills the launched roots exactly
    # like the legacy deadline arm does. Lives INSIDE lifespan — a module-level
    # call would sit in the source span the f1/D5 exec harnesses sweep, and
    # their fixed namespaces have no probe_async name.
    probe_async.async_configure(
        slot_release=_probe_slot_release,
        abandon=_ephemeral_abandon,
    )

    proxy_servers = []
    if MCP_CDP_PORT != CDP_FORWARD_MCP:
        s = await _start_cdp_proxy(CDP_FORWARD_MCP, MCP_CDP_PORT, "MCP")
        proxy_servers.append(s)
    if SCRAPER_CDP_PORT != CDP_FORWARD_SCRAPER:
        s = await _start_cdp_proxy(CDP_FORWARD_SCRAPER, SCRAPER_CDP_PORT, "Scraper")
        proxy_servers.append(s)

    await _start_mcp_process()

    # W6 warm-ups: /health dispatches nothing per-request, so both caches are
    # filled here once. cloak info is static for the container's life; the
    # first liveness snapshot saves /health from a 15s no_data boot window.
    global _CLOAK_INFO_CACHE
    loop = asyncio.get_event_loop()
    _CLOAK_INFO_CACHE = await loop.run_in_executor(PROBE_EXECUTOR, _cloak_info)
    _CDP_LIVENESS_CACHE.update(
        await loop.run_in_executor(MAINT_EXECUTOR, browser_pool.check_cdp_liveness)
    )

    cleanup_task = asyncio.create_task(_periodic_cleanup())
    liveness_task = asyncio.create_task(_periodic_cdp_liveness())
    # [wave-93.3 D2] fast health lane — ONE grouped region so the D1 probe
    # reaper task lands beside it without merge conflicts.
    heartbeat_task = asyncio.create_task(_loop_heartbeat())
    fast_lane_handle = _start_fast_health_lane()
    # [wave-93.3 D1] third task in the grouped region: the async probe
    # registry's orphan reaper (15s cadence).
    async_probe_reaper_task = asyncio.create_task(_periodic_async_probe_reap())
    try:
        yield
    finally:
        cleanup_task.cancel()
        liveness_task.cancel()
        heartbeat_task.cancel()
        async_probe_reaper_task.cancel()
        _stop_fast_health_lane(fast_lane_handle)

    if mcp_process and mcp_process.poll() is None:
        logger.info("Stopping Playwright MCP (PID %d)...", mcp_process.pid)
        try:
            os.killpg(os.getpgid(mcp_process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            mcp_process.terminate()
        try:
            mcp_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(mcp_process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                mcp_process.kill()
    for s in proxy_servers:
        s.close()
    logger.info("Shutting down browser_service...")
    browser_pool.shutdown()


app = FastAPI(
    title="Browser Service",
    description="Unified browser automation service for ecommerce scraping",
    version="2.0.0",
    lifespan=lifespan,
)


def _cloak_info() -> dict:
    """CloakBrowser binary status (cheap — no browser launch).

    Used by ``/health`` to surface whether the stealth Chromium is installed.
    """
    try:
        from cloakbrowser import binary_info

        info = binary_info() or {}
        return {
            "available": bool(info.get("installed")),
            "version": info.get("version"),
            "platform": info.get("platform"),
            "binary_path": info.get("path") or info.get("binary_path"),
        }
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}


# ── [wave-33 T33-2] four-state /health ────────────────────────────────────
# The old computation latched: ANY lifetime poison_guard event → 503 forever,
# and nothing in the stack recycles an unhealthy container — the 09-14 prod
# latch ran 8h with zero restarts while celery's literal-"ok" check turned
# every /health poll into a skipped tester (166 skips / 12 dead jobs). The
# states now distinguish "sick but serving" (200, celery proceeds) from
# "cannot serve" (503, celery parks):
#   ok                  200 — healthy
#   degraded            200 — bounded transient (nav-outcome window) or poison
#                             STATE in a pool that still has live threads;
#                             `browsable` says whether launches still work
#   degraded_persistent 503 — a degraded condition held continuously past
#                             2× the nav window + 5 min (re-arms the park
#                             behavior instead of green-200-forever)
#   dead                503 — immediately: ready=false, MCP/scraper CDP dead,
#                             mcp_process dead, mcp_http down (B1-8 kill power
#                             retained verbatim)
# `browsable` = launch capability (poison state + windowed launch outcomes +
# MCP alive + scraper CDP-or-lazy), NOT Chrome aliveness.
_DEGRADED_PERSIST_AFTER_S = 2 * NAV_WINDOW_S + 300.0
_HEALTH_DEGRADED_SINCE: list = [None]  # mutable cell the handler persists


def _compute_health_status(
    *,
    ready: bool,
    scraper_cdp_alive: bool,
    scraper_not_required: bool,
    mcp_cdp_alive: bool,
    mcp_process_alive: bool,
    mcp_http_state: str,
    nav_state: str,
    poison: dict,
    launch_recent: dict,
    degraded_since: Optional[float],
    now: float,
    persist_after_s: float,
) -> dict:
    """Pure four-state computation — unit-testable without FastAPI.

    Returns {"status", "browsable", "degraded_since"}; the caller persists
    ``degraded_since`` across calls so the persistent threshold measures the
    CONTINUOUS hold of a degraded condition.
    """
    scraper_ok = bool(scraper_cdp_alive or scraper_not_required)
    dead = (
        not ready
        or not mcp_process_alive
        or not mcp_cdp_alive
        or not scraper_ok
        or mcp_http_state == "down"
    )
    if dead:
        # dead already blocks serving; the persistent clock re-arms fresh on
        # recovery so a post-incident transient can't instantly re-latch.
        return {"status": "dead", "browsable": False, "degraded_since": None}

    poison_active = bool(poison.get("poisoned_threads"))
    launched = launch_recent.get("ok", 0) + launch_recent.get("failed", 0)
    # A quiet window is not a failure; a window where every launch failed is.
    launch_capable = (not poison_active) and (launch_recent.get("ok", 0) > 0 or launched == 0)
    browsable = bool(launch_capable and mcp_process_alive and scraper_ok)

    degraded = poison_active or nav_state == "degraded" or not browsable
    if not degraded:
        return {"status": "ok", "browsable": browsable, "degraded_since": None}
    since = degraded_since if degraded_since is not None else now
    if now - since > persist_after_s:
        return {
            "status": "degraded_persistent",
            "browsable": browsable,
            "degraded_since": since,
        }
    return {"status": "degraded", "browsable": browsable, "degraded_since": since}


@app.get("/health")
async def health():
    # W6: this handler dispatches NOTHING and blocks on nothing slow — every
    # value is a cached snapshot or a µs-scale inline read under a ~2s deadline
    # (compose `curl -f` timeout is 10s, Django's probe 5s; a /health that can
    # be starved by the work it reports on is blind by construction).
    t0 = time.monotonic()
    deadline = t0 + 2.0
    h = browser_pool.health()
    liveness = dict(_CDP_LIVENESS_CACHE)
    config = get_proxy_config()
    dc_available = bool(config.build_proxy_url("datacenter"))
    res_available = bool(config.build_proxy_url("residential"))
    # Check MCP process is alive (not just Chrome CDP port).
    mcp_pid = mcp_process.pid if mcp_process and mcp_process.poll() is None else None
    mcp_process_alive = mcp_pid is not None
    # Ephemeral-path truth: recent /navigate outcomes. no_data (quiet window)
    # falls through — only an actual bad window degrades.
    nav_recent = _nav_outcome_summary()
    from .scraper_runner import active_runs_snapshot
    # B1-8: the MCP SSE-server serving state has kill power ("down" → dead).
    # unknown stays non-fatal (boot window).
    mcp_http = dict(_MCP_HTTP_CACHE)
    # [wave-33 T33-1/T33-2] Poison is STATE: current-generation blacklisted
    # threads (clearable by a successful launch or an executor swap), plus
    # windowed launch outcomes for launch capability. The LIFETIME counter
    # stays in the payload as telemetry only — it must never gate status
    # again (that latch was the 8h prod outage).
    poison = launch_poison_snapshot()
    launch_recent = launch_window_stats()
    verdict = _compute_health_status(
        ready=bool(h["ready"]),
        scraper_cdp_alive=bool(liveness.get("scraper_cdp_alive")),
        scraper_not_required=browser_pool.scraper_not_required(),
        mcp_cdp_alive=bool(liveness.get("mcp_cdp_alive")),
        mcp_process_alive=mcp_process_alive,
        mcp_http_state=mcp_http.get("state", "unknown"),
        nav_state=nav_recent.get("state", "no_data"),
        poison=poison,
        launch_recent=launch_recent,
        degraded_since=_HEALTH_DEGRADED_SINCE[0],
        now=time.time(),
        persist_after_s=_DEGRADED_PERSIST_AFTER_S,
    )
    _HEALTH_DEGRADED_SINCE[0] = verdict["degraded_since"]
    status = verdict["status"]
    # /navigate slot accounting (independent of PROBE_LOCK / /scrape)
    nav_busy = min(_navigate_in_flight, NAVIGATE_MAX_CONCURRENT)
    nav_queued = max(0, _navigate_in_flight - NAVIGATE_MAX_CONCURRENT)
    return JSONResponse(
        {
            "status": status,
            "browsable": verdict["browsable"],
            **h,
            **liveness,
            "scraper_chrome_state": browser_pool.scraper_chrome_state(),
            "mcp_pid": mcp_pid,
            "mcp_process_alive": mcp_process_alive,
            # [wave-14] MCP SERVER serving state (cache from the 15s loop —
            # this handler NEVER probes). unknown = never probed / boot window.
            # B1-8: "down" folds into `status` (the gauge earned kill power —
            # it is the only signal that catches a wedged-but-alive SSE
            # server, half of the prod wedge signature).
            "mcp_http_state": mcp_http,
            "mcp_page_count": dict(_MCP_PAGE_COUNT),
            "scraper_runs": active_runs_snapshot(),
            "proxy_datacenter": "available" if dc_available else "not configured",
            "proxy_residential": "available" if res_available else "not configured",
            "cloak": _CLOAK_INFO_CACHE,
            "navigate_recent": nav_recent,
            # [poison RCA 2026-09-03 → wave-33] launch telemetry: lifetime
            # counters + the current poison STATE + windowed outcomes (the
            # browsable signal). poison_guard_lifetime is INFORMATIONAL.
            "launch_health": _launch_health_snapshot(),
            "launch_window": launch_recent,
            "poison": poison,
            # [wave-33 T33-3] effective-capacity telemetry: every swap briefly
            # runs the retired + rebuilt pools concurrently (drain window).
            "executor_swaps": dict(_SWAP_COUNTS),
            # [wave-33 E1] windowed rejections + per-pool usable capacity.
            "rejects_1h": _reject_counts(),
            "launch_capacity": _effective_capacity(),
            "gauges": _health_gauges(deadline),
            "navigate_slots_busy": nav_busy,
            "navigate_slots_total": NAVIGATE_MAX_CONCURRENT,
            "navigate_queued": nav_queued,
            # [wave-33 D2]
            "probe_slots_busy": min(probe_slots_in_use(), PROBE_MAX_CONCURRENT),
            "probe_slots_total": PROBE_MAX_CONCURRENT,
            "uptime_seconds": time.time() - PROCESS_START,
            "health_elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        },
        status_code=200 if status in ("ok", "degraded") else 503,
    )


class RestartCdpRequest(BaseModel):
    label: str = Field("all", pattern="^(mcp|scraper|all)$")


@app.post("/restart-cdp")
async def restart_cdp(request: RestartCdpRequest):
    """Manually restart one or both Chrome instances without restarting the
    container. Useful when callers detect a hung CDP session that the
    background liveness loop hasn't caught yet.
    """
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        RESTART_EXECUTOR, browser_pool.restart_chrome, request.label
    )
    if request.label in ("mcp", "all") and not result.get("errors"):
        await asyncio.sleep(2)
        mcp_ok = await _start_mcp_process()
        if not mcp_ok:
            result.setdefault("errors", []).append("mcp_restart_failed")
    status_code = 200 if not result.get("errors") else 500
    return JSONResponse(result, status_code=status_code)


class WalkClaimRequest(BaseModel):
    ttl_s: float = Field(0, ge=0)
    job_id: Optional[int] = None


@app.post("/mcp/walk-claim")
async def mcp_walk_claim(request: WalkClaimRequest):
    """[wave-42 T2] Declare "a walk is driving the MCP Chrome" for ttl_s.

    The one-shot SSE architecture makes _mcp_client_connected() blind BETWEEN
    tool calls (each call is a transient connection; the 150s+ LLM turns read
    as idle) — the idle recycle needs this explicit window to never restart
    under a live walk. A crashed claimant self-heals when its TTL lapses.
    Best-effort by contract: the recycle falls back to the live-client check
    alone if this is never called.
    """
    ttl = min(max(request.ttl_s, 0.0), MCP_WALK_CLAIM_MAX_TTL_S)
    _MCP_WALK_CLAIMED_UNTIL[0] = time.monotonic() + ttl
    logger.info(
        "walk-claim: MCP Chrome claimed for %.0fs (job %s)",
        ttl, request.job_id,
    )
    return {"claimed_for_s": ttl}


@app.post("/probe")
async def probe(request: ProbeRequest):
    # [wave-33 T33-4] the call's browser roots are registry-visible from the
    # first launch: the 504 arm kills them (reuse-guarded) instead of letting
    # the executor thread browse for a caller that is gone, and should_stop
    # halts the ladder between rungs.
    call_id = f"probe-{time.monotonic_ns()}"
    _ephemeral_register(call_id, "probe")
    try:
        async with PROBE_LOCK:
            try:
                loop = asyncio.get_event_loop()
                result = await asyncio.wait_for(
                    loop.run_in_executor(
                        PROBE_EXECUTOR,
                        # [wave-92] budget set INSIDE the worker (see
                        # _run_with_sustain_budget).
                        lambda: _run_with_sustain_budget(
                            request.timeout,
                            lambda: run_probe(
                                url=request.url,
                                render_js=request.render_js,
                                timeout=request.timeout,
                                start_method=request.start_method,
                                country=request.country,
                                proxy_tier=request.proxy_tier,
                                launch_hook=lambda ctx: _ephemeral_track(
                                    call_id, [ctx.root_pid]
                                ),
                                should_stop=lambda: _ephemeral_is_abandoned(call_id),
                            ),
                        ),
                    ),
                    timeout=request.timeout + 60,
                )
                if result and result.get("needs_akamai_bypass"):
                    logger.info(
                        "Akamai detected for %s, releasing probe lock and escalating",
                        request.url[:100],
                    )
                return JSONResponse(content=result)
            except asyncio.TimeoutError:
                killed = _ephemeral_abandon(call_id)
                logger.error(
                    "Probe timed out for %s (lock released; abandoned-kill "
                    "signalled %d)",
                    request.url[:200],
                    killed,
                )
                return JSONResponse(
                    status_code=504,
                    content={"success": False, "error": "Probe timed out"},
                )
            except Exception as exc:
                logger.exception("Probe failed for %s", request.url[:200])
                return JSONResponse(
                    status_code=500,
                    content={"success": False, "error": str(exc)[:500]},
                )
    finally:
        _ephemeral_release(call_id)


def _build_probe_method_map(request: SingleProbeRequest, call_id: Optional[str]) -> dict:
    """[wave-93.3 D1] the /probe-single method_map, hoisted VERBATIM out of
    probe_single so the async lane (POST /probe-single/async) validates and
    submits through the IDENTICAL construction. Pure hoist: same keys in the
    same order, same per-rung timeouts, same launch hooks — the hooks bind the
    ``call_id`` PARAMETER (the old closure late-bound probe_single's local,
    which the executor read after the slot acquire), so callers rebuild after
    the ephemeral register: build #1 with ``call_id=None`` validates the
    method (its launch hooks can never fire — no probe has started), build #2
    with the real call_id executes. A build is pure: lambdas plus one
    µs-scale detect_country parse."""
    from .probe import (
        _try_cloak,
        _try_direct_http,
        _try_fingerprint,
        _try_playwright,
        _try_uc_residential,
    )
    from src.geo import detect_country as _detect_country

    country = request.country or _detect_country(request.url)

    return {
        "direct_http": lambda: _try_direct_http(
            request.url, min(request.timeout, 15), "none"
        ),
        "direct_http_datacenter": lambda: _try_direct_http(
            request.url, min(request.timeout, 15), "datacenter", country=country
        ),
        "direct_http_residential": lambda: _try_direct_http(
            request.url, min(request.timeout, 15), "residential", country=country
        ),
        # curl_cffi browser-TLS fingerprint rungs (HTTP-flavoured — the client
        # impersonates a browser's TLS/HTTP2 stack but no JS runs). Every
        # fingerprint_* name below is a real method, never an alias, and the
        # profile + proxy tier are both encoded in the name so the caller's
        # methods_tried/classification stay unambiguous.
        "fingerprint_chrome_none": lambda: _try_fingerprint(
            request.url, "none", profile="chrome", timeout=min(request.timeout, 20)
        ),
        "fingerprint_chrome_datacenter": lambda: _try_fingerprint(
            request.url,
            "datacenter",
            profile="chrome",
            timeout=min(request.timeout, 20),
            country=country,
        ),
        "fingerprint_chrome_residential": lambda: _try_fingerprint(
            request.url,
            "residential",
            profile="chrome",
            timeout=min(request.timeout, 20),
            country=country,
        ),
        "fingerprint_safari184_none": lambda: _try_fingerprint(
            request.url,
            "none",
            profile="safari184",
            timeout=min(request.timeout, 20),
        ),
        "fingerprint_safari184_datacenter": lambda: _try_fingerprint(
            request.url,
            "datacenter",
            profile="safari184",
            timeout=min(request.timeout, 20),
            country=country,
        ),
        "fingerprint_safari184_residential": lambda: _try_fingerprint(
            request.url,
            "residential",
            profile="safari184",
            timeout=min(request.timeout, 20),
            country=country,
        ),
        "playwright_none": lambda: _try_playwright(
            request.url,
            "none",
            min(request.timeout, 25),
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "playwright_datacenter": lambda: _try_playwright(
            request.url,
            "datacenter",
            min(request.timeout, 35),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "playwright_residential": lambda: _try_playwright(
            request.url,
            "residential",
            min(request.timeout, 35),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "cloak_none": lambda: _try_cloak(
            request.url,
            "none",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "cloak_datacenter": lambda: _try_cloak(
            request.url,
            "datacenter",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "cloak_residential": lambda: _try_cloak(
            request.url,
            "residential",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        # DEPRECATED aliases: ``uc_chrome`` was removed (consolidated onto cloak,
        # its documented successor). Kept so cached ProbeCache ``method`` values
        # naming ``uc_chrome_*`` still resolve on /probe-single instead of 400'ing.
        # The result payload reports ``cloak_*`` as the method that worked.
        "uc_chrome_none": lambda: _try_cloak(
            request.url,
            "none",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "uc_chrome_datacenter": lambda: _try_cloak(
            request.url,
            "datacenter",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        "uc_chrome_residential": lambda: _try_cloak(
            request.url,
            "residential",
            min(request.timeout, 45),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
        # [wave-91 D4/D12] UC mode + the local residential auth relay — the
        # LAST rung of the ladder (politeness: only reached after
        # cloak_residential failed). Auth flows through src.uc_relay so
        # Chrome never sees a 407; the rung sets needs_akamai_bypass=False
        # always (the bypass arm re-runs cloak at this tier, which already
        # failed), and the driver PID lands in the ephemeral registry via
        # the launch hook so the deadline arm can still kill it.
        "uc_residential": lambda: _try_uc_residential(
            request.url,
            "residential",
            timeout=min(request.timeout, 60),
            country=country,
            launch_hook=lambda ctx: _ephemeral_track(call_id, [ctx.root_pid]),
        ),
    }


@app.post("/probe-single")
async def probe_single(request: SingleProbeRequest):
    method = request.method

    # [wave-33 C1b] capacity admission for browser-launching rungs only —
    # direct_http/fingerprint rungs are cheap diagnostics and stay exempt.
    # Callers learned to park on 429 (C1a); refusing here must never cause
    # MORE launches.
    if _is_browser_launch_method(method):
        verdict = await _admit(f"probe-single:{method}")
        if not verdict["admitted"]:
            return _backpressure(
                429,
                (
                    f"memory pressure ({(verdict['mem_ratio'] or 0):.0%} of cgroup "
                    "limit) — refusing browser launch"
                ),
                30,
                error_class="memory_pressure",
                mem_ratio=round(verdict["mem_ratio"], 3) if verdict["mem_ratio"] else None,
            )

    # [wave-93.3 D1] validation pass of the hoisted map (call_id=None —
    # its launch hooks can never fire, no probe has started). Keeps the
    # 400 ahead of the slot acquire exactly as before the hoist.
    method_map = _build_probe_method_map(request, None)

    if method not in method_map:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": f"Unknown method: {method}. Valid: {list(method_map.keys())}",
            },
        )

    # [wave-33 D2] slot admission AFTER the 400 (an unknown method must not
    # leak a slot), browser-launching rungs only. The call's roots register in
    # the ephemeral registry (T33-4 deferral): the deadline arm below kills
    # them instead of leaving the executor thread browsing for a caller that
    # is gone, and the reaper sees any residue (T33-5).
    call_id: Optional[str] = None
    if _is_browser_launch_method(method):
        if not _probe_slot_try_acquire():
            _record_reject("probe_slots")  # [wave-33 E1] slot exhaustion/h
            return _backpressure(
                429,
                (
                    f"all {PROBE_MAX_CONCURRENT} probe slots busy with concurrent "
                    "browser probes — retry shortly"
                ),
                10,
                error_class="probe_slots_busy",
            )
        call_id = f"probe-single-{time.monotonic_ns()}"
        _ephemeral_register(call_id, f"probe-single:{method}")

    # [wave-93.3 D1] execution pass: the hoisted hooks bind the call_id
    # PARAMETER, so the map must be rebuilt now that call_id exists
    # (byte-parity with the old late-bound local the executor read).
    method_map = _build_probe_method_map(request, call_id)

    try:
        loop = asyncio.get_event_loop()
        start = time.monotonic()
        result = await asyncio.wait_for(
            loop.run_in_executor(
                PROBE_EXECUTOR,
                # [wave-92] the django ladder's binding wall is
                # request.timeout + 30 and request.timeout ≤ every verified
                # client timeout — the sustain phase derives its cap from
                # request.timeout, set INSIDE the worker.
                lambda: _run_with_sustain_budget(
                    request.timeout, method_map[method]
                ),
            ),
            timeout=request.timeout + 30,
        )
        elapsed = round(time.monotonic() - start, 2)

        if result is None:
            return JSONResponse(
                content={
                    "success": False,
                    "method": method,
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
                    "elapsed": elapsed,
                }
            )

        result["elapsed"] = elapsed
        return JSONResponse(content=result)

    except asyncio.TimeoutError:
        # [wave-33 D2] request-derived deadline: the executor thread cannot be
        # cancelled, so kill what it launched (reuse-guarded) and flag the call
        # abandoned — the worker fails fast on a dead browser and the residue
        # stays reaper-visible instead of browsing for nobody.
        killed = _ephemeral_abandon(call_id) if call_id else 0
        logger.error(
            "Probe-single deadline for %s method=%s (> %ss; abandon-kill "
            "signalled %d)",
            request.url[:200],
            method,
            request.timeout + 30,
            killed,
        )
        return JSONResponse(
            status_code=504,
            content={
                "success": False,
                "method": method,
                "error": "Probe deadline exceeded",
            },
        )
    except Exception as exc:
        logger.exception(
            "Single probe failed for %s method=%s", request.url[:80], method
        )
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "method": method,
                "error": str(exc)[:500],
                "elapsed": 0,
            },
        )
    finally:
        if call_id:
            _ephemeral_release(call_id)
            _probe_slot_release()


def _run_async_probe_entry(
    poll_id: str,
    call_id: Optional[str],
    request_timeout: float,
    method_map: dict,
    method: str,
) -> None:
    """[wave-93.3 D1] PROBE_ASYNC_EXECUTOR body — the async lane's executor
    parity (B3). Loop-free: the wave-92 sustain-budget contextvar is set
    INSIDE the worker thread by the same ``_run_with_sustain_budget`` wrapper
    the sync lane uses; the legacy ``request.timeout + 30`` deadline arm is
    enforced via ``future.result(timeout=...)`` on a short-lived daemon probe
    thread (a pooled thread blocked in the probe fn cannot wait-with-timeout
    on itself). Terminal caching + the slot release go through
    probe_async.async_settle — the single-owner ``released`` flag decides who
    pays the release, so this settle losing a race (reaper/poll terminal got
    there first) is a harmless no-op. The finally releases the ephemeral
    entry exactly like the legacy handler's finally; the SLOT release is NOT
    here — it happens once, inside the winner's flip."""
    # A queued body whose entry the reaper already settled (or that was
    # popped terminal) must not launch a probe nobody will poll — legacy
    # wait_for cancels queued work; this is that parity. Flows through the
    # same finally so the ephemeral entry is still popped.
    try:
        if probe_async.async_is_released(poll_id):
            logger.warning(
                "async probe %s (method=%s) settled before its worker started "
                "— bailing without launching",
                poll_id,
                method,
            )
            return

        probe_fn = method_map[method]
        # concurrent.futures.Future (not a pooled submit): the probe runs on
        # THIS wrapper's dedicated daemon thread, the pooled thread stays
        # free to enforce the deadline — and a thread the sync-playwright
        # guard poisons dies with its run (fresh name every time).
        inner: concurrent.futures.Future = concurrent.futures.Future()

        def _probe_inner():
            try:
                inner.set_result(
                    _run_with_sustain_budget(request_timeout, probe_fn)
                )
            except BaseException as exc:  # noqa: BLE001 — the future IS the transport
                try:
                    inner.set_exception(exc)
                except Exception:
                    logger.exception("async probe %s inner future already resolved", poll_id)

        threading.Thread(
            target=_probe_inner, name=f"probe-async-{method}", daemon=True
        ).start()
        start = time.monotonic()
        try:
            result = inner.result(timeout=request_timeout + _PROBE_ASYNC_DEADLINE_SLACK_S)
        except concurrent.futures.TimeoutError:
            # the legacy deadline arm: the probe thread cannot be cancelled,
            # so kill what it launched (reuse-guarded) and cache the 504 —
            # the replayed poll then classifies byte-identically to sync (B1).
            killed = _ephemeral_abandon(call_id) if call_id else 0
            logger.error(
                "Probe-single async deadline for %s method=%s (> %ss; "
                "abandon-kill signalled %d)",
                str(request_timeout),
                method,
                request_timeout + _PROBE_ASYNC_DEADLINE_SLACK_S,
                killed,
            )
            probe_async.async_settle(
                poll_id,
                504,
                {
                    "success": False,
                    "method": method,
                    "error": "Probe deadline exceeded",
                },
            )
            return
        except Exception as exc:
            # the legacy 500 arm.
            logger.exception("Single async probe failed for method=%s", method)
            probe_async.async_settle(
                poll_id,
                500,
                {
                    "success": False,
                    "method": method,
                    "error": str(exc)[:500],
                    "elapsed": 0,
                },
            )
            return
        elapsed = round(time.monotonic() - start, 2)
        if result is None:
            # the legacy 200-None-blocked shape, byte-identical (B1: a 200
            # replay, the worker reads blocked=True out of the body).
            probe_async.async_settle(
                poll_id,
                200,
                {
                    "success": False,
                    "method": method,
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
                    "elapsed": elapsed,
                },
            )
            return
        try:
            result["elapsed"] = elapsed
        except (TypeError, ValueError):
            logger.warning(
                "async probe %s got a non-dict result from %s — wrapping",
                poll_id,
                method,
            )
            result = {"success": False, "method": method, "error": f"non-dict rung result: {result!r}"[:300]}
        probe_async.async_settle(poll_id, 200, result)
    except Exception:
        # belt: no exit path may leave the entry unsettled — the poll would
        # otherwise hang pending until the reaper. Cache the 500 arm's shape.
        logger.exception("async probe entry %s crashed outside its arms", poll_id)
        probe_async.async_settle(
            poll_id,
            500,
            {
                "success": False,
                "method": method,
                "error": "async probe worker crashed",
                "elapsed": 0,
            },
        )
    finally:
        if call_id:
            _ephemeral_release(call_id)


@app.post("/probe-single/async")
async def probe_single_async(request: SingleProbeRequest):
    """[wave-93.3 D1] the async lane's submit: commit the probe on
    PROBE_ASYNC_EXECUTOR, answer 202 {pending, poll_id, poll_after_s} — short
    requests only, nothing long-lived for the gateway to cut. The worker
    (probe_tools._probe_rung_async) polls GET /probe-single/poll/{id}; the
    terminal poll REPLAYS the original status (B1) so raise_for_status()
    classifies byte-identically to the sync path.

    Gate order mirrors the legacy handler: 400 unknown method → 501 kill
    switch → memory gate → slot acquire → registry cap. SCRAPER_PROBE_ASYNC_ACCEPT=0
    answers 501 async_unsupported (the worker latches to the legacy sync path
    on 501 — nothing was launched)."""
    method = request.method

    # 400 FIRST — validity via the shared hoisted map (call_id=None: the
    # validation build's launch hooks can never fire).
    method_map = _build_probe_method_map(request, None)
    if method not in method_map:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": f"Unknown method: {method}. Valid: {list(method_map.keys())}",
            },
        )

    # kill switch (call-time read): the lane can be turned off without a
    # redeploy; the worker reads the 501 and falls back to the sync POST.
    if not _probe_async_accept_enabled():
        return JSONResponse(
            status_code=501,
            content={
                "success": False,
                "async_unsupported": True,
                "error": (
                    "async probe lane disabled (SCRAPER_PROBE_ASYNC_ACCEPT=0) "
                    "— use POST /probe-single"
                ),
            },
        )

    # [wave-33 C1b] memory gate + slot admission, browser-launching rungs
    # only — the same shapes the legacy handler answers (callers park on 429).
    call_id: Optional[str] = None
    if _is_browser_launch_method(method):
        verdict = await _admit(f"probe-single-async:{method}")
        if not verdict["admitted"]:
            return _backpressure(
                429,
                (
                    f"memory pressure ({(verdict['mem_ratio'] or 0):.0%} of cgroup "
                    "limit) — refusing browser launch"
                ),
                30,
                error_class="memory_pressure",
                mem_ratio=round(verdict["mem_ratio"], 3) if verdict["mem_ratio"] else None,
            )
        # GAP A: the acquire runs under probe_async's _SLOT_LOCK — the SAME
        # lock every async-lane release consults, so the counter can neither
        # double-decrement nor over-admit.
        if not probe_async.async_slot_acquire(_probe_slot_try_acquire):
            _record_reject("probe_slots")  # [wave-33 E1] slot exhaustion/h
            return _backpressure(
                429,
                (
                    f"all {PROBE_MAX_CONCURRENT} probe slots busy with concurrent "
                    "browser probes — retry shortly"
                ),
                10,
                error_class="probe_slots_busy",
            )

    # registry cap (AFTER the slot acquire per the approved order — release
    # the just-acquired slot on refusal; nothing else owns it yet).
    max_pending = _probe_async_max_pending()
    if not probe_async.async_can_accept(max_pending):
        if _is_browser_launch_method(method):
            _probe_slot_release()
        return _backpressure(
            429,
            (
                f"async probe registry full (>{max_pending} pending) — "
                "retry shortly"
            ),
            10,
            error_class="async_full",
        )

    if _is_browser_launch_method(method):
        call_id = f"probe-single-async-{time.monotonic_ns()}"
        _ephemeral_register(call_id, f"probe-single-async:{method}")

    # execution pass of the hoisted map: the launch hooks bind THIS call_id.
    method_map = _build_probe_method_map(request, call_id)

    poll_id = uuid.uuid4().hex
    # Register BEFORE the submit: a fast rung (fingerprint* fails in ms) can
    # otherwise settle — or hit the settled-bail — while the event loop is
    # still between submit() and registration, leaving a cacheless done
    # future (the poll then crash-pulls a 500). Registration + the real
    # future attach are synchronous on the loop before the 202 — no poll can
    # interleave — and the worker thread always finds its entry.
    probe_async.async_submit(poll_id, None, call_id, request.timeout, method=method)
    # committed the moment .submit() returns; nobody awaits it.
    future = PROBE_ASYNC_EXECUTOR.submit(
        _run_async_probe_entry, poll_id, call_id, request.timeout, method_map, method
    )
    probe_async.async_attach_future(poll_id, future)
    return JSONResponse(
        status_code=202,
        content={
            "pending": True,
            "poll_id": poll_id,
            "poll_after_s": _PROBE_ASYNC_POLL_AFTER_S,
        },
    )


@app.get("/probe-single/poll/{poll_id}")
async def probe_single_poll(poll_id: str):
    """[wave-93.3 D1] the async lane's poll. 202 pending → keep polling;
    terminal → REPLAY the ORIGINAL status code (B1: 200 genuine completions
    including the 200-None-blocked shape, 504 deadline, 500 exception — the
    worker's raise_for_status() + json() then flows byte-identically to the
    sync path); unknown/expired id → 404 expired (the worker raises
    ReadTimeout and classifies infra). The registry call is µs-scale and
    lock-protected — it runs directly on the loop, no executor."""
    outcome = probe_async.async_poll(poll_id, time.monotonic())
    kind = outcome[0]
    if kind == "pending":
        return JSONResponse(
            status_code=202,
            content={
                "pending": True,
                "poll_id": poll_id,
                "age_s": round(outcome[1], 2),
                "poll_after_s": _PROBE_ASYNC_POLL_AFTER_S,
            },
        )
    if kind == "terminal":
        status_code, body = outcome[1], outcome[2]
        return JSONResponse(status_code=status_code, content=body)
    return JSONResponse(
        status_code=404,
        content={
            "success": False,
            "pending": False,
            "expired": True,
            "error": "unknown or expired poll id",
        },
    )


@app.post("/render")
async def render(request: RenderRequest):
    """Fetch a page and return the full HTML via the correct access method.

    Uses the same escalation chain as /probe but returns raw HTML content
    instead of metadata. Used by agents that need the full page DOM (e.g.
    navigation_explore for extracting category links, search forms).
    """
    async with PROBE_LOCK:
        try:
            loop = asyncio.get_event_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(
                    PROBE_EXECUTOR,
                    # [wave-92] budget set INSIDE the worker.
                    lambda: _run_with_sustain_budget(
                        request.timeout,
                        lambda: render_page(
                            url=request.url,
                            timeout=request.timeout,
                            start_method=request.start_method,
                            country=request.country,
                            accept_language=request.accept_language,
                        ),
                    ),
                ),
                timeout=request.timeout + 60,
            )
            return JSONResponse(content=result)
        except asyncio.TimeoutError:
            logger.error("Render timed out for %s (lock released)", request.url[:200])
            return JSONResponse(
                status_code=504,
                content={"success": False, "html": "", "error": "Render timed out"},
            )
        except Exception as exc:
            logger.exception("Render failed for %s", request.url[:200])
            return JSONResponse(
                status_code=500,
                content={"success": False, "html": "", "error": str(exc)[:500]},
            )


@app.post("/scrape")
async def scrape(request: ScrapeRequest):
    # DEPRECATED: /scrape + scraper_runner.py + the Scraper Chrome (port 9223)
    # are the ACTIVE execution path for legacy Playwright scrapers, so they are
    # STAGED for removal, not deleted. Migrate callers to /navigate. See
    # docs/browser-service-rework-plan.md.
    logger.warning(
        "/scrape is deprecated — migrate to /navigate; see docs/browser-service-rework-plan.md"
    )
    # Step 5 Phase A — observation: log every /scrape invocation so we can
    # track when the subprocess model is no longer needed and safely remove it.
    logger.info(
        "DEPRECATED /scrape invoked (stateless): scraper_name=%s args=%s source=%dB",
        request.scraper_name,
        getattr(request, "args", [])[:5],
        len(request.scraper_source or ""),
    )
    # W4 admission control: admit-or-429 (SCRAPE_MAX_QUEUE=0 — a queued
    # caller's timeout clock starts at admission, not arrival, so queueing
    # lies). Occupancy is read from SCRAPE_IN_FLIGHT: entries are popped by
    # _run_scrape_guarded only when the child is REAPED — the executor thread
    # outlives this response on wait_for timeout, so a response-lifetime
    # counter would under-count and hide real pool saturation.
    _now = time.monotonic()
    scrape_busy = sum(1 for dl in SCRAPE_IN_FLIGHT.values() if dl > _now)
    _SCRAPER_LAST_BUSY[0] = _now  # B1-6: admission counts as scraper activity
    if scrape_busy >= SCRAPE_MAX_CONCURRENT + SCRAPE_MAX_QUEUE:
        _record_reject("scrape_reject")  # [wave-33 E1] scrape rejects/h
        logger.warning(
            "/scrape rejected (busy=%d/%d) — backpressure",
            scrape_busy, SCRAPE_MAX_CONCURRENT,
        )
        return _backpressure(
            429,
            f"scrape concurrency limit reached ({scrape_busy}/{SCRAPE_MAX_CONCURRENT})",
            15,
            busy=scrape_busy,
        )
    # [wave-33 C1b] capacity admission: the run drives the Scraper Chrome —
    # refusing before launch is cheaper than a half-launched browser under
    # pressure. post_scrape_with_retry callers already park-and-retry on 429.
    verdict = await _admit("scrape")
    if not verdict["admitted"]:
        _record_reject("scrape_reject")  # [wave-33 E1] gate refusal = scrape reject
        return _backpressure(
            429,
            (
                f"memory pressure ({(verdict['mem_ratio'] or 0):.0%} of cgroup "
                "limit) — refusing scrape launch"
            ),
            30,
            error_class="memory_pressure",
            mem_ratio=round(verdict["mem_ratio"], 3) if verdict["mem_ratio"] else None,
        )
    # Stateless staging: write the caller-supplied source to a private /tmp dir
    # (one per call — no cross-call collision), run it, capture output CONTENT,
    # then clean up. No shared filesystem, no File Master access.
    import uuid
    import shutil
    run_dir = os.path.join("/tmp", f"scrape_{uuid.uuid4().hex}")
    cancel_handle = None  # [wave-33 C2] armed below, released in finally
    try:
        os.makedirs(run_dir, exist_ok=True)
        scraper_path = os.path.join(run_dir, request.scraper_name or "scraper.py")
        try:
            with open(scraper_path, "w", encoding="utf-8") as f:
                f.write(request.scraper_source or "")
            # Stage sibling files (input_urls.json, discovery_config.json, etc.)
            for fname, content in (request.extra_files or {}).items():
                safe = os.path.basename(fname)  # no path traversal
                if safe and safe != request.scraper_name:
                    with open(os.path.join(run_dir, safe), "w", encoding="utf-8") as ef:
                        ef.write(content)
        except OSError as exc:
            return JSONResponse(
                status_code=500,
                content={
                    "returncode": -1,
                    "stderr": f"Failed to stage scraper source: {exc}",
                    "stdout": "",
                    "output_content": "",
                    "output_name": "",
                    "product_count": 0,
                    "duration": 0,
                },
            )
        try:
            loop = asyncio.get_event_loop()
            # F1: register kill-cycle protection keyed by the run dir's uuid,
            # with a deadline failsafe (timeout × retries + grace) so a wedged
            # executor thread can never permanently disable the orphan killer.
            # Released by _run_scrape_guarded only when the child is reaped —
            # NOT by this endpoint's finally (the executor thread outlives the
            # HTTP response on wait_for timeout).
            rid = os.path.basename(run_dir)
            SCRAPE_IN_FLIGHT[rid] = (
                time.monotonic()
                + request.timeout * max(1, request.max_retries)
                + SCRAPE_PROTECTION_GRACE_S
            )
            # [wave-14 job-133] the runner registers the subprocess under this
            # rid (with job_id) so /cancel can reach it — see _ACTIVE_RUNS.
            # [wave-33 C2] caller-deadline cancel: the caller's HTTP read is
            # dead at ~request.timeout; kill the run 30s later instead of
            # letting it hold a Chrome + executor slot (and its retry ladder)
            # for the full wait_for slack. rid-only — a same-job retry POST
            # gets its own rid and its own timer.
            cancel_handle = loop.call_later(
                request.timeout + 30,
                functools.partial(_cancel_late_scrape, rid, request.job_id),
            )
            result = await asyncio.wait_for(
                loop.run_in_executor(
                    SCRAPE_EXECUTOR,
                    functools.partial(
                        _run_scrape_guarded,
                        rid=rid,
                        job_id=request.job_id,
                        scraper_path=scraper_path,
                        args=request.args,
                        timeout=request.timeout,
                        env_overrides=request.env_overrides,
                        max_retries=request.max_retries,
                    ),
                ),
                timeout=request.timeout + 120,
            )
            if result.get("cancelled"):
                logger.warning("Scrape rid=%s job=%s was cancelled", rid, request.job_id)
            return JSONResponse(content=result)
        except asyncio.TimeoutError:
            logger.error("Scraper timed out for %s (lock released)", scraper_path)
            # [wave-33 C2] belt: the timer normally fired 90s ago (timeout+30
            # vs the +120 wait_for bound); this covers a starved event loop
            # where the timer never got a slot.
            _cancel_late_scrape(rid, request.job_id)
            return JSONResponse(
                status_code=504,
                content={
                    "returncode": -1,
                "stderr": f"Timed out after {request.timeout + 120}s",
                "stdout": "",
                "output_content": "",
                "output_name": "",
                "product_count": 0,
                "duration": request.timeout + 120,
            },
        )
    except Exception as exc:
        logger.exception("Scrape failed for %s", scraper_path)
        return JSONResponse(
            status_code=500,
            content={
                "returncode": -1,
                "stderr": str(exc),
                "stdout": "",
                "output_content": "",
                "output_name": "",
                "product_count": 0,
                "duration": 0,
            },
        )
    finally:
        # [wave-33 C2] release the deadline timer — a no-op once fired, and
        # guarded because staging can fail before the arming line runs.
        if cancel_handle is not None:
            cancel_handle.cancel()
        # Stateless: reap the staged /tmp dir (output content already captured
        # into the response). Best-effort — a racing subprocess on timeout may
        # hold a file open; /tmp is ephemeral anyway.
        import shutil as _shutil
        _shutil.rmtree(run_dir, ignore_errors=True)


@app.post("/cancel")
async def cancel_scrape(request: CancelRequest):
    """[wave-14] Cancel in-flight /scrape run(s) by rid or django job_id.

    Deliberately LOCK-FREE: it never touches PROBE_LOCK or any lock a wedged
    run might hold (dict ops in scraper_runner are GIL-atomic), so a cancel
    request answers in microseconds even while the thing being cancelled is
    stuck. Effects: the runner's retry loop breaks between attempts AND the
    current attempt's process group gets SIGKILLed. Returns the per-rid report;
    an empty result means nothing was in flight (which is its own useful
    answer — the run already finished).
    """
    if not request.rid and not request.job_id:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": "Provide rid (run id from /health scraper_runs) and/or job_id",
            },
        )
    from .scraper_runner import active_runs_snapshot, request_cancel

    report = request_cancel(rid=request.rid, job_id=request.job_id)
    logger.warning(
        "CANCEL requested rid=%r job_id=%s → flagged=%s killed=%s unknown=%s",
        request.rid,
        request.job_id,
        report.get("flagged"),
        report.get("killed"),
        report.get("unknown"),
    )
    return JSONResponse(
        content={"success": bool(report.get("flagged")), **report,
                 "active_runs": active_runs_snapshot()}
    )


# ── POST /navigate ───────────────────────────────────────────────────────
# Stateless per-page browser endpoint. Launches an ephemeral browser, runs a
# small action script, extracts requested selectors, returns HTML + data + the
# final (post-actions) URL. Independent of PROBE_LOCK and /scrape.


class _ChromeDeathError(Exception):
    """Raised when a Chrome/CDP crash is detected mid-navigate. Maps to 503."""


def _snapshot_chrome_pids() -> set[int]:
    """Best-effort snapshot of chrome PIDs (for orphan-killer coordination)."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", "chrome"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return {int(p) for p in result.stdout.split() if p.strip()}
    except Exception:
        pass
    return set()


# ── [wave-17 S15] render-completeness gate ───────────────────────────────
# A goto that returned + a flat 1.5s sleep is NOT "rendered". Slow-hydration
# SPAs (balenciaga-class: ~14s to JSON-LD) snapshot as empty shells and every
# downstream consumer reads "site has no data" from a page the site never
# finished building. The gate measures actual content and buys bounded,
# escalating waits until the page shows evidence of real content — or the
# settle budget is spent, honestly reported either way.

# In-page probe: µs-cheap, self-contained, never throws into the caller.
_RENDER_PROBE_JS = """
() => {
  let jsonld_items = 0;
  const scripts = document.querySelectorAll('script[type="application/ld+json"]');
  for (const s of scripts) {
    try {
      const txt = (s.textContent || '').trim();
      if (!txt) continue;
      const parsed = JSON.parse(txt);
      const nodes = [];
      for (const node of (Array.isArray(parsed) ? parsed : [parsed])) {
        if (node && typeof node === 'object') {
          if (Array.isArray(node['@graph'])) nodes.push(...node['@graph']);
          else nodes.push(node);
        }
      }
      for (const n of nodes) {
        const t = n && n['@type'];
        const types = Array.isArray(t) ? t : [t];
        if (types.some(x => ['Product', 'ItemList', 'ProductGroup'].includes(x))) {
          jsonld_items += 1;
        }
      }
    } catch (e) {}
  }
  const anchors = document.querySelectorAll('a[href]').length;
  const body_len = document.body ? document.body.innerText.length : 0;
  const has_price = !!document.querySelector(
    '[class*="price" i], [itemprop*="price" i], [data-price], [property="product:price:amount"]');
  return {jsonld_items: jsonld_items, anchors: anchors, body_len: body_len, has_price: has_price};
}
"""

# Content thresholds + satisfaction semantics live in render_gate.py
# [wave-32 A5] — dependency-free and unit-testable without fastapi. The
# backoff ladder stays here: it is settle-budget, not satisfaction.
# Backoff ladder AFTER the base settle when the gate is unsatisfied. Bounded —
# total waits stay under _NAVIGATE_MAX_SETTLE_MS.
_RENDER_GATE_BACKOFF_MS = (2500, 5000, 8000)
_RENDER_GATE_MAX_BUDGET_MS = int(os.environ.get("NAVIGATE_MAX_SETTLE_MS", "30000"))


def _render_probe(page) -> dict:
    try:
        result = page.evaluate(_RENDER_PROBE_JS)
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def _render_settle(
    page,
    wait_for: Optional[str],
    settle_ms: Optional[int],
    nav_timeout_s: int,
) -> dict:
    """Settle + verify real content, escalating waits until satisfied.

    Sequence: base settle (``settle_ms`` or 1.5s) → optional ``wait_for``
    selector attach (the precise signal) → content probe → if unsatisfied,
    bounded backoff waits (2.5s/5s/8s) with a re-probe after each. Total
    waiting is capped at 25s — the endpoint wraps the whole call at
    ``timeout + 30s`` and the goto may already have spent most of its own
    share, so the gate's budget is the wrapper's slack minus extraction
    room — and by ``_RENDER_GATE_MAX_BUDGET_MS``.

    Returns ``{satisfied, waited_ms, steps, probe}`` — recorded verbatim in
    the response so callers (and RCAs) can see exactly what was waited for
    and what the page looked like at each check (prod-290's evidence gap).
    """
    budget_ms = min(_RENDER_GATE_MAX_BUDGET_MS, 25_000)
    del nav_timeout_s  # budget is the wrapper slack, not a share of the goto timeout
    try:
        base_ms = max(0, min(int(settle_ms) if settle_ms is not None else 1500, budget_ms))
    except (TypeError, ValueError):
        base_ms = min(1500, budget_ms)
    steps: list[str] = []
    waited_ms = 0

    def _spend(ms: int, label: str) -> None:
        nonlocal waited_ms
        if ms <= 0 or waited_ms + ms > budget_ms:
            if ms > 0:
                steps.append(f"{label}:skipped_budget")
            return
        try:
            page.wait_for_timeout(ms)
            waited_ms += ms
            steps.append(f"{label}:{ms}")
        except Exception as exc:
            steps.append(f"{label}:error:{type(exc).__name__}")

    _spend(base_ms, "base_settle")

    # Precise signal first: a caller-supplied selector is worth more than any
    # amount of blind sleeping.
    wait_for_hit = False
    if wait_for:
        remaining = max(0, budget_ms - waited_ms)
        t0 = time.monotonic()
        try:
            page.wait_for_selector(wait_for, state="attached", timeout=min(remaining, 10_000))
            wait_for_hit = True
            steps.append(f"wait_for:hit:{wait_for[:80]}")
        except Exception:
            steps.append(f"wait_for:miss:{wait_for[:80]}")
        finally:
            waited_ms += min(int((time.monotonic() - t0) * 1000), max(0, budget_ms - waited_ms))

    probe = _render_probe(page)
    satisfied = _render_gate_satisfied(probe, wait_for_hit)
    for backoff in _RENDER_GATE_BACKOFF_MS:
        if satisfied or waited_ms >= budget_ms:
            break
        _spend(backoff, "gate_backoff")
        if wait_for and not wait_for_hit:
            try:
                page.wait_for_selector(wait_for, state="attached", timeout=500)
                wait_for_hit = True
                steps.append(f"wait_for:hit_late:{wait_for[:80]}")
            except Exception:
                pass
        probe = _render_probe(page)
        satisfied = _render_gate_satisfied(probe, wait_for_hit)

    return {
        "satisfied": satisfied,
        # [wave-32 A5] name WHICH signal satisfied the gate — the override
        # note and RCAs read this instead of guessing from the raw probe.
        "satisfied_arm": render_gate_arm(probe, wait_for_hit),
        "waited_ms": waited_ms,
        "steps": steps,
        "probe": probe,
    }


def _apply_navigate_action(page, action: "NavigateAction") -> None:
    """Apply one NavigateAction to the page. Raises on error (caller stops)."""
    t = action.type
    sel = action.selector
    val = action.value
    ms = action.timeout if action.timeout is not None else 10000

    if t == "fill":
        if not sel:
            raise ValueError("fill action requires a selector")
        page.fill(sel, val or "", timeout=ms)
    elif t == "select":
        if not sel:
            raise ValueError("select action requires a selector")
        page.select_option(sel, val or "", timeout=ms)
    elif t == "click":
        if not sel:
            raise ValueError("click action requires a selector")
        page.click(sel, timeout=ms)
    elif t == "wait":
        state = val or "domcontentloaded"
        page.wait_for_load_state(state, timeout=ms)
    elif t == "sleep":
        try:
            duration = int(val) if val else ms
        except (TypeError, ValueError):
            duration = ms
        page.wait_for_timeout(duration)
    elif t == "press":
        target = sel or "body"
        page.press(target, val or "Enter", timeout=ms)
    elif t == "evaluate":
        if not val:
            raise ValueError("evaluate action requires a value (JS script)")
        page.evaluate(val)
    else:
        raise ValueError(f"Unknown action type: {t!r}")


def _run_navigate_sync(
    url: str,
    actions: list,
    extract: dict,
    method: str,
    proxy_tier: str,
    country: Optional[str],
    stealth: str,
    timeout: int,
    return_what: str,
    wait_until: str,
    cookies: Optional[list[dict]],
    settle_ms: Optional[int] = None,
    wait_for: Optional[str] = None,
    call_id: Optional[str] = None,
) -> dict:
    """Synchronous navigate worker (runs in the thread executor).

    Returns a NavigateResponse-shaped dict. Raises :class:`_ChromeDeathError`
    on Chrome crash (caller maps to 503 + retry_after).

    ``call_id`` [wave-33 T33-4]: when provided, launched browser roots are
    tracked in the per-call ephemeral registry so the caller's timeout arm
    can kill them (the worker itself outlives the HTTP response on timeout).
    """
    from .probe import _classify_block, _extract_page_data, _launch_page
    from .scraper_runner import _is_chrome_death, _is_target_closed

    def _is_browser_death(err: str) -> bool:
        """Chrome/CDP death incl. the playwright ≥1.4x TargetClosedError shape
        (F3 [job-140] — the legacy markers miss it and it always rides a
        traceback; a dead target is a crash, not a generic page failure)."""
        return _is_chrome_death(err) or _is_target_closed(err)

    ctx = None
    session_pids: set[int] = set()
    errors: list[str] = []
    actions_run = 0

    try:
        # Snapshot chrome PIDs before launch so we can protect our new browser
        # from _kill_orphan_chrome. Best-effort; the in-flight counter is the
        # hard guarantee.
        before = _snapshot_chrome_pids()
        ctx = _launch_page(
            method=method,
            proxy_tier=proxy_tier,
            country=country,
            stealth=stealth,
            timeout=timeout,
        )
        page = ctx.page
        after = _snapshot_chrome_pids()
        session_pids = after - before
        if session_pids:
            _track_navigate_pids(session_pids)
        # [wave-33 T33-4] registry visibility for the caller's timeout arm:
        # the driver root kills the whole tree; session chrome PIDs are belt.
        if call_id:
            _ephemeral_track(
                call_id,
                ([ctx.root_pid] if getattr(ctx, "root_pid", None) else [])
                + list(session_pids),
            )

        # Set cookies on the browser context (before goto, for session continuity)
        if cookies:
            try:
                page.context.add_cookies(cookies)
            except Exception as exc:
                errors.append(f"cookies: {type(exc).__name__}: {str(exc)[:200]}")

        # Navigate
        try:
            resp = page.goto(url, wait_until=wait_until, timeout=timeout * 1000)
            status_code = resp.status if resp else 0
        except Exception as exc:
            err_str = str(exc)
            if _is_browser_death(err_str):
                raise _ChromeDeathError(err_str)
            raise

        # Execute actions in order. On per-action error: record + STOP further
        # actions, but still extract (the page may have useful partial state).
        for i, action in enumerate(actions[:MAX_NAVIGATE_ACTIONS]):
            try:
                _apply_navigate_action(page, action)
                actions_run += 1
            except Exception as exc:
                errors.append(
                    f"action[{i}] {action.type}: {type(exc).__name__}: {str(exc)[:200]}"
                )
                break

        # [wave-17 S15] Settle + verify real content (escalating waits), then
        # extract. Replaces the flat 1.5s sleep that snapshotted slow SPAs
        # pre-hydration.
        render_gate = _render_settle(page, wait_for, settle_ms, timeout)

        # Extract (always captures html internally for classification)
        extracted = _extract_page_data(page, extract, return_what, MAX_NAVIGATE_HTML)

        # Capture post-action state
        try:
            final_url = page.url
        except Exception:
            final_url = url
        try:
            title = (page.title() or "")[:500]
        except Exception:
            title = ""
        try:
            final_cookies = page.context.cookies()
        except Exception:
            final_cookies = []

        # Classify on the captured html (always present internally)
        blocked_type = _classify_block(extracted["html"], status_code)
        # [wave-17 S15] Content-over-status: when the render gate verified REAL
        # content in the DOM, a stale/host-ambiguous transport status must not
        # label the page blocked. Proven live: crocs' residential fetch returns
        # status_code=429 via page.goto while the DOM holds the true 892KB
        # listing — classifying that as blocked sends callers to escalate
        # proxies they don't need (and historically ended discovery with
        # navigate_error on a page that was actually in hand).
        status_note = ""
        if blocked_type and render_gate.get("satisfied"):
            # [wave-32 A5] the note names WHICH arm satisfied the gate and
            # the probe counts (render_gate.py builds it).
            status_note = render_gate_note(
                blocked_type, status_code,
                render_gate.get("satisfied_arm") or "unknown",
                render_gate.get("probe"),
            )
            logger.info("navigate: %s (host=%s)", status_note, _url_host(url))
            blocked_type = None

        # Only include html in the response when the caller asked for it
        include_html = return_what in ("all", "html")

        return {
            "success": True,
            "url": final_url,
            "status_code": status_code,
            "title": title,
            "html": extracted["html"] if include_html else "",
            "html_truncated": extracted["html_truncated"] if include_html else False,
            "html_len": len(extracted["html"] or ""),
            "data": extracted["data"],
            "blocked": blocked_type is not None,
            "blocked_type": blocked_type,
            "render_gate": render_gate,
            **({"status_note": status_note} if status_note else {}),
            "method_used": ctx.method,
            "stealth_used": ctx.stealth_used,
            "cookies": final_cookies,
            "actions_run": actions_run,
            "errors": errors,
            "error": None,
        }

    except _ChromeDeathError:
        raise
    except Exception as exc:
        err_str = str(exc)
        if _is_browser_death(err_str):
            raise _ChromeDeathError(err_str)
        raise
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        # Remove our session PIDs AFTER the browser is closed (they're dead now,
        # so removing them can't strand another active navigate call).
        if session_pids:
            _untrack_navigate_pids(session_pids)


# ── B2: /navigate self-heal ──────────────────────────────────────────────
# Prod #210: 71/71 /navigate calls 502'd in <10s (launch-stage) while a zombie
# MCP Chrome pinned the container's memory — and the endpoint just handed out
# 502s. Now: before an infra-class failure returns, /navigate runs ONE bounded
# self-heal round (real CDP probe → restart of any dead persistent Chrome) and
# retries the call once. Site-side failures never trigger it.

_SELF_HEAL_COOLDOWN_S = 60.0
_last_self_heal: list[float] = [0.0]

_LAUNCH_STAGE_MARKERS = (
    "failed to launch",
    "browser has been closed",
    "browserclosederror",
    "resource temporarily unavailable",  # fork EAGAIN under memory pressure
    "[errno 11]",
    "cannot allocate memory",
    "executable doesn't exist",
    "target page, context or browser has been closed",
)


def _is_launch_stage_failure(err: str) -> bool:
    """Does this /navigate failure look like the launch/infrastructure stage,
    not the site? Timeouts and block pages are deliberately excluded — the
    cascade must never burn a heal round (and a retry) on a site that won."""
    low = (err or "").lower()
    return any(m in low for m in _LAUNCH_STAGE_MARKERS)


async def _navigate_self_heal() -> dict:
    """One self-heal round: probe both persistent Chromes' CDP liveness for
    real, restart whichever is dead. Cooldown-stamped per ATTEMPT (the cooldown
    is anti-thrash, not anti-failure — a failed restart must not be retried on
    every request in the same minute either)."""
    _last_self_heal[0] = time.monotonic()
    loop = asyncio.get_event_loop()
    report: dict = {"restarted": [], "errors": []}
    try:
        liveness = await asyncio.wait_for(
            loop.run_in_executor(
                MAINT_EXECUTOR,
                _maint_task("self_heal_liveness", browser_pool.check_cdp_liveness),
            ),
            timeout=10,
        )
        for label, key in (("mcp", "mcp_cdp_alive"), ("scraper", "scraper_cdp_alive")):
            if key == "scraper" and browser_pool.scraper_not_required():
                continue
            if liveness.get(key):
                continue
            logger.warning("navigate self-heal: %s Chrome CDP is dead — restarting", label)
            res = await loop.run_in_executor(
                RESTART_EXECUTOR, browser_pool.restart_chrome, label
            )
            report["restarted"].append(label)
            if res.get("errors"):
                report["errors"].extend(str(e) for e in res["errors"])
    except Exception as exc:
        report["errors"].append(f"self-heal: {type(exc).__name__}: {exc}")
    return report


async def _navigate_self_heal_if_zombie(reason: str) -> bool:
    """Self-heal only when the shared liveness cache shows a CDP-dead
    persistent Chrome and the cooldown has elapsed (used by the memory gate —
    a zombie Chrome is exactly the thing pinning the memory that trips it).
    Returns True when a restart was attempted."""
    if time.monotonic() - _last_self_heal[0] < _SELF_HEAL_COOLDOWN_S:
        return False
    liveness = dict(_CDP_LIVENESS_CACHE)
    zombie = []
    if not liveness.get("mcp_cdp_alive", True):
        zombie.append("mcp")
    if not browser_pool.scraper_not_required() and not liveness.get(
        "scraper_cdp_alive", True
    ):
        zombie.append("scraper")
    if not zombie:
        return False
    logger.warning(
        "navigate self-heal(%s): CDP-dead persistent Chrome(s) %s pinning resources — restarting",
        reason,
        zombie,
    )
    report = await _navigate_self_heal()
    return bool(report["restarted"])


async def _admit(label: str, ratio: float | None = None) -> dict:
    """[wave-33 C1b] capacity admission for the browser-launching surfaces.

    Generalizes the navigate memory gate with its full contract carried over:
    refuse the fork BEFORE the launch when the cgroup is near its ceiling
    (Errno 11 fork failures under pressure were the prod 502 root cause — a
    rejected launch is far cheaper than a half-launched browser); before
    refusing, one self-heal round for a CDP-dead zombie persistent Chrome
    pinning the memory (#210), sharing the navigate heal cooldown so a
    stampede of gated callers can't thrash restarts; falls OPEN when the
    ratio can't be read (None).

    Returns {"admitted": bool, "mem_ratio": float | None} — when refused the
    caller answers 429 + Retry-After (callers learned to park on 429 in C1a).
    """
    gate = GLOBAL_MEMORY_GATE_RATIO if ratio is None else ratio
    if gate <= 0:
        return {"admitted": True, "mem_ratio": None}
    mem_ratio = _cgroup_memory_ratio()
    if mem_ratio is None or mem_ratio < gate:
        return {"admitted": True, "mem_ratio": mem_ratio}
    healed = await _navigate_self_heal_if_zombie(f"memory_gate:{label}")
    if healed:
        mem_ratio = _cgroup_memory_ratio()
    if mem_ratio is not None and mem_ratio >= gate:
        _record_reject("memory_gate")  # [wave-33 E1] gate trips/h
        logger.warning(
            "%s: memory gate tripped (ratio=%.2f >= %.2f) — refusing new browser launch",
            label,
            mem_ratio,
            gate,
        )
        return {"admitted": False, "mem_ratio": mem_ratio}
    return {"admitted": True, "mem_ratio": mem_ratio}


def _is_browser_launch_method(method: Optional[str]) -> bool:
    """[wave-33 C1b] /probe-single rungs that launch a browser.

    direct_http_* / fingerprint_* are HTTP-flavoured (curl_cffi TLS
    impersonation, no JS, no browser) — exempt from the memory gate; gating
    them would refuse the CHEAPEST diagnostic rungs exactly when the box is
    under pressure.
    """
    if not method:
        return False
    return not method.startswith(("direct_http", "fingerprint_"))


@app.post("/navigate")
async def navigate(request: NavigateRequest):
    """Launch an ephemeral browser, navigate, run actions, extract, tear down.

    Each call is an isolated unit: fresh browser, no CDP attach, no reuse of the
    persistent Scraper Chrome. Concurrency is bounded by NAVIGATE_SEMAPHORE;
    excess callers get 429 + retry_after. A Chrome crash returns 503 + retry_after.
    """
    global _navigate_in_flight

    # Validate stealth: a non-{auto,cloak,none,uc} value (e.g. an unfilled
    # "{STEALTH}" placeholder that leaked through) used to fall through silently
    # to playwright (no cloak) and block anti-bot sites. Reject it loudly so the
    # bug surfaces at the first request instead of as a 0-item result.
    # [wave-91 D7] "uc" is accepted for the FETCH shape only (see the 400s
    # below): no actions, residential tier only — the relay is residential-
    # only and a uc session cannot replay Selenium actions.
    if request.stealth and request.stealth not in ("auto", "cloak", "none", "uc"):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": (
                    f"Unsupported stealth: {request.stealth!r}. "
                    "Use 'auto', 'cloak', 'none', or 'uc'."
                ),
            },
        )

    # Resolve method_hint
    method = request.method_hint
    if method == "auto":
        method = (
            "uc"
            if request.stealth == "uc"
            else ("cloak" if request.stealth == "cloak" else "playwright")
        )
    if method not in ("playwright", "cloak", "uc"):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": (
                    f"Unsupported method_hint: {request.method_hint!r}. "
                    "Use 'auto', 'playwright', 'cloak', or 'uc'."
                ),
            },
        )

    if method == "uc":
        # [wave-91 D7] fetch-shape contract — reject loudly BEFORE the gates
        # so a caller learns the shape is unsupported at request time.
        if request.actions:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": (
                        "uc transport is fetch-only in wave-91 — actions are "
                        "not supported (SeleniumBase sessions cannot replay "
                        "the Playwright action adapter)"
                    ),
                },
            )
        if request.proxy_tier != "residential":
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": (
                        "uc transport is residential-only — the auth relay "
                        f"has no '{request.proxy_tier}' tier"
                    ),
                },
            )

    if request.return_what not in ("all", "html", "data", "none"):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": (
                    f"Invalid return_what: {request.return_what!r}. "
                    "Use 'all', 'html', 'data', or 'none'."
                ),
            },
        )

    start = time.monotonic()
    # W4 memory gate (C1b: via the shared _admit helper — same contract):
    # refuse the fork BEFORE the browser launch when the cgroup is already
    # near its ceiling; one zombie self-heal round first; falls open when the
    # ratio can't be read (None).
    if NAVIGATE_MEMORY_GATE_RATIO > 0:
        verdict = await _admit("navigate", NAVIGATE_MEMORY_GATE_RATIO)
        if not verdict["admitted"]:
            mem_ratio = verdict["mem_ratio"]
            _record_nav_outcome("throttled")
            _log_nav_outcome("throttled", 429, request.url, (time.monotonic() - start) * 1000, "memory_pressure")
            return _backpressure(
                429,
                (
                    f"memory pressure ({mem_ratio:.0%} of cgroup limit) — "
                    "refusing new browser launch"
                ),
                30,
                error_class="memory_pressure",
                mem_ratio=round(mem_ratio, 3),
            )

    # Queue-full backpressure (active + queued)
    if _navigate_in_flight >= NAVIGATE_MAX_CONCURRENT + NAVIGATE_MAX_QUEUE:
        _record_nav_outcome("throttled")
        _log_nav_outcome("throttled", 429, request.url, (time.monotonic() - start) * 1000)
        return _backpressure(
            429, "navigate concurrency limit reached", 15,
            navigate_in_flight=_navigate_in_flight,
        )

    _navigate_in_flight += 1
    # [wave-33 T33-4] per-call registry: the worker tracks its browser roots;
    # the 408 arm below kills them (PID-reuse guarded) instead of leaving the
    # executor thread browsing for a caller that is gone.
    call_id = f"navigate-{time.monotonic_ns()}"
    _ephemeral_register(call_id, "navigate")
    try:
        async with NAVIGATE_SEMAPHORE:
            loop = asyncio.get_event_loop()
            # [wave-91 D7/F8] minimal uc arm — fetch shape only (validated
            # above), routed AFTER the W4 memory gate and inside this
            # semaphore: same admission discipline as the other browser arms.
            # uc-proven drafts self-launch via the UC template and never call
            # /navigate; full action support is a follow-up wave if PX-class
            # listings ever need browser discovery.
            if method == "uc":
                from .probe import _navigate_uc_fetch

                try:
                    result = await asyncio.wait_for(
                        loop.run_in_executor(
                            NAVIGATE_EXECUTOR,
                            # [wave-92] the uc arm MUST carry its own caller
                            # budget: NavigateRequest.timeout can be as low
                            # as 5s (wall request.timeout + 30), so an
                            # unwrapped sustain phase would fall to the 85s
                            # unknown-caller fallback ON TOP of fetch-1
                            # elapsed and orphan the caller. Set INSIDE the
                            # worker (see _run_with_sustain_budget).
                            lambda: _run_with_sustain_budget(
                                request.timeout,
                                lambda: _navigate_uc_fetch(
                                    request.url,
                                    request.proxy_tier,
                                    request.timeout,
                                ),
                            ),
                        ),
                        timeout=request.timeout + 30,
                    )
                except asyncio.TimeoutError:
                    _record_nav_outcome("fail")
                    _log_nav_outcome(
                        "fail", 408, request.url, (time.monotonic() - start) * 1000
                    )
                    return JSONResponse(
                        status_code=408,
                        content={
                            "success": False,
                            "error": (
                                f"navigate timed out after {request.timeout + 30}s"
                            ),
                            "elapsed": round(time.monotonic() - start, 2),
                        },
                    )
                result["elapsed"] = round(time.monotonic() - start, 2)
                # the transport completed (a blocked page is a site verdict,
                # not a system failure — matches the browser arms)
                _record_nav_outcome("ok")
                _log_nav_outcome("ok", 200, request.url, result["elapsed"] * 1000)
                return JSONResponse(content=result)
            # B2: two attempts. An infra-class failure (Chrome crash, launch
            # failure, resource pressure) gets ONE bounded self-heal round —
            # real CDP probe + restart of any dead persistent Chrome — before
            # the classified error returns. Site failures don't retry.
            for attempt in (1, 2):
                try:
                    result = await asyncio.wait_for(
                        loop.run_in_executor(
                            NAVIGATE_EXECUTOR,
                            _run_navigate_sync,
                            request.url,
                            request.actions,
                            request.extract,
                            method,
                            request.proxy_tier,
                            request.country,
                            request.stealth,
                            request.timeout,
                            request.return_what,
                            request.wait_until,
                            request.cookies,
                            request.settle_ms,
                            request.wait_for,
                            call_id,
                        ),
                        timeout=request.timeout + 30,
                    )
                    result["elapsed"] = round(time.monotonic() - start, 2)
                    _record_nav_outcome("ok")
                    _log_nav_outcome("ok", 200, request.url, result["elapsed"] * 1000)
                    if attempt == 2:
                        result["recovered_by_self_heal"] = True
                    return JSONResponse(content=result)
                except asyncio.TimeoutError:
                    killed = _ephemeral_abandon(call_id)
                    logger.warning(
                        "navigate: timed out for %s (abandoned-kill signalled %d)",
                        request.url[:200],
                        killed,
                    )
                    _record_nav_outcome("fail")
                    _log_nav_outcome("fail", 408, request.url, (time.monotonic() - start) * 1000)
                    return JSONResponse(
                        status_code=408,
                        content={
                            "success": False,
                            "error": f"navigate timed out after {request.timeout + 30}s",
                            "elapsed": round(time.monotonic() - start, 2),
                        },
                    )
                except Exception as exc:
                    err_str = str(exc)
                    from .scraper_runner import _is_chrome_death, _is_target_closed

                    infra_death = isinstance(exc, _ChromeDeathError) or _is_chrome_death(
                        err_str
                    ) or _is_target_closed(err_str)
                    resource = _classify_nav_failure(err_str) == "resource"
                    launch_stage = _is_launch_stage_failure(err_str)
                    healable = infra_death or resource or launch_stage
                    elapsed_ms = (time.monotonic() - start) * 1000
                    if healable:
                        _record_nav_outcome("crash" if infra_death else "resource" if resource else "fail")
                    if attempt == 1 and healable:
                        logger.warning(
                            "navigate: %s for %s (%.1fs) — self-healing, then retry 2/2",
                            (
                                "chrome crash" if infra_death
                                else "resource pressure" if resource
                                else "launch-stage failure"
                            ),
                            request.url[:100],
                            elapsed_ms / 1000,
                        )
                        heal = await _navigate_self_heal()
                        if heal.get("restarted"):
                            _log_nav_outcome(
                                "crash" if infra_death else "resource" if resource else "fail",
                                0, request.url, elapsed_ms, f"self_heal:{','.join(heal['restarted'])}",
                            )
                        continue
                    # Self-heal exhausted (or site failure) — classified final answer.
                    logger.exception("navigate: failed for %s", request.url[:200])
                    if infra_death:
                        _log_nav_outcome("crash", 503, request.url, elapsed_ms, "chrome_crash")
                        return _backpressure(
                            503,
                            "browser crash during navigate (self-heal exhausted)" if healable
                            else "browser crash during navigate",
                            30,
                            elapsed=round(time.monotonic() - start, 2),
                            error_class="chrome_crash",
                        )
                    # W6: launch-failure class (fork EAGAIN / OOM) counts separately —
                    # it means the container is out of air, not that the site won.
                    _outcome = _classify_nav_failure(err_str)
                    _log_nav_outcome(
                        _outcome, 502, request.url, elapsed_ms,
                        "resource" if _outcome == "resource" else "-",
                    )
                    return JSONResponse(
                        status_code=502,
                        content={
                            "success": False,
                            "error": err_str[:500],
                            "elapsed": round(time.monotonic() - start, 2),
                            **({"error_class": "resource"} if _outcome == "resource" else {}),
                        },
                    )
    finally:
        _navigate_in_flight -= 1
        _ephemeral_release(call_id)
