"""In-container liveness supervisor for the browser service.

Why this exists (prod outage 2026-11-24/25, jobs 1948-1976, 26 failed
PROBE-FAILED 0/15): Railway healthchecks are DEPLOY-GATES ONLY — "Railway
does not monitor the healthcheck endpoint after the deployment has gone
live" (docs.railway.app/guides/healthchecks). The container's PID 1 is tini
supervising uvicorn directly, so a uvicorn that EXITS crashes the container
and the platform restarts it — but an alive-but-WEDGED uvicorn (hung event
loop, dead socket — Connection refused for 24h straight in prod) never
exits, and nothing anywhere restarts it.

This supervisor converts "process alive but not serving" into a container
exit: it spawns the server as a child, polls /health from inside, and after
the boot grace terminates the server and exits nonzero. The platform's
existing restart-on-exit (Railway) / restart: unless-stopped (docker
compose) then brings the service back.

Deliberately NOT fatal: HTTP 503 from a serving process. /health returns
200 for ok AND degraded verdicts (server.py: status_code=200 if status in
("ok", "degraded") else 503); a serving process reporting 503 has its own
Chrome-restart recovery (browser_pool) and killing the container for it
would flap. 503s are logged and tolerated, and they never enter the
failure window below (soft ≠ hard).

Four trip layers (wave-96 A3) — every trip names its layer in the TRIP log
line and shares the same action (terminate the server, exit 1 → platform
restart):
1. **Consecutive /health hard streak** (SELFHEAL_FAILS) — the
   continuous-refusal wedge class (the Nov-24 refused-for-24h shape).
2. **Non-clearing hard-only window** (SELFHEAL_HEALTH_FAILS hard failures
   within SELFHEAL_HEALTH_WINDOW_S seconds; 0 disables the window) — the
   FLAPPING wedge class (the Dec outage shape: /health mostly answering,
   hard timeouts scattered). ok resets only the consecutive streak, NEVER
   the window; entries age out only by time; soft 503s never enter.
3. **Probe-lane canary** (POST /probe-single for the service's own loopback
   /health via the fingerprint_chrome_none rung; SELFHEAL_CANARY_FAILS
   consecutive hard fails; SELFHEAL_CANARY=0 disables) — probe-executor/
   rung death invisible to /health. Arm-on-first-success: a canary that
   never succeeds stays LOG-ONLY. Skip-guard: a beat with
   gauges.probe_queue > 0 skips the POST (a busy lane is not a dead lane)
   UNLESS the previous canary attempt also ended transport-failed
   (timeout/504) — the hang-streak bypass: a lane that cannot drain its own
   queue between beats is wedged, so the canary keeps counting to its trip.
4. **Hung-thread ceiling** (/proc/<child>/task >= SELFHEAL_MAX_THREADS for
   SELFHEAL_THREAD_SUSTAIN consecutive beats; 0 = log-only) —
   thread-exploding wedges ("abandon-kill signalled 0" class).

Honest limitation of layer 4: a wedge that CONSUMES its hung threads keeps
the /proc count at baseline — that shape is covered by layer 2 (its
/health flaps hard) or layer 3's hang-streak, NOT by this ceiling.

Kill switch: BROWSER_SERVICE_SELFHEAL=0 execs the command directly with no
supervision (previous behavior, byte-for-byte).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

log = logging.getLogger("browser_service.selfheal")

DEFAULT_INTERVAL_S = 30.0
DEFAULT_FAILS = 3
DEFAULT_BOOT_TIMEOUT_S = 600.0
DEFAULT_REQUEST_TIMEOUT_S = 10.0
DEFAULT_TERM_GRACE_S = 10.0
DEFAULT_URL = "http://127.0.0.1:8001/health"
# [E2E-T1 red finding] The canary cannot target /health: its body is ~1.9KB
# at idle, under the fingerprint rung's len(html) > 2000 content gate
# (probe.py:1813/:1985-1987) — every canary fetch fails "fingerprint fetch
# rejected (block=unknown)" and arm-on-first-success keeps layer 3 LOG-ONLY
# forever (live-caught on the primary, 2026-12-11). /openapi.json is 200 +
# ~11.8KB schema-deterministic and rides the SAME executor lane — live
# re-verified through the exact payload: success:true, sustained_fetches:5.
DEFAULT_CANARY_URL = "http://127.0.0.1:8001/openapi.json"

# wave-96 A3 knobs (plan §1 row A3 / §3.5)
DEFAULT_HEALTH_FAILS = 5
DEFAULT_HEALTH_WINDOW_S = 1800.0
DEFAULT_CANARY_FAILS = 10
DEFAULT_CANARY_TIMEOUT_S = 20.0
DEFAULT_MAX_THREADS = 150
DEFAULT_THREAD_SUSTAIN = 3
CANARY_METHOD = "fingerprint_chrome_none"

_AUTO = object()  # sentinel: build the canary from env inside supervise()


class HealthGate:
    """Pure decision state machine: arms on the first success, then trips
    when EITHER the consecutive hard-failure streak reaches
    ``fails_needed`` (reset on any ok) OR ``window_fails`` HARD failures
    accumulate inside ``window_s`` seconds (0 disables the window).

    Window semantics (BL4/BL5, wave-96 A3): ok resets ONLY the streak —
    never the window; entries age out ONLY by ``now - t >= window_s``;
    soft failures (``hard=False``) never enter the window. ``hard`` marks
    the wedged-server class (connection refused / read timeout).
    """

    def __init__(
        self,
        fails_needed: int,
        window_s: float = 0.0,
        window_fails: int | None = None,
    ):
        self.fails_needed = max(1, int(fails_needed))
        self.window_s = float(window_s)
        self.window_fails = (
            self.fails_needed if window_fails is None else max(1, int(window_fails))
        )
        self.armed = False
        self._streak = 0
        self._window: list[float] = []
        self.trip_reason = "consecutive streak"

    def observe(self, ok: bool) -> str:
        """Back-compat delegate: soft by construction (``hard=False``)."""
        return self.observe_at(ok, False, time.monotonic())

    def observe_at(self, ok: bool, hard: bool, now: float) -> str:
        if not self.armed:
            if not ok:
                return "wait"
            self.armed = True
            self._streak = 0
            return "armed"
        if ok:
            self._streak = 0
            return "ok"
        if hard and self.window_s > 0:
            self._window = [t for t in self._window if now - t < self.window_s]
            self._window.append(now)
            if len(self._window) >= self.window_fails:
                self.trip_reason = "windowed"
                return "trip"
        self._streak += 1
        if self._streak >= self.fails_needed:
            self.trip_reason = "consecutive streak"
            return "trip"
        return "wait"


def probe(url: str, timeout: float) -> tuple[bool, bool, str]:
    """One /health request → (ok, hard, detail).

    ``hard`` marks the wedged-server class (connection refused, timeout) —
    the only failures the supervisor kills for. HTTPError (a serving process
    answering non-200) is soft by design; see module docstring.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if status == 200:
                return (True, False, "ok")
            return (False, False, f"HTTP {status}")
    except urllib.error.HTTPError as e:
        return (False, False, f"HTTP {e.code}")
    except Exception as e:  # URLError wrappers: refused, timeout, DNS
        return (False, True, repr(e))


def health_json(url: str, timeout: float) -> dict | None:
    """GET the /health JSON document — the same body the beat probe reads —
    parsed; None on ANY failure. Consumed by the canary's skip-guard
    (``gauges.probe_queue``)."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _probe_queue(health: object) -> int:
    """``gauges.probe_queue`` out of the /health JSON (0 when absent)."""
    if not isinstance(health, dict):
        return 0
    gauges = health.get("gauges")
    if not isinstance(gauges, dict):
        return 0
    try:
        return int(gauges.get("probe_queue") or 0)
    except (TypeError, ValueError):
        return 0


def canary_payload(
    url: str = DEFAULT_CANARY_URL, timeout_s: float = DEFAULT_CANARY_TIMEOUT_S
) -> dict:
    """[BL1] The probe-lane canary request body: an INTERNAL page of the
    service itself (``/openapi.json`` — 200 + ~11.8KB schema-deterministic)
    fetched through its OWN ``fingerprint_chrome_none`` rung — internal
    only, no external site, no quota burn, deterministic target, and it
    PASSES the rung's len(html) > 2000 content gate that rejects the ~1.9KB
    /health body (see DEFAULT_CANARY_URL). (direct_http is DEAD on this
    payload, live-tested: the server clamps it to 15s where the
    sustain-budget arithmetic hard-fails a HEALTHY lane — never regress to
    it.)"""
    return {
        "url": url,
        "method": CANARY_METHOD,
        "timeout": int(timeout_s),
        "country": "none",
    }


def canary_attempt(
    endpoint: str, client_timeout_s: float, payload: dict | None = None
) -> str:
    """One POST /probe-single canary → outcome string.

    ok | hard | transport | backpressure (429 skip) | bad_request (other 4xx
    skip). The server-side deadline is payload+30s, so the client timeout is
    set ABOVE it (payload + 35) — the server's deadline binds, not ours.
    """
    body = json.dumps(payload if payload is not None else canary_payload()).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=client_timeout_s) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read().decode("utf-8", "replace")
            if status == 200:
                try:
                    data = json.loads(raw)
                except ValueError:
                    return "hard"
                return "ok" if data.get("success") is True else "hard"
            return "hard"
    except urllib.error.HTTPError as e:
        if e.code == 429:
            log.warning("selfheal: canary backpressure skip (HTTP 429)")
            return "backpressure"
        if 400 <= e.code < 500:
            log.error(
                "selfheal: canary contract error (HTTP %d) — skipping, log-only "
                "(a mis-configured canary must never restart-loop the container)",
                e.code,
            )
            return "bad_request"
        if e.code == 504:  # executor-deadline shape (server.py wait_for arm)
            return "transport"
        return "hard"
    except Exception as e:  # URLError wrappers: refused, timeout, DNS
        log.debug("selfheal: canary transport failure (%r)", e)
        return "transport"


class ProbeCanary:
    """Probe-lane canary state machine (pure, no I/O): arms on the FIRST
    successful POST, trips after ``fails_needed`` CONSECUTIVE hard failures,
    and tracks the consecutive transport-failure streak that drives the
    hang-streak bypass (a deep probe_queue may not skip-lock the canary once
    the lane has hung twice in a row — a healthy lane drains its queue
    between beats; a wedged lane cannot)."""

    def __init__(self, fails_needed: int = DEFAULT_CANARY_FAILS):
        self.fails_needed = max(1, int(fails_needed))
        self.armed = False
        self._streak = 0
        self.transport_streak = 0

    def observe(self, outcome: str) -> str:
        if outcome == "ok":
            self.armed = True
            self._streak = 0
            self.transport_streak = 0
            return "ok"
        if outcome in ("skip", "backpressure", "bad_request"):
            return "skip"  # counter untouched: neither incremented nor reset
        if not self.armed:
            return "wait"  # arm-on-first-success: pre-arm failures log-only
        if outcome == "transport":
            self.transport_streak += 1
        else:  # plain hard fail: not transport-dead evidence
            self.transport_streak = 0
        self._streak += 1
        if self._streak >= self.fails_needed:
            return "trip"
        return "wait"


def _thread_count(pid: int) -> int:
    """Threads of ``pid`` via /proc/<pid>/task; 0 when unreadable (child
    dead, permission denied) or on non-Linux (no /proc)."""
    try:
        return len(os.listdir(f"/proc/{int(pid)}/task"))
    except (FileNotFoundError, OSError, ValueError):
        return 0


def _terminate(child: subprocess.Popen, grace_s: float, sleep) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    for _ in range(max(1, int(grace_s))):
        if child.poll() is not None:
            return
        sleep(1.0)
    child.kill()
    child.wait()


def _build_canary() -> ProbeCanary | None:
    if os.getenv("SELFHEAL_CANARY", "1") == "0":
        return None
    return ProbeCanary(int(os.getenv("SELFHEAL_CANARY_FAILS", DEFAULT_CANARY_FAILS)))


def supervise(
    argv: list[str],
    *,
    probe=probe,
    sleep=time.sleep,
    boot_timeout_s: float | None = None,
    clock=time.monotonic,
    canary: ProbeCanary | None | object = _AUTO,
) -> int:
    """Run ``argv`` as a child under liveness supervision; return an exit
    code (never raises for child/supervisor outcomes). ``clock`` is injected
    so tests drive synthetic time (the window, streak timestamps and the
    boot deadline all read it); ``canary`` defaults to env-built (or None
    when SELFHEAL_CANARY=0) and may be injected for tests."""
    if os.getenv("BROWSER_SERVICE_SELFHEAL", "") == "0":
        # kill switch: previous behavior, byte-for-byte
        os.execvp(argv[0], argv)
        return 0  # unreachable; exec replaces the process

    interval_s = float(os.getenv("SELFHEAL_INTERVAL_S", DEFAULT_INTERVAL_S))
    fails_needed = int(os.getenv("SELFHEAL_FAILS", DEFAULT_FAILS))
    health_fails = int(os.getenv("SELFHEAL_HEALTH_FAILS", DEFAULT_HEALTH_FAILS))
    health_window_s = float(
        os.getenv("SELFHEAL_HEALTH_WINDOW_S", DEFAULT_HEALTH_WINDOW_S)
    )
    if boot_timeout_s is None:
        boot_timeout_s = float(
            os.getenv("SELFHEAL_BOOT_TIMEOUT_S", DEFAULT_BOOT_TIMEOUT_S)
        )
    request_timeout_s = float(
        os.getenv("SELFHEAL_REQUEST_TIMEOUT_S", DEFAULT_REQUEST_TIMEOUT_S)
    )
    term_grace_s = float(os.getenv("SELFHEAL_TERM_GRACE_S", DEFAULT_TERM_GRACE_S))
    url = os.getenv("SELFHEAL_URL", DEFAULT_URL)
    max_threads = int(os.getenv("SELFHEAL_MAX_THREADS", DEFAULT_MAX_THREADS))
    thread_sustain = int(os.getenv("SELFHEAL_THREAD_SUSTAIN", DEFAULT_THREAD_SUSTAIN))
    canary_fails = int(os.getenv("SELFHEAL_CANARY_FAILS", DEFAULT_CANARY_FAILS))
    canary_timeout_s = float(
        os.getenv("SELFHEAL_CANARY_TIMEOUT_S", DEFAULT_CANARY_TIMEOUT_S)
    )
    canary_url = os.getenv("SELFHEAL_CANARY_URL", DEFAULT_CANARY_URL)
    if canary is _AUTO:
        canary = _build_canary()

    log.info(
        "selfheal: supervising %r (interval=%ss fails=%s boot_timeout=%ss url=%s "
        "window=%ss/%d canary=%s fails=%s timeout=%ss threads<=%d x%d)",
        argv,
        interval_s,
        fails_needed,
        boot_timeout_s,
        url,
        health_window_s,
        health_fails,
        canary is not None,
        canary_fails,
        canary_timeout_s,
        max_threads,
        thread_sustain,
    )
    child = subprocess.Popen(argv)
    stopping = {"signal": None}

    def _forward(signum, _frame):
        stopping["signal"] = signum
        child.terminate()

    previous = {
        sig: signal.signal(sig, _forward) for sig in (signal.SIGTERM, signal.SIGINT)
    }

    def _trip(layer: str, why: str) -> int:
        log.error(
            "selfheal: TRIP[%s] %s — terminating server so the platform "
            "restart brings the service back",
            layer,
            why,
        )
        _terminate(child, term_grace_s, sleep)
        return 1

    try:
        # boot grace: wait for the FIRST healthy response before arming
        boot_started = clock()
        gate = HealthGate(
            fails_needed, window_s=health_window_s, window_fails=health_fails
        )
        canary_endpoint = url.rsplit("/", 1)[0] + "/probe-single"
        canary_client_timeout_s = canary_timeout_s + 35.0
        canary_warned = False
        thread_streak = 0
        while True:
            if stopping["signal"] is not None:
                _terminate(child, term_grace_s, sleep)
                return 128 + stopping["signal"]
            if child.poll() is not None:
                rc = child.returncode
                return rc if rc is not None else 1
            now = clock()
            ok, hard, detail = probe(url, request_timeout_s)
            threads = _thread_count(child.pid)
            if not gate.armed:
                if not ok:
                    if now - boot_started >= boot_timeout_s:
                        log.error(
                            "selfheal: boot grace %.0fs exhausted without a healthy "
                            "/health (%s) — restarting container",
                            boot_timeout_s,
                            detail,
                        )
                        _terminate(child, term_grace_s, sleep)
                        return 1
                    log.warning("selfheal: boot wait (%s)", detail)
                    sleep(interval_s)
                    continue
                verdict = gate.observe_at(ok, hard, now)
                log.info("selfheal: armed (%s, threads=%d)", verdict, threads)
            else:
                verdict = gate.observe_at(ok, hard, now)
                if verdict == "trip":
                    if gate.trip_reason == "windowed":
                        return _trip(
                            "windowed",
                            f"/health hard failures {len(gate._window)} within the "
                            f"{gate.window_s:.0f}s window ({detail} — the flapping-"
                            "wedge class; ok resets only the streak)",
                        )
                    return _trip(
                        "consecutive streak",
                        f"/health failed {fails_needed} consecutive times "
                        f"({detail} — the wedged-server class)",
                    )
                if ok:
                    log.info("selfheal: beat ok (threads=%d)", threads)
                else:
                    log.warning(
                        "selfheal: unhealthy but tolerated (streak %d/%d, %s, threads=%d)",
                        gate._streak,
                        fails_needed,
                        detail,
                        threads,
                    )
                # layer 4: hung-thread ceiling (0 disables → log-only)
                if max_threads and threads >= max_threads:
                    thread_streak += 1
                else:
                    thread_streak = 0
                if thread_streak >= max(1, thread_sustain):
                    return _trip(
                        "thread ceiling",
                        f"{threads} threads >= ceiling {max_threads} for "
                        f"{thread_streak} consecutive beats",
                    )
            # layer 3: probe-lane canary (per beat, once the loop is live)
            if canary is not None:
                if (
                    not canary.armed
                    and not canary_warned
                    and now - boot_started >= boot_timeout_s
                ):
                    canary_warned = True
                    log.warning(
                        "selfheal: canary never armed within the %.0fs boot grace "
                        "— staying LOG-ONLY (persistent probe-lane failure); the "
                        "/health streak and window layers still guard the wedge",
                        boot_timeout_s,
                    )
                health = health_json(url, request_timeout_s)
                queue = _probe_queue(health)
                if queue > 0 and canary.transport_streak < 1:
                    # C9 skip-guard: a busy lane is not a dead lane
                    log.info(
                        "selfheal: canary skipped (probe_queue=%d transport_streak=%d)",
                        queue,
                        canary.transport_streak,
                    )
                    canary_verdict = canary.observe("skip")
                else:
                    outcome = canary_attempt(
                        canary_endpoint,
                        canary_client_timeout_s,
                        payload=canary_payload(canary_url, int(canary_timeout_s)),
                    )
                    canary_verdict = canary.observe(outcome)
                    if not canary.armed:
                        log.debug("selfheal: canary %s (pre-arm, log-only)", outcome)
                if canary_verdict == "trip":
                    if queue > 0:
                        return _trip(
                            "canary hang-streak",
                            f"probe-lane canary failed {canary.fails_needed} "
                            "consecutive times through the hang-streak bypass "
                            f"(probe_queue={queue})",
                        )
                    return _trip(
                        "canary",
                        f"probe-lane canary failed {canary.fails_needed} "
                        "consecutive times",
                    )
            sleep(interval_s)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if child.poll() is None:
            _terminate(child, term_grace_s, sleep)


def main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        log.error(
            "selfheal: no command to supervise (usage: python -m browser_service.selfheal -- CMD ARGS...)"
        )
        return 2
    return supervise(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
