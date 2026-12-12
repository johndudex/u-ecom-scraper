"""Async probe registry for the /probe-single async submit+poll lane.

[wave-93.3 D1 — service side] The Dec-2026 gateway cut killed every probe
rung POST that outlived ~60s. The worker (probe_tools.py, commit 0fbd653)
now submits ``POST /probe-single/async`` and polls
``GET /probe-single/poll/{id}`` for long rungs; THIS module is the service
side's registry for those in-flight entries.

HARD CONSTRAINT: fastapi-free, stdlib-only (threading / time /
concurrent.futures / logging). browser_service/__init__ imports server.py
which needs fastapi — absent in the django test image — so this module must
stay loadable standalone (the tests import it by file path, the selfheal W9
idiom).

Ownership model (master_plan ITEM D1 "Slot accounting", ADV-1 B4 + R19 GAP A):

- ``_ASYNC_PROBES`` maps poll_id → entry. Entry fields: ``future`` (the
  PROBE_ASYNC_EXECUTOR future running the probe), ``call_id`` (the ephemeral
  registry key; None for HTTP/fingerprint rungs which launch nothing),
  ``method``, ``payload_timeout``, ``created``, ``last_poll`` (0.0 until the
  first poll), ``expires`` (observability stamp, refreshed on each poll),
  ``released`` (THE single-owner slot-release gate), ``result_cache``
  ((status_code, body) once terminal), ``done_released`` (a terminal cache
  exists), ``settled_at`` (when the cache was written).

- SINGLE-OWNER RELEASE: the per-entry ``released`` flag is the ONLY gate on
  the slot counter. The executor-thread settle (``async_settle``), the poll
  terminal pop (``async_poll``) and the reaper (``async_reap``) each
  consult+flip it via ``_release_locked`` under ``_SLOT_LOCK`` — double
  release is impossible by construction (capacity.py's ``max(0, -1)``
  underflow → over-admission was the hazard). EVERY async-lane slot-counter
  mutation (the submit-time acquire via ``async_slot_acquire`` AND every
  release hook call) runs under the same lock; the sync lane stays
  event-loop-only. Lock order everywhere: ``_REG_LOCK`` → ``_SLOT_LOCK``,
  never the reverse.

- Reaper contract (``async_reap``): (a) a not-done rung whose last activity
  (max(created, last_poll)) + payload_timeout + TTL_EXTRA has passed is
  abandoned — the injected abandon hook kills its launched roots — and its
  entry CACHES the 504 deadline shape so a late poll replays the 504 exactly
  like the sync deadline arm (B1); the entry itself is kept until claimed or
  grace-dropped. (b) a done-but-never-polled entry is dropped past
  CLAIM_GRACE (force-releasing the slot if the wrapper died before settle).
  (c) fully-released entries drop past the same grace.

B1 (terminal replay): terminal poll responses return the ORIGINAL status
code — 200 for genuine completions (including the legacy 200-None-blocked
shape), 504 for the deadline arm, 500 for the exception arm — so the
worker's ``raise_for_status() + json()`` classifies byte-identically to the
sync path.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

logger = logging.getLogger(__name__)

# poll_id → entry dict. Bounded by the route's registry cap (submit refuses
# past it) + the reaper's grace drops; entries never accumulate unbounded.
_ASYNC_PROBES: dict[str, dict] = {}
_REG_LOCK = threading.Lock()
_SLOT_LOCK = threading.Lock()

# Injected collaborators (server.py wires them at import so the container's
# single module instance is the production wiring; tests inject counting
# doubles). slot_release: () → None (capacity._probe_slot_release). abandon:
# (call_id) → int (server._ephemeral_abandon).
_SLOT_RELEASE_FN: Callable[[], None] | None = None
_ABANDON_FN: Callable[[str], Any] | None = None

# Env knobs (call-time tolerant reads — flip without a redeploy).
PROBE_ASYNC_TTL_EXTRA_ENV = "SCRAPER_PROBE_ASYNC_TTL_EXTRA_S"
PROBE_ASYNC_CLAIM_GRACE_ENV = "SCRAPER_PROBE_ASYNC_CLAIM_GRACE_S"
_ASYNC_TTL_EXTRA_DEFAULT_S = 120.0
_ASYNC_CLAIM_GRACE_DEFAULT_S = 300.0

# The reaper caches this EXACT body for abandoned rungs — the legacy sync
# deadline arm's 504 shape (server.py probe_single), so a replayed poll
# classifies byte-identically (B1).
_DEADLINE_ERROR = "Probe deadline exceeded"


def async_configure(
    slot_release: Callable[[], None] | None = None,
    abandon: Callable[[str], Any] | None = None,
) -> None:
    """Inject the capacity/ephemeral collaborators (server wiring / tests)."""
    global _SLOT_RELEASE_FN, _ABANDON_FN
    if slot_release is not None:
        _SLOT_RELEASE_FN = slot_release
    if abandon is not None:
        _ABANDON_FN = abandon


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val > 0 else default


def async_ttl_extra_s() -> float:
    """Extra TTL added past payload_timeout before the reaper abandons a
    not-done rung (default 120)."""
    return _env_float(PROBE_ASYNC_TTL_EXTRA_ENV, _ASYNC_TTL_EXTRA_DEFAULT_S)


def async_claim_grace_s() -> float:
    """How long a terminal (released) or done-unclaimed entry lingers for a
    late poll before the reaper drops it (default 300)."""
    return _env_float(PROBE_ASYNC_CLAIM_GRACE_ENV, _ASYNC_CLAIM_GRACE_DEFAULT_S)


# ── single-owner slot release (GAP A) ────────────────────────────────────────


def _release_locked(entry: dict) -> bool:
    """Consult+flip ``entry["released"]`` under ``_SLOT_LOCK`` and run the
    slot-release hook INSIDE the same lock so the counter mutation serializes
    with the submit-time acquire. Caller MUST hold ``_REG_LOCK`` (lock order
    _REG_LOCK → _SLOT_LOCK, never reversed). Returns True when THIS caller
    won the flip (is the release owner)."""
    with _SLOT_LOCK:
        if entry["released"]:
            return False
        entry["released"] = True
        fn = _SLOT_RELEASE_FN
        if fn is not None:
            try:
                fn()
            except Exception:
                logger.exception("async probe slot release hook failed")
    return True


def async_slot_acquire(acquire_fn: Callable[[], bool]) -> bool:
    """Run the slot acquire under ``_SLOT_LOCK`` — the submit side of the
    same serialization the releases use (GAP A)."""
    with _SLOT_LOCK:
        try:
            return bool(acquire_fn())
        except Exception:
            logger.exception("async probe slot acquire hook failed")
            return False


# ── registry primitives ──────────────────────────────────────────────────────


def async_can_accept(max_pending: int) -> bool:
    """Registry cap check — the async route refuses (429 async_full) past it."""
    with _REG_LOCK:
        return len(_ASYNC_PROBES) < max_pending


def async_submit(
    poll_id: str,
    future: Future | None,
    call_id: str | None,
    payload_timeout: float,
    method: str | None = None,
) -> None:
    """Register an async probe BEFORE its executor submit (the route passes
    ``future=None`` and attaches the real executor future right after via
    ``async_attach_future`` — both synchronously on the event loop before the
    202, so a fast worker can never outrun its own registration: settled or
    bailed, the wrapper always finds its entry)."""
    now = time.monotonic()
    payload_timeout = float(payload_timeout or 0)
    entry = {
        "future": future if future is not None else Future(),
        "call_id": call_id,
        "method": method,
        "payload_timeout": payload_timeout,
        "created": now,
        "last_poll": 0.0,
        "expires": now + payload_timeout + async_ttl_extra_s(),
        "released": False,
        "result_cache": None,
        "done_released": False,
        "settled_at": None,
    }
    with _REG_LOCK:
        _ASYNC_PROBES[poll_id] = entry


def async_attach_future(poll_id: str, future: Future) -> None:
    """Swap the placeholder future for the real executor future. Runs on the
    event loop before the 202 — no poll can interleave — and never before
    the entry exists."""
    with _REG_LOCK:
        entry = _ASYNC_PROBES.get(poll_id)
        if entry is not None:
            entry["future"] = future


def async_settle(poll_id: str, status_code: int, body: dict) -> bool:
    """The executor thread's terminal path: cache (status_code, body) and
    release the slot IF this caller wins the single-owner flip. False means
    the entry is gone or already released (a poll/reaper raced us) — the
    caller must then do nothing (no cache overwrite, no double release)."""
    now = time.monotonic()
    with _REG_LOCK:
        entry = _ASYNC_PROBES.get(poll_id)
        if entry is None or entry["released"]:
            return False
        entry["result_cache"] = (int(status_code), body)
        entry["done_released"] = True
        entry["settled_at"] = now
        return _release_locked(entry)


def async_poll(poll_id: str, now: float) -> tuple:
    """The poll route's registry half (µs-scale, lock-protected — no executor).

    Returns ("pending", age_s) — the entry was re-inserted (pop-then-reinsert
    keeps single-owner semantics under the lock) — ("terminal", status_code,
    body) — the entry was POPPED, its cached-or-pulled verdict returned — or
    ("missing", None) for an unknown/expired id."""
    with _REG_LOCK:
        entry = _ASYNC_PROBES.pop(poll_id, None)
        if entry is None:
            return ("missing", None)
        cached = entry["result_cache"]
        future: Future = entry["future"]
        if cached is None and not future.done():
            entry["last_poll"] = now
            entry["expires"] = now + entry["payload_timeout"] + async_ttl_extra_s()
            _ASYNC_PROBES[poll_id] = entry
            return ("pending", now - entry["created"])
        if cached is None:
            # future.done() with no cache: the wrapper died before settling —
            # pull the exception into the legacy 500 arm's shape so the
            # worker's raise_for_status still classifies byte-identically.
            exc = None
            try:
                exc = future.exception()
            except Exception:
                exc = None
            error = (
                f"{type(exc).__name__}: {exc}" if exc is not None
                else "async probe worker finished without a terminal result"
            )
            cached = (
                500,
                {
                    "success": False,
                    "method": entry.get("method"),
                    "error": str(error)[:500],
                    "elapsed": 0,
                },
            )
            entry["result_cache"] = cached
            entry["done_released"] = True
            entry["settled_at"] = now
        _release_locked(entry)
    # NOTE: the slot hook ran inside _release_locked under _SLOT_LOCK.
    return ("terminal", cached[0], cached[1])


def async_is_released(poll_id: str) -> bool:
    """True when the entry is settled/gone — a queued-but-not-started worker
    body bails on this instead of launching a probe nobody will poll."""
    with _REG_LOCK:
        entry = _ASYNC_PROBES.get(poll_id)
        return entry is None or bool(entry["released"])


def async_reap(now: float, ttl_extra: float, claim_grace: float) -> dict:
    """The 15s lifespan sweep. See module docstring for the three arms.

    Returns a small report dict for the caller's log line."""
    abandon_ids: list = []
    dropped = 0
    with _REG_LOCK:
        for poll_id, entry in list(_ASYNC_PROBES.items()):
            future: Future = entry["future"]
            created = entry["created"]
            last_poll = entry["last_poll"] or created
            if entry["result_cache"] is None and not future.done():
                # (a) TTL abandon — keyed on LAST ACTIVITY so a recently-
                # polled live rung is never killed (R13 #18).
                if now > max(created, last_poll) + entry["payload_timeout"] + ttl_extra:
                    entry["result_cache"] = (
                        504,
                        {
                            "success": False,
                            "method": entry.get("method"),
                            "error": _DEADLINE_ERROR,
                        },
                    )
                    entry["done_released"] = True
                    entry["settled_at"] = now
                    _release_locked(entry)
                    if entry.get("call_id"):
                        abandon_ids.append(entry["call_id"])
                    # the entry STAYS: a late poll replays the 504 (B1); the
                    # grace arm below drops it once claimed or expired.
                    logger.warning(
                        "async probe %s (method=%s) abandoned past "
                        "last_activity+payload+%.0fs — cached the 504 deadline "
                        "shape for the late poll",
                        poll_id,
                        entry.get("method"),
                        ttl_extra,
                    )
                continue
            if entry["released"]:
                # (c) fully-released entries drop past the claim grace —
                # settled-and-claimed, settled-unclaimed, or reaped-504.
                anchor = max(created, entry["last_poll"], entry.get("settled_at") or 0.0)
                if now > anchor + claim_grace:
                    del _ASYNC_PROBES[poll_id]
                    dropped += 1
            elif future.done() and not entry["last_poll"] and now > created + claim_grace:
                # (b) done + never polled + past grace: the caller vanished
                # after the 202. Release the slot once (no-op when the
                # wrapper settled normally) and drop — a late poll then gets
                # the 404-expired shape, which the worker classifies as infra.
                _release_locked(entry)
                del _ASYNC_PROBES[poll_id]
                dropped += 1
                logger.warning(
                    "async probe %s (method=%s) done-but-never-polled past "
                    "%.0fs claim grace — dropped",
                    poll_id,
                    entry.get("method"),
                    claim_grace,
                )
    for call_id in abandon_ids:
        fn = _ABANDON_FN
        if fn is not None:
            try:
                fn(call_id)
            except Exception:
                logger.exception(
                    "async probe abandon hook failed for %s", call_id
                )
    with _REG_LOCK:
        pending = len(_ASYNC_PROBES)
    return {
        "pending": pending,
        "abandoned": len(abandon_ids),
        "dropped": dropped,
    }


def async_snapshot() -> dict:
    """Log-safe registry view (SessionLog rows / ad-hoc debugging)."""
    now = time.monotonic()
    with _REG_LOCK:
        entries = [
            {
                "poll_id": poll_id,
                "method": e.get("method"),
                "age_s": round(now - e["created"], 1),
                "idle_s": round(now - (e["last_poll"] or e["created"]), 1),
                "released": e["released"],
                "cached": e["result_cache"] is not None,
            }
            for poll_id, e in _ASYNC_PROBES.items()
        ]
    return {"pending": len(entries), "entries": entries}
