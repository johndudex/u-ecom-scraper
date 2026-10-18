"""[wave-67 Q3] Micro-lane routing — small jobs skip the 3-slot pool.

Modeled fleet saving: −1,455 wait-min (url_list jobs queuing behind
hours-long navigation builds for slots they hold for seconds).

Stage-2 contract (this module): the route is decided at the single
mandated choke point (``scraper.tasks.dispatch_scrape_job``) and is
gated on a LIVE consumer — nothing is ever published to the ``micro``
queue unless a micro worker heartbeat is fresh (<90s). Without the
Stage-3 worker the gate is always closed and every task routes to main:
today's behavior, by construction. The v1 failure (tasks stranded in an
unconsumed queue) therefore cannot happen at publish time; the watchdog's
rescue arm (``scraper.tasks._rescue_micro_stranded_jobs``) covers the
inverse window — a micro worker that dies AFTER publishing.

Stage-3 (worker activation, user-gated) owns the heartbeat SETTER: the
micro worker process must, every ≤30s while alive::

    from scraper.redis_store import get_shared
    get_shared().set(MICRO_HEARTBEAT_KEY, str(time.time()),
                     timeout=MICRO_HEARTBEAT_FRESH_S)

The key lives in RAW Redis (``scraper.redis_store``) — never Django's cache
framework: no CACHES setting means the default per-process LocMemCache, so
the setter (worker container) and the three reader containers (django,
celery-worker prefork children, celery-events rescue arm) could never see
each other's writes [wave-68-bonus RCA]. The reader enforces freshness on
the stored epoch itself (belt); the setter's TTL is the braces.
"""
from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

MICRO_QUEUE = "micro"
MICRO_HEARTBEAT_KEY = "scraper:micro-worker-heartbeat"
MICRO_HEARTBEAT_FRESH_S = 90
# Plan line: "url_list n≤2 → micro". Unknown count degrades to main.
MICRO_MAX_SEEDS = 2


def _micro_worker_alive() -> bool:
    """Fresh heartbeat (<90s) or bust.

    Freshness is enforced HERE on the stored epoch (reader-side), so a
    missing/stale/corrupt key all degrade to dead — routing must never
    depend on Redis health, and the contract no longer rests on the future
    setter choosing the right TTL.
    """
    try:
        from scraper.redis_store import get_shared

        raw = get_shared().get(MICRO_HEARTBEAT_KEY)
        if raw is None:
            return False
        return (time.time() - float(raw)) <= MICRO_HEARTBEAT_FRESH_S
    except Exception:
        return False


def route_queue_for_job(input_mode: str | None, seed_count: int | None) -> str:
    """``MICRO_QUEUE`` when this job fits the micro lane, else ``""`` (main).

    Main is the default for EVERY miss: wrong mode, unknown seed count,
    oversized list, or no live micro worker.
    """
    if input_mode != "url_list":
        return ""
    if seed_count is None or seed_count > MICRO_MAX_SEEDS:
        return ""
    if not _micro_worker_alive():
        return ""
    return MICRO_QUEUE
