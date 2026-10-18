"""Cross-process signals MUST go through raw Redis, never django.core.cache.

[wave-68-bonus, third instance of the class] Django defines no ``CACHES``
setting, so ``django.core.cache.cache`` is the default per-process
LocMemCache — a write in one process/container is invisible to every other
(reader/writer pairs that span the django / celery-worker / celery-events
containers silently read nothing forever). This class shipped in
``scraper.tasks`` for the resume-exec lock (jobs 582/583/584) after the
traversal lock hit the same wall (jobs 351/352, ``graph._traversal_redis``).
The wave-67 micro-lane heartbeat and the wave-33 tester-skip counter are the
third and fourth instances — hence this neutral home, importable from
``micro_lane``, ``agents.tools.browser_http`` and ``tasks`` without cycles.

Deliberate scope: a raw-redis escape hatch for NAMED cross-process keys.
Not a replacement cache backend — a global LocMem→Redis swap would silently
change every same-process user at once (rejected in
docs/plans/wave68-bonus-bugfixes-rca-plan.md, Part A).
"""
from __future__ import annotations


class _RedisSetnxStore:
    """Raw-Redis key/value surface shared by every process.

    ``get``/``set``/``add``/``incr``/``delete`` over a real Redis connection
    (decode_responses so string values compare equal across processes).

    ``set`` is plain last-writer-wins (heartbeats refresh); ``add`` is the
    NX lock primitive the resume lock needs — do NOT swap their semantics.
    ``incr`` creates missing keys at 1 (redis INCR semantics), which replaces
    the old django-cache add-0-then-incr dance for lifetime counters.
    """

    _shared = None

    def __init__(self, client):
        self._client_ref = client

    @classmethod
    def from_broker_url(cls):
        if cls._shared is None:
            import redis as _redis
            from django.conf import settings as _django_settings

            _url = getattr(_django_settings, "REDIS_URL", None) or (
                _django_settings.CELERY_BROKER_URL
            )
            cls._shared = cls(
                _redis.Redis.from_url(_url, decode_responses=True)
            )
        return cls._shared

    def add(self, key, value, timeout=None):
        return bool(self._client_ref.set(key, value, nx=True, ex=timeout))

    def set(self, key, value, timeout=None):
        """Last-writer-wins write; ``timeout`` = TTL seconds (``ex``)."""
        self._client_ref.set(key, value, ex=timeout)

    def incr(self, key):
        """Missing key counts from 0 → returns 1 on first increment."""
        return int(self._client_ref.incr(key))

    def get(self, key, default=None):
        out = self._client_ref.get(key)
        return out if out is not None else default

    def delete(self, key):
        return self._client_ref.delete(key)


def get_shared() -> _RedisSetnxStore:
    """Process-wide shared client (the classmethod singleton, wrapped for
    monkeypatching in tests — patch THIS, not the classmethod)."""
    return _RedisSetnxStore.from_broker_url()
