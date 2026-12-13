"""[wave-93.3 D2] browser_service fast /health lane (:8004).

The main /health handler shares the uvicorn event loop with every /scrape,
/probe and /navigate dispatch — when the loop wedges (prod 11-24/25: alive,
refusing nothing but never scheduling), /health dies WITH the loop and the
only remaining signal is a platform restart N hours later. The fast lane is
a stdlib ``http.server.ThreadingHTTPServer`` on its own OS thread answering
GET /health from cached state + a loop heartbeat the event loop stamps every
1s: a wedged loop stops stamping → the fast lane degrades/dead while the
main handler is unreachable. Django consumers retarget in the SAME wave
(django-side commit); selfheal STAYS on :8001 on purpose — a fast-lane-only
flap must never restart the container (guard-pinned here).

Hard module constraints (pinned): fast_health.py imports STDLIB ONLY — no
fastapi, no asyncio, no run_in_executor (it runs on a plain daemon thread
and must stay importable in the django test image, where fastapi is absent,
via the file-location harness below).

Run: docker compose exec -T -w /app/webapp django python -m pytest ../tests/test_wave933_fast_health.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAST_HEALTH_PATH = os.path.join(ROOT, "browser_service", "fast_health.py")
SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")
SELFHEAL_PATH = os.path.join(ROOT, "browser_service", "selfheal.py")
DOCKERFILE_PATH = os.path.join(ROOT, "browser_service", "Dockerfile")
COMPOSE_PATH = os.path.join(ROOT, "docker-compose.yml")

# The 17 flat consumer keys (master_plan ITEM D2 BODY SUPERSET, R14 #6) — the
# django consumer forwards these verbatim; the fast lane must carry every one
# plus the loop/browsable/lane extras. Pinned as a SUBSET assertion: extra
# telemetry keys are allowed, a MISSING key is a consumer break.
FAST_BODY_KEYS = [
    "status",
    "mcp_chrome_running",
    "scraper_chrome_running",
    "xvfb_running",
    "mcp_process_alive",
    "scraper_chrome_state",
    "navigate_recent",
    "gauges",
    "mcp_cdp_port",
    "scraper_cdp_port",
    "mcp_cdp_latency_ms",
    "scraper_cdp_latency_ms",
    "mcp_cdp_alive",
    "scraper_cdp_alive",
    "proxy_datacenter",
    "proxy_residential",
    "uptime_seconds",
]


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _fh_src() -> str:
    return _read(FAST_HEALTH_PATH)


def _server_src() -> str:
    return _read(SERVER_PATH)


_LOAD_COUNTER = iter(range(10000))


def _load_fast_health():
    """Load fast_health.py as a STANDALONE module (no package import).

    browser_service/__init__ does ``from .server import app`` (fastapi) —
    absent in the django test image — so the harness loads the file directly.
    fast_health uses no relative imports, so this is exact. Every call
    re-executes the module: fresh _FAST_DEGRADED_SINCE cells per test.
    """
    spec = importlib.util.spec_from_file_location(
        f"fast_health_w933_{next(_LOAD_COUNTER)}", FAST_HEALTH_PATH
    )
    assert spec and spec.loader, "fast_health.py must be importable from file"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Realistic provider payload — mirrors what server.py's fast-lane state
# provider pulls from the cached snapshots (all healthy → verdict ok).
def _raw_healthy() -> dict:
    return {
        "pool_health": {
            "ready": True,
            "xvfb_running": True,
            "mcp_chrome_running": True,
            "scraper_chrome_running": True,
            "scraper_chrome_state": "up",
            "mcp_cdp_port": 9222,
            "scraper_cdp_port": 9223,
        },
        "liveness": {
            "mcp_cdp_alive": True,
            "scraper_cdp_alive": True,
            "mcp_cdp_latency_ms": 4,
            "scraper_cdp_latency_ms": 5,
        },
        "scraper_not_required": False,
        "mcp_process_alive": True,
        "mcp_http_state": "up",
        "nav_recent": {
            "ok": 3, "fail": 0, "crash": 0, "resource": 0, "throttled": 0,
            "total": 3, "state": "ok", "fail_rate": 0.0,
        },
        "poison": {"poisoned_threads": []},
        "launch_recent": {"ok": 2, "failed": 0},
        "proxy_datacenter": "available",
        "proxy_residential": "not configured",
        "cloak": {"available": True},
        "gauges": {
            "memory": {"current": 1, "limit": 2, "ratio": 0.5, "source": "cgroup_v2"}
        },
        "persist_after_s": 1500.0,
        "uptime_seconds": 42.0,
    }


class TestFastHealthSourcePins:
    def test_module_exists(self):
        assert os.path.exists(FAST_HEALTH_PATH), (
            "browser_service/fast_health.py (the fast lane) does not exist yet"
        )

    def test_stdlib_http_server_on_own_thread(self):
        src = _fh_src()
        assert "ThreadingHTTPServer" in src, (
            "the fast lane is a stdlib http.server — not a second fastapi app"
        )
        assert "threading.Thread" in src, (
            "the fast lane runs on its own OS thread — never on the event loop"
        )
        assert "daemon" in src, "lane thread + server threads must be daemons"

    def test_no_asyncio_no_executor_tokens(self):
        src = _fh_src()
        assert "run_in_executor" not in src
        assert "asyncio" not in src, (
            "fast_health must be importable without fastapi/asyncio — stdlib only"
        )

    def test_calls_verdict_and_freshness(self):
        src = _fh_src()
        assert "_compute_health_status(" in src
        assert "_apply_loop_freshness(" in src

    def test_own_degraded_cell(self):
        assert "_FAST_DEGRADED_SINCE" in _fh_src(), (
            "the fast lane owns a separate degraded-since cell (R14 #4)"
        )

    def test_never_touches_main_degraded_cell(self):
        assert "_HEALTH_DEGRADED_SINCE" not in _fh_src(), (
            "server.py's main degraded-since cell is READ-ONLY territory for "
            "the fast lane — the lanes must not share latch state"
        )

    def test_binds_all_interfaces_with_port_env(self):
        src = _fh_src()
        assert '"0.0.0.0"' in src or "'0.0.0.0'" in src, "R14 #5 pin: bind 0.0.0.0"
        assert "FAST_HEALTH_PORT" in src

    def test_kill_switch_absent(self):
        # [wave-93.5] the revert switch is deleted — the lane is always-on.
        assert "BROWSER_SERVICE_FAST_HEALTH" not in _fh_src()

    def test_served_by_fast_lane(self):
        assert '"fast_lane"' in _fh_src()

    def test_handler_error_never_500(self):
        src = _fh_src()
        assert '"handler_error"' in src
        assert "503" in src, "blanket handler failure maps to the 503 envelope"


class TestApplyLoopFreshness:
    """Pure fn matrix — the freshness override can only make the verdict
    WORSE-or-equal (never upgrade), with call-time env thresholds."""

    @pytest.fixture()
    def fn(self):
        return _load_fast_health()._apply_loop_freshness

    def test_fresh_ok_unchanged(self, fn):
        assert fn("ok", 0.4) == "ok"

    def test_stale_ok_degrades(self, fn):
        assert fn("ok", 11) == "degraded"

    def test_stale_degraded_stays_degraded(self, fn):
        assert fn("degraded", 11) == "degraded"

    def test_stale_never_upgrades_dead(self, fn):
        assert fn("dead", 11) == "dead"

    def test_stale_never_upgrades_persistent(self, fn):
        assert fn("degraded_persistent", 11) == "degraded_persistent"

    def test_past_dead_is_dead(self, fn):
        assert fn("ok", 61) == "dead"
        assert fn("degraded_persistent", 61) == "dead"
        assert fn("degraded", 61) == "dead"

    def test_env_threshold_overrides(self, fn, monkeypatch):
        monkeypatch.setenv("FAST_HEALTH_STALE_S", "5")
        monkeypatch.setenv("FAST_HEALTH_DEAD_S", "20")
        assert fn("ok", 6) == "degraded", "6s > stale=5 → at least degraded"
        assert fn("ok", 21) == "dead", "21s > dead=20 → dead"
        assert fn("degraded_persistent", 21) == "dead"
        monkeypatch.setenv("FAST_HEALTH_STALE_S", "30")
        assert fn("ok", 21) == "ok", "call-time read: raised stale threshold absorbs"


class TestStateSnapshot:
    def test_body_superset_with_fresh_heartbeat(self):
        mod = _load_fast_health()
        mod._STATE_PROVIDER = _raw_healthy
        mod._HEARTBEAT_READER = lambda: {"age_s": 0.4, "beat_count": 7}
        body = mod._state_snapshot()
        for key in FAST_BODY_KEYS:
            assert key in body, f"missing flat consumer key: {key}"
        assert body["served_by"] == "fast_lane"
        assert body["status"] == "ok"
        assert body["loop_status"] == "ok"
        assert body["loop_beat_count"] == 7
        assert body["loop_heartbeat_age_s"] == 0.4
        assert "browsable" in body and "degraded_since" in body
        assert "fast_health_elapsed_ms" in body

    def test_ok_verdict_never_latches_own_cell(self):
        mod = _load_fast_health()
        mod._STATE_PROVIDER = _raw_healthy
        mod._HEARTBEAT_READER = lambda: {"age_s": 0.4, "beat_count": 1}
        mod._state_snapshot()
        assert mod._FAST_DEGRADED_SINCE[0] is None, (
            "an ok verdict must not latch a degraded-since timestamp"
        )

    def test_dead_loop_verdict_via_freshness(self):
        mod = _load_fast_health()
        mod._STATE_PROVIDER = _raw_healthy
        mod._HEARTBEAT_READER = lambda: {"age_s": 61.0, "beat_count": 1}
        body = mod._state_snapshot()
        assert body["status"] == "dead" and body["loop_status"] == "dead"
        assert mod._FAST_DEGRADED_SINCE[0] is None, (
            "dead loop → dead verdict bypasses the degraded-since latch "
            "(same shape as server.py's _compute_health_status dead arm)"
        )

    def test_stale_heartbeat_latches_own_cell(self):
        mod = _load_fast_health()
        calls = []

        def _provider():
            calls.append(1)
            return _raw_healthy()

        mod._STATE_PROVIDER = _provider
        mod._HEARTBEAT_READER = lambda: {"age_s": 11.0, "beat_count": 2}
        body = mod._state_snapshot()
        assert body["status"] == "degraded" and body["loop_status"] == "stale"
        assert calls, "the accessor must consult the injected provider"


class TestLiveSocket:
    @pytest.fixture()
    def lane(self, monkeypatch):
        """Start the real ThreadingHTTPServer on an ephemeral port."""
        mod = _load_fast_health()
        monkeypatch.setenv("FAST_HEALTH_PORT", "0")
        handle = mod.start_fast_health(
            state_provider=_raw_healthy,
            heartbeat_reader=lambda: {"age_s": 0.4, "beat_count": 3},
        )
        assert handle is not None, "no kill switch set → lane must start"
        port = handle[1].server_address[1]
        yield mod, port
        mod.stop_fast_health(handle)

    def _get(self, port: int, timeout: float = 2.0):
        """GET /health, tolerating the 5xx arms (urllib raises HTTPError on
        them — read the envelope body either way)."""
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=timeout
            ) as resp:
                body = json.loads(resp.read())
                code = resp.status
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read())
            code = exc.code
        return code, body, time.monotonic() - t0

    def test_roundtrip_ok_200_superset(self, lane):
        mod, port = lane
        code, body, elapsed = self._get(port)
        assert code == 200
        assert elapsed < 1.0, "the fast lane must answer well inside a second"
        assert body["served_by"] == "fast_lane"
        for key in FAST_BODY_KEYS:
            assert key in body, f"missing flat consumer key over the wire: {key}"
        assert body["status"] == "ok" and body["loop_status"] == "ok"
        assert body["loop_beat_count"] == 3
        assert body["mcp_chrome_running"] is True
        assert body["gauges"]["memory"]["ratio"] == 0.5

    def test_stale_heartbeat_degrades_200(self, lane, monkeypatch):
        mod, port = lane
        monkeypatch.setattr(
            mod, "_HEARTBEAT_READER", lambda: {"age_s": 11.0, "beat_count": 99}
        )
        code, body, _ = self._get(port)
        assert code == 200
        assert body["status"] == "degraded"
        assert body["loop_status"] == "stale"
        assert body["loop_heartbeat_age_s"] == 11.0

    def test_dead_heartbeat_503(self, lane, monkeypatch):
        mod, port = lane
        monkeypatch.setattr(
            mod, "_HEARTBEAT_READER", lambda: {"age_s": 61.0, "beat_count": 99}
        )
        code, body, _ = self._get(port)
        assert code == 503
        assert body["status"] == "dead" and body["loop_status"] == "dead"

    def test_provider_exception_is_503_handler_error_never_500(
        self, lane, monkeypatch
    ):
        mod, port = lane

        def _boom():
            raise RuntimeError("provider exploded")

        monkeypatch.setattr(mod, "_STATE_PROVIDER", _boom)
        code, body, elapsed = self._get(port)
        assert code == 503, "handler failure is a 503 envelope — NEVER a 500"
        assert elapsed < 1.0
        assert body["loop_status"] == "handler_error"
        assert body["served_by"] == "fast_lane"

    def test_state_snapshot_accessor_is_the_handler_hook(self, lane, monkeypatch):
        mod, port = lane
        monkeypatch.setattr(
            mod,
            "_state_snapshot",
            lambda: {"status": "ok", "served_by": "fast_lane"},
        )
        code, body, _ = self._get(port)
        assert code == 200 and body["status"] == "ok"

    def test_unknown_path_404(self, lane):
        mod, port = lane
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=2)
            raised = None
        except urllib.error.HTTPError as exc:
            raised = exc
        assert raised is not None and raised.code == 404

    def test_dead_switch_env0_still_starts_thread(self, monkeypatch):
        # [wave-93.5] dead-switch regression: env=0 must NOT disable the lane.
        mod = _load_fast_health()
        monkeypatch.setenv("BROWSER_SERVICE_FAST_HEALTH", "0")
        monkeypatch.setenv("FAST_HEALTH_PORT", "0")
        handle = mod.start_fast_health(
            state_provider=_raw_healthy,
            heartbeat_reader=lambda: {"age_s": 0.0, "beat_count": 0},
        )
        assert handle is not None, (
            "the switch is gone — the lane always starts (thread + socket)"
        )
        thread, server = handle
        assert thread.is_alive()
        mod.stop_fast_health(handle)


class TestLifespanAndServerPins:
    def test_loop_heartbeat_task_exists_and_is_scheduled(self):
        src = _server_src()
        assert "async def _loop_heartbeat(" in src
        assert "asyncio.create_task(_loop_heartbeat())" in src
        assert "_LOOP_HEARTBEAT" in src and "_LOOP_BEAT_N" in src

    def test_fast_lane_thread_started_in_lifespan(self):
        src = _server_src()
        assert "_start_fast_health_lane()" in src
        assert "fast_lane=" in src, "boot line must stamp the lane port"

    def test_server_passes_provider_and_heartbeat_reader(self):
        src = _server_src()
        assert "state_provider=" in src and "heartbeat_reader=" in src, (
            "fast_health receives its state hook via start_fast_health kwargs "
            "— no hard import cycle"
        )

    def test_selfheal_stays_on_legacy_8001_health(self):
        assert 'DEFAULT_URL = "http://127.0.0.1:8001/health"' in _read(SELFHEAL_PATH), (
            "selfheal must keep canarying the MAIN lane — a fast-lane-only "
            "flap must never restart the container"
        )


class TestShipPins:
    def test_dockerfile_exposes_8004(self):
        m = re.search(r"^EXPOSE .*$", _read(DOCKERFILE_PATH), re.M)
        assert m, "EXPOSE line not found"
        assert "8004" in m.group(0).split()

    def test_compose_maps_8004(self):
        src = _read(COMPOSE_PATH)
        assert '"8004:8004"' in src, "browser_service ports must publish 8004"


def test_fast_lane_verdict_twin_matches_server_canonical():
    """[wave-93.3 D2 drift pin] fast_health owns a TWIN of server's pure
    _compute_health_status (forced by the no-server-import constraint). This
    pin exec's the CANONICAL server.py function and asserts both return
    IDENTICAL verdicts across every branch (dead / ok / degraded /
    degraded_persistent), so the lanes cannot silently diverge."""
    import re
    import typing
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    server_src = (repo / "browser_service" / "server.py").read_text()
    m = re.search(
        r"def _compute_health_status\(.*?(?=\n@app\.get|\n\n@|\ndef )",
        server_src,
        re.DOTALL,
    )
    assert m, "canonical _compute_health_status not found in server.py"
    ns = {"Optional": typing.Optional}
    exec(m.group(0), ns)  # noqa: S102 - trusted repo source
    canonical = ns["_compute_health_status"]

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wave933_fast_health_twin",
        repo / "browser_service" / "fast_health.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    base = dict(
        ready=True,
        scraper_cdp_alive=True,
        scraper_not_required=False,
        mcp_cdp_alive=True,
        mcp_process_alive=True,
        mcp_http_state="up",
        nav_state="ok",
        poison={},
        launch_recent={"ok": 2, "failed": 0},
        degraded_since=None,
        now=1000.0,
        persist_after_s=600.0,
    )
    NOW = 1000.0
    cases = [
        base,
        dict(base, ready=False),
        dict(base, mcp_process_alive=False),
        dict(base, mcp_cdp_alive=False),
        dict(base, scraper_cdp_alive=False, scraper_not_required=False),
        dict(base, mcp_http_state="down"),
        dict(base, poison={"poisoned_threads": 3}),
        dict(base, launch_recent={"ok": 0, "failed": 4}),
        dict(base, nav_state="degraded", degraded_since=NOW - 100.0),
        dict(base, nav_state="degraded", degraded_since=NOW - 700.0),
        dict(base, nav_state="degraded", degraded_since=None),
    ]
    for i, case in enumerate(cases):
        a = canonical(**case)
        b = mod._compute_health_status(**case)
        assert a == b, f"lane verdict drift on case {i}: canonical={a} twin={b}"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
