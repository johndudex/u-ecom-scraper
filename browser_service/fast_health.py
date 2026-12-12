"""[wave-93.3 D2] Fast /health lane — stdlib listener on its own OS thread.

Why: the main /health handler shares the uvicorn event loop with every
/scrape, /probe and /navigate dispatch. A wedged loop (alive, never
scheduling — the prod 11-24/25 outage shape) makes the main /health
UNREACHABLE exactly when the truth mattered most. This module answers
GET /health from a plain daemon thread: server.py hands it CACHED state via
``state_provider`` and stamps ``_LOOP_HEARTBEAT`` from the event loop every
second via ``heartbeat_reader`` — a wedged loop stops stamping, and this
lane degrades/dead while the main handler is still unreachable.

HARD CONSTRAINTS (pinned by tests/test_wave933_fast_health.py):
- STDLIB ONLY. No fastapi, no event-loop machinery, no executor dispatch —
  this module must stay importable in the django test image (fastapi
  absent) and on any bare thread.
- It must NOT import from the server module at import time (import cycle +
  fastapi); server.py injects its hooks at ``start_fast_health``.
- Own degraded-since cell ``_FAST_DEGRADED_SINCE`` — the main lane's cell in
  server.py is never read or written here (R14 #4). Lane divergence is
  accepted (plan disposition): the fast cell can latch degraded_persistent
  earlier than the main lane; django maps both to "degraded".
- Blanket handler failure is a 503 envelope with ``loop_status:
  "handler_error"`` — NEVER a bare 500.

Kill switch: ``BROWSER_SERVICE_FAST_HEALTH=0`` skips the thread entirely
(read once at start). Port: ``FAST_HEALTH_PORT`` (default 8004). Selfheal
stays on :8001 on purpose — a fast-lane-only flap never restarts the
container.
"""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 8004
# Mirror of server.py's _DEGRADED_PERSIST_AFTER_S (2 * NAV_WINDOW_S + 300) —
# used only when the provider omits it (standalone/test imports).
_DEFAULT_PERSIST_AFTER_S = 2 * 600.0 + 300.0

# [R14 #4 PIN] the fast lane's OWN latch cell. server.py's main cell is
# read-only territory for this module — never referenced here.
_FAST_DEGRADED_SINCE: list = [None]

# Hooks injected by server.py at start_fast_health. Module-level cells so
# tests can monkeypatch them (or bypass them entirely by monkeypatching
# _state_snapshot).
_STATE_PROVIDER = None
_HEARTBEAT_READER = None

# Severity ladder for the never-upgrade rule: the freshness override may only
# make a verdict WORSE-or-equal. An unknown status string is treated as
# maximally severe — left untouched.
_SEVERITY = {"ok": 0, "degraded": 1, "degraded_persistent": 2, "dead": 3}


def _freshness_thresholds(stale_s, dead_s) -> tuple[float, float]:
    """Call-time env read — flipping FAST_HEALTH_STALE_S/DEAD_S takes effect
    on the next request without a restart."""
    if stale_s is None:
        stale_s = float(os.environ.get("FAST_HEALTH_STALE_S", "10.0"))
    if dead_s is None:
        dead_s = float(os.environ.get("FAST_HEALTH_DEAD_S", "60.0"))
    return stale_s, dead_s


def _apply_loop_freshness(
    status: str, heartbeat_age_s: float, *, stale_s: float = None, dead_s: float = None
) -> str:
    """Pure freshness override: the event-loop heartbeat is the lane's
    "is the main loop still scheduling" clock.

    age <= stale_s  → unchanged (worst normal main-/health inline budget is
                      ~2s; 10s gives a documented 5x margin — ADV-2 note d).
    age <= dead_s   → at least "degraded" (loop is coughing).
    age >  dead_s   → "dead" (loop is gone; the main handler is presumed
                      unreachable — this lane is now the only witness).
    NEVER upgrades a worse status to a better one.
    """
    stale_s, dead_s = _freshness_thresholds(stale_s, dead_s)
    if heartbeat_age_s <= stale_s:
        return status
    floor = "degraded" if heartbeat_age_s <= dead_s else "dead"
    if _SEVERITY.get(status, _SEVERITY["dead"]) >= _SEVERITY[floor]:
        return status
    return floor


def _loop_status(
    heartbeat_age_s: float, *, stale_s: float = None, dead_s: float = None
) -> str:
    """Why the freshness layer spoke: ok / stale / dead (consumer-facing)."""
    stale_s, dead_s = _freshness_thresholds(stale_s, dead_s)
    if heartbeat_age_s <= stale_s:
        return "ok"
    if heartbeat_age_s <= dead_s:
        return "stale"
    return "dead"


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
    degraded_since,
    now: float,
    persist_after_s: float,
) -> dict:
    """Pure four-state computation.

    Kept semantics-IDENTICAL to server.py's canonical pure function (same
    kwarg contract) — the lanes diverge ONLY in their degraded-since cells.
    If you edit one arm here, edit the twin in server.py in the same commit.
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


def _state_snapshot() -> dict:
    """Build the response body from the injected provider's cached inputs.

    The provider (server.py's fast-lane pull) supplies the same cached
    snapshots the main /health handler reads. Tests stub this accessor, or
    pass stub providers into start_fast_health.
    """
    t0 = time.monotonic()
    provider = _STATE_PROVIDER
    raw = provider() if provider is not None else {}
    pool = raw.get("pool_health") or {}
    liveness = raw.get("liveness") or {}
    nav_recent = raw.get("nav_recent") or {}
    heartbeat = _HEARTBEAT_READER() if _HEARTBEAT_READER is not None else {}
    heartbeat_age = heartbeat.get("age_s")

    verdict = _compute_health_status(
        ready=bool(pool.get("ready")),
        scraper_cdp_alive=bool(liveness.get("scraper_cdp_alive")),
        scraper_not_required=bool(raw.get("scraper_not_required")),
        mcp_cdp_alive=bool(liveness.get("mcp_cdp_alive")),
        mcp_process_alive=bool(raw.get("mcp_process_alive")),
        mcp_http_state=str(raw.get("mcp_http_state") or "unknown"),
        nav_state=nav_recent.get("state", "no_data"),
        poison=raw.get("poison") or {},
        launch_recent=raw.get("launch_recent") or {},
        degraded_since=_FAST_DEGRADED_SINCE[0],
        now=time.time(),
        persist_after_s=float(raw.get("persist_after_s") or _DEFAULT_PERSIST_AFTER_S),
    )
    _FAST_DEGRADED_SINCE[0] = verdict["degraded_since"]
    status = verdict["status"]
    if heartbeat_age is None:
        loop_status = "unknown"  # no reader injected (standalone/test import)
    else:
        status = _apply_loop_freshness(status, heartbeat_age)
        loop_status = _loop_status(heartbeat_age)
    return {
        "status": status,
        "served_by": "fast_lane",
        "browsable": verdict["browsable"],
        "degraded_since": verdict["degraded_since"],
        # ── the 17 flat consumer keys (body-superset pin, R14 #6) ──
        "mcp_chrome_running": bool(pool.get("mcp_chrome_running")),
        "scraper_chrome_running": bool(pool.get("scraper_chrome_running")),
        "xvfb_running": bool(pool.get("xvfb_running")),
        "mcp_process_alive": bool(raw.get("mcp_process_alive")),
        "scraper_chrome_state": pool.get("scraper_chrome_state") or "unknown",
        "navigate_recent": nav_recent,
        "gauges": raw.get("gauges") or {},
        "mcp_cdp_port": pool.get("mcp_cdp_port"),
        "scraper_cdp_port": pool.get("scraper_cdp_port"),
        "mcp_cdp_latency_ms": liveness.get("mcp_cdp_latency_ms"),
        "scraper_cdp_latency_ms": liveness.get("scraper_cdp_latency_ms"),
        "mcp_cdp_alive": liveness.get("mcp_cdp_alive"),
        "scraper_cdp_alive": liveness.get("scraper_cdp_alive"),
        "proxy_datacenter": raw.get("proxy_datacenter") or "unknown",
        "proxy_residential": raw.get("proxy_residential") or "unknown",
        "uptime_seconds": raw.get("uptime_seconds"),
        # ── fast-lane extras ──
        "loop_status": loop_status,
        "loop_heartbeat_age_s": heartbeat_age,
        "loop_beat_count": heartbeat.get("beat_count"),
        "cloak": raw.get("cloak") or {},
        "fast_health_elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
    }


class _FastHealthHandler(BaseHTTPRequestHandler):
    # A client that connects and stalls must not hold a lane thread forever.
    timeout = 10

    def log_message(self, fmt, *args):  # access logs stay OFF (parity with uvicorn)
        return

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path != "/health":
            self._send_json(
                404, {"success": False, "error": "not found", "served_by": "fast_lane"}
            )
            return
        t0 = time.monotonic()
        try:
            body = _state_snapshot()
            body.setdefault("served_by", "fast_lane")
            body["fast_health_elapsed_ms"] = round(
                (time.monotonic() - t0) * 1000.0, 1
            )
            # Mirror of the main handler's mapping (:200 ok/degraded else 503).
            code = 200 if body.get("status") in ("ok", "degraded") else 503
        except Exception as exc:
            # Blanket envelope: a bug in the lane must be VISIBLE (503, honest
            # loop_status) — never a bare 500 that reads as "service down".
            body = {
                "status": "degraded_persistent",
                "loop_status": "handler_error",
                "served_by": "fast_lane",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
            code = 503
        self._send_json(code, body)

    def _send_json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_fast_health(*, state_provider=None, heartbeat_reader=None):
    """Start the lane. Returns (thread, server) or None on the kill switch.

    Bind failures raise — server.py wraps this call and logs loud. The kill
    switch is read ONCE here (flip requires a restart, matching every other
    BS kill switch's start-time semantics).
    """
    global _STATE_PROVIDER, _HEARTBEAT_READER
    if os.environ.get("BROWSER_SERVICE_FAST_HEALTH", "") == "0":
        return None
    port = int(os.environ.get("FAST_HEALTH_PORT", str(DEFAULT_PORT)))
    _STATE_PROVIDER = state_provider
    _HEARTBEAT_READER = heartbeat_reader
    server = ThreadingHTTPServer(("0.0.0.0", port), _FastHealthHandler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, name="fast-health-lane", daemon=True
    )
    thread.start()
    return thread, server


def stop_fast_health(handle) -> None:
    """Graceful lane shutdown (lifespan finally): stop accepting, then close."""
    if not handle:
        return
    _thread, server = handle
    server.shutdown()
    server.server_close()
