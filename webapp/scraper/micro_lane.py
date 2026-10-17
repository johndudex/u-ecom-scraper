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
micro worker process must ``cache.set(MICRO_HEARTBEAT_KEY, <epoch>, 90)``
every ≤30s while alive. The TTL is the freshness window.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

MICRO_QUEUE = "micro"
MICRO_HEARTBEAT_KEY = "scraper:micro-worker-heartbeat"
MICRO_HEARTBEAT_FRESH_S = 90
# Plan line: "url_list n≤2 → micro". Unknown count degrades to main.
MICRO_MAX_SEEDS = 2


def _micro_worker_alive() -> bool:
    """Fresh heartbeat (<90s, TTL-enforced) or bust. Any cache backend
    failure degrades to dead — routing must never depend on Redis health."""
    try:
        from django.core.cache import cache

        return cache.get(MICRO_HEARTBEAT_KEY) is not None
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
