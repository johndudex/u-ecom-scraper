"""[wave-68-bonus] The cross-process signal net — tests the class never had.

Three shipped bugs share one shape: a key written in one process and read in
another rode ``django.core.cache`` (per-process LocMem — no CACHES setting),
so the read side saw nothing, forever. Jobs 351/352 (traversal lock) and
582/583/584 (exec lock) were fixed with raw Redis; the wave-67 micro-lane
heartbeat and the wave-33 tester-skip counter shipped the bug twice more.
Rule adopted with this file: a cross-process signal is tested by ROUND-TRIP
through the real backend — two independent Redis clients here stand in for
the two processes — never by mocking the accessor under test.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave68_redis_store.py -q'
"""
from __future__ import annotations

import os
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

micro_lane = pytest.importorskip("scraper.micro_lane")
redis_store = pytest.importorskip("scraper.redis_store")


def _second_client_store():
    """A SECOND Redis client instance (the shared singleton caches one
    connection) — the in-test analog of a second process/container."""
    import redis as _redis
    from django.conf import settings as _s

    _url = getattr(_s, "REDIS_URL", None) or _s.CELERY_BROKER_URL
    return redis_store._RedisSetnxStore(
        _redis.Redis.from_url(_url, decode_responses=True)
    )


def _redis_up() -> bool:
    try:
        redis_store.get_shared().get("wave68:probe")
        return True
    except Exception:
        return False


skip_no_redis = pytest.mark.skipif(not _redis_up(), reason="redis unreachable")

MICRO_KEY = micro_lane.MICRO_HEARTBEAT_KEY


@skip_no_redis
class TestStoreRoundTrip:
    def test_set_then_get_across_independent_clients(self):
        store_a = redis_store.get_shared()
        store_b = _second_client_store()
        key = f"wave68:test:{uuid.uuid4().hex}"
        try:
            store_a.set(key, "v1", timeout=60)
            assert store_b.get(key) == "v1"
        finally:
            store_a.delete(key)

    def test_set_is_last_writer_wins(self):
        """``set`` is a plain write (heartbeats refresh) — unlike the NX-only
        ``add``, which would refuse every refresh after the first."""
        store_a = redis_store.get_shared()
        store_b = _second_client_store()
        key = f"wave68:test:{uuid.uuid4().hex}"
        try:
            store_a.set(key, "v1", timeout=60)
            store_a.set(key, "v2", timeout=60)
            assert store_b.get(key) == "v2"
        finally:
            store_a.delete(key)

    def test_set_honors_ttl(self):
        store = redis_store.get_shared()
        key = f"wave68:test:{uuid.uuid4().hex}"
        try:
            store.set(key, "v", timeout=120)
            ttl = int(store._client_ref.ttl(key))
            assert 0 < ttl <= 120
        finally:
            store.delete(key)

    def test_incr_counts_from_one_and_persists_across_clients(self):
        """Replaces the django-cache add(0)-then-incr dance for lifetime
        counters (redis INCR creates missing keys at 1)."""
        store_a = redis_store.get_shared()
        store_b = _second_client_store()
        key = f"wave68:test:{uuid.uuid4().hex}"
        try:
            assert store_a.incr(key) == 1
            assert store_b.incr(key) == 2
            assert store_a.get(key) == "2"
        finally:
            store_a.delete(key)


@skip_no_redis
class TestMicroHeartbeatLive:
    def test_no_key_is_dead(self):
        redis_store.get_shared().delete(MICRO_KEY)
        assert micro_lane._micro_worker_alive() is False

    def test_fresh_heartbeat_written_by_another_client_is_alive(self):
        writer = _second_client_store()
        reader = redis_store.get_shared()
        try:
            writer.set(MICRO_KEY, str(time.time()), timeout=micro_lane.MICRO_HEARTBEAT_FRESH_S)
            assert reader.get(MICRO_KEY) is not None
            assert micro_lane._micro_worker_alive() is True
        finally:
            writer.delete(MICRO_KEY)

    def test_stale_heartbeat_is_dead_even_though_key_exists(self):
        writer = _second_client_store()
        reader = redis_store.get_shared()
        try:
            stale = time.time() - micro_lane.MICRO_HEARTBEAT_FRESH_S - 5
            writer.set(MICRO_KEY, str(stale), timeout=micro_lane.MICRO_HEARTBEAT_FRESH_S)
            assert reader.get(MICRO_KEY) is not None  # key present…
            assert micro_lane._micro_worker_alive() is False  # …but not fresh
        finally:
            writer.delete(MICRO_KEY)


@skip_no_redis
class TestTesterSkipCounterLive:
    """[wave-33 E1 bug, fixed wave-68-bonus] The /health gauge read 0
    forever: writes landed in a worker child's LocMem, the django reader
    looked in its own. Both sides now share raw Redis."""

    @pytest.fixture
    def _test_key(self, monkeypatch):
        import agents.tools.browser_http as bh

        key = f"wave68:test:skips:{uuid.uuid4().hex}"
        monkeypatch.setattr(bh, "TESTER_SKIP_CACHE_KEY", key)
        yield key
        try:
            redis_store.get_shared().delete(key)
        except Exception:
            pass

    def test_record_is_visible_to_the_dashboard_reader(self, _test_key):
        import agents.tools.browser_http as bh

        from scraper.views import _browser_tester_skips_total

        writer = _second_client_store()  # stand-in for the worker child
        monkey_key = bh.TESTER_SKIP_CACHE_KEY

        first = bh.record_browser_tester_skip()
        second = bh.record_browser_tester_skip()
        assert (first, second) == (1, 2)
        # an independent client sees the same count (the LocMem bug would
        # have made this read 0)
        assert int(writer.get(monkey_key) or 0) == 2
        # the django-container-side reader the /health gauge calls
        assert _browser_tester_skips_total() == 2

    def test_backend_failure_never_breaks_the_park_path(self, _test_key):
        import agents.tools.browser_http as bh

        def boom():
            raise RuntimeError("redis down")

        import scraper.redis_store as rs

        orig = rs.get_shared
        try:
            rs.get_shared = boom  # module binding used via function-level import
            assert bh.record_browser_tester_skip() == 0
            assert bh.browser_tester_skips_total() == 0
        finally:
            rs.get_shared = orig

    def test_counter_never_rides_django_cache(self):
        src = open(
            os.path.join(ROOT, "webapp", "agents", "tools", "browser_http.py"),
            encoding="utf-8",
        ).read()
        assert "django.core.cache" not in src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
