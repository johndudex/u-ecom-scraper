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
the boot grace terminates the server and exits nonzero on K consecutive
HARD failures (connection refused / read timeout — the wedged class). The
platform's existing restart-on-exit (Railway) / restart: unless-stopped
(docker compose) then brings the service back.

Deliberately NOT fatal: HTTP 503 from a serving process. /health returns
200 for ok AND degraded verdicts (server.py: status_code=200 if status in
("ok", "degraded") else 503); a serving process reporting 503 has its own
Chrome-restart recovery (browser_pool) and killing the container for it
would flap. 503s are logged and tolerated.

Kill switch: BROWSER_SERVICE_SELFHEAL=0 execs the command directly with no
supervision (previous behavior, byte-for-byte).
"""

from __future__ import annotations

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


class HealthGate:
    """Pure decision state machine: arms on the first success, trips after
    ``fails_needed`` consecutive hard failures, resets on any success."""

    def __init__(self, fails_needed: int):
        self.fails_needed = max(1, int(fails_needed))
        self.armed = False
        self._streak = 0

    def observe(self, ok: bool) -> str:
        if not self.armed:
            if not ok:
                return "wait"
            self.armed = True
            self._streak = 0
            return "armed"
        if ok:
            self._streak = 0
            return "ok"
        self._streak += 1
        if self._streak >= self.fails_needed:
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


def supervise(
    argv: list[str],
    *,
    probe=probe,
    sleep=time.sleep,
    boot_timeout_s: float | None = None,
) -> int:
    """Run ``argv`` as a child under liveness supervision; return an exit
    code (never raises for child/supervisor outcomes)."""
    if os.getenv("BROWSER_SERVICE_SELFHEAL", "") == "0":
        # kill switch: previous behavior, byte-for-byte
        os.execvp(argv[0], argv)
        return 0  # unreachable; exec replaces the process

    interval_s = float(os.getenv("SELFHEAL_INTERVAL_S", DEFAULT_INTERVAL_S))
    fails_needed = int(os.getenv("SELFHEAL_FAILS", DEFAULT_FAILS))
    if boot_timeout_s is None:
        boot_timeout_s = float(os.getenv("SELFHEAL_BOOT_TIMEOUT_S", DEFAULT_BOOT_TIMEOUT_S))
    request_timeout_s = float(os.getenv("SELFHEAL_REQUEST_TIMEOUT_S", DEFAULT_REQUEST_TIMEOUT_S))
    term_grace_s = float(os.getenv("SELFHEAL_TERM_GRACE_S", DEFAULT_TERM_GRACE_S))
    url = os.getenv("SELFHEAL_URL", DEFAULT_URL)

    log.info(
        "selfheal: supervising %r (interval=%ss fails=%s boot_timeout=%ss url=%s)",
        argv, interval_s, fails_needed, boot_timeout_s, url,
    )
    child = subprocess.Popen(argv)
    stopping = {"signal": None}

    def _forward(signum, _frame):
        stopping["signal"] = signum
        child.terminate()

    previous = {
        sig: signal.signal(sig, _forward)
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        # boot grace: wait for the FIRST healthy response before arming
        boot_started = time.monotonic()
        gate = HealthGate(fails_needed)
        while True:
            if stopping["signal"] is not None:
                _terminate(child, term_grace_s, sleep)
                return 128 + stopping["signal"]
            if child.poll() is not None:
                rc = child.returncode
                return rc if rc is not None else 1
            ok, _hard, detail = probe(url, request_timeout_s)
            if not gate.armed:
                if not ok:
                    if time.monotonic() - boot_started >= boot_timeout_s:
                        log.error(
                            "selfheal: boot grace %.0fs exhausted without a healthy "
                            "/health (%s) — restarting container",
                            boot_timeout_s, detail,
                        )
                        _terminate(child, term_grace_s, sleep)
                        return 1
                    log.warning("selfheal: boot wait (%s)", detail)
                    sleep(interval_s)
                    continue
                verdict = gate.observe(True)
                log.info("selfheal: armed (%s)", verdict)
            else:
                verdict = gate.observe(ok)
                if verdict == "trip":
                    log.error(
                        "selfheal: /health failed %d consecutive times (%s — the "
                        "wedged-server class) — terminating server so the platform "
                        "restart brings the service back",
                        fails_needed, detail,
                    )
                    _terminate(child, term_grace_s, sleep)
                    return 1
                if not ok:
                    log.warning(
                        "selfheal: unhealthy but tolerated (streak %d/%d, %s)",
                        gate._streak, fails_needed, detail,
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
        log.error("selfheal: no command to supervise (usage: python -m browser_service.selfheal -- CMD ARGS...)")
        return 2
    return supervise(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
