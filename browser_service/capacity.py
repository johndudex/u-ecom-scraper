"""Launch-capacity primitives shared by server.py and probe.py.

[wave-91 Surface B] Extracted from server.py so the uc rung can mirror the
admission discipline WITHOUT importing server: server.py imports probe.py at
module level AND owns the FastAPI app (which the stub-package test pattern
cannot load), so the import back is forbidden. Everything here is fastapi-
free and stdlib-only (os).

Two halves of launch admission live here:
- the cgroup memory-ratio reader plus its GLOBAL_MEMORY_GATE_RATIO default
  (server._admit consumes both, textually unchanged);
- the /probe-single slot counter (PROBE_MAX_CONCURRENT) with acquire/release
  plus a PEEK accessor — the peek exists so the uc rung (the /probe walk has
  no per-rung admission) can refuse to launch into a full box without
  double-charging the slot /probe-single already holds.
"""

import os

# [wave-33 C1b] capacity admission for the OTHER browser-launching surfaces
# (/probe-single browser rungs, /scrape). Looser than navigate's 0.85: a
# timed-out probe caller is re-driven soon after, and /scrape is a bounded
# pool — both deserve headroom before the ceiling.
GLOBAL_MEMORY_GATE_RATIO = float(os.environ.get("GLOBAL_MEMORY_GATE_RATIO", "0.90"))


def _cgroup_memory_ratio() -> float | None:
    """Current cgroup memory usage / limit, or None when undeterminable.

    Reads cgroup v2 first (/sys/fs/cgroup/memory.{current,max}), then v1.
    ``max``/unlimited limits yield None (no meaningful ratio).
    """
    try:
        with open("/sys/fs/cgroup/memory.current") as fh:
            current = int(fh.read().strip())
        with open("/sys/fs/cgroup/memory.max") as fh:
            raw = fh.read().strip()
        if raw == "max":
            return None
        limit = int(raw)
        return (current / limit) if limit > 0 else None
    except (OSError, ValueError):
        pass
    try:
        with open("/sys/fs/cgroup/memory/memory.usage_in_bytes") as fh:
            current = int(fh.read().strip())
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes") as fh:
            limit = int(fh.read().strip())
        # v1 reports a huge sentinel for "no limit"
        if limit <= 0 or limit > (1 << 60):
            return None
        return current / limit
    except (OSError, ValueError):
        return None


# ── [wave-33 D2] probe-slot admission ────────────────────────────────────────
# /probe-single capacity via a SECOND slot counter, deliberately NOT
# PROBE_LOCK: the lock serializes a single-rung listing probe behind a
# multi-minute /probe ladder (or /render), and the caller reports the
# lock-wait as a site verdict ("playwright failed" for a site it never
# actually tried). Slots bound concurrent browser-launching rungs instead;
# excess callers get the same 429 shape the C1a callers already park on.
# HTTP-flavoured rungs (direct_http_*, fingerprint_*) stay exempt — cheap
# diagnostics, no browser, nothing to gate. The counter is only ever touched
# from the event loop between awaits, so no lock of its own — except the
# wave-93.3 async lane (POST /probe-single/async): its submits and releases
# run on executor/reaper threads and serialize through probe_async's
# _SLOT_LOCK instead (single-owner release, GAP A).
PROBE_MAX_CONCURRENT = int(os.environ.get("PROBE_MAX_CONCURRENT", "2"))
_probe_slots_in_use = 0


def probe_slots_in_use() -> int:
    return _probe_slots_in_use


def probe_slots_available() -> bool:
    """Peek (no acquire): a rung refusing on this must not double-charge a
    slot its caller (/probe-single) already holds."""
    return _probe_slots_in_use < PROBE_MAX_CONCURRENT


def _probe_slot_try_acquire() -> bool:
    global _probe_slots_in_use
    if _probe_slots_in_use >= PROBE_MAX_CONCURRENT:
        return False
    _probe_slots_in_use += 1
    return True


def _probe_slot_release() -> None:
    global _probe_slots_in_use
    _probe_slots_in_use = max(0, _probe_slots_in_use - 1)
