"""[browser-service selfheal] In-container liveness supervisor.

Why this exists (prod outage 2026-11-24/25, jobs 1948-1976): Railway
healthchecks are DEPLOY-GATES ONLY ("Railway does not monitor the healthcheck
endpoint after the deployment has gone live" — docs.railway.app). The
container's PID 1 is tini supervising uvicorn directly, so a uvicorn that
*exits* crashes the container and the platform restarts it — but an
alive-but-WEDGED uvicorn (hung event loop, dead socket: Connection refused
for 24h straight in prod) never exits, and nothing anywhere restarts it.

The supervisor converts "process alive but not serving" into a container
exit: it polls /health from inside; after the boot grace, K consecutive
connection-refused/timeout failures terminate the server and exit nonzero,
which the platform's restart-on-exit already handles. HTTP 503 from a
serving process is deliberately NOT fatal (the app reports degraded states
through /health bodies and has its own Chrome restart logic; killing the
container for them would flap).
"""

import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

# selfheal.py is stdlib-only, but browser_service/__init__ imports server →
# fastapi, absent in the django test image — load it BY PATH (W9 idiom,
# test_w9_lazy_scraper_chrome.py).
import importlib.util  # noqa: E402

import pytest  # noqa: E402

_SELFHEAL_PATH = os.path.join(ROOT, "browser_service", "selfheal.py")
_spec = importlib.util.spec_from_file_location("browser_service_selfheal", _SELFHEAL_PATH)
selfheal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(selfheal)

# ─── pure decision state machine ─────────────────────────────────────────────


class TestHealthGate:
    def test_arms_on_first_success(self):
        g = selfheal.HealthGate(fails_needed=3)
        assert g.observe(True) == "armed"
        assert g.armed

    def test_boot_failures_wait(self):
        g = selfheal.HealthGate(fails_needed=3)
        assert g.observe(False) == "wait"
        assert not g.armed

    def test_trips_after_needed_consecutive_failures(self):
        g = selfheal.HealthGate(fails_needed=3)
        g.observe(True)
        assert g.observe(False) == "wait"
        assert g.observe(False) == "wait"
        assert g.observe(False) == "trip"

    def test_intermittent_failure_resets_the_streak(self):
        g = selfheal.HealthGate(fails_needed=3)
        g.observe(True)
        g.observe(False)
        g.observe(False)
        assert g.observe(True) == "ok"  # streak reset
        assert g.observe(False) == "wait"
        assert g.observe(False) == "wait"
        assert g.observe(False) == "trip"


# ─── probe classification ────────────────────────────────────────────────────


class TestProbeClassification:
    def test_connection_refused_is_hard(self):
        ok, hard, detail = selfheal.probe("http://127.0.0.1:1/health", timeout=1)
        assert ok is False
        assert hard is True
        assert detail

    def test_http_200_is_ok(self):

        with patch.object(selfheal.urllib.request, "urlopen") as up:
            up.return_value.__enter__.return_value.status = 200
            up.return_value.__exit__.return_value = False
            ok, hard, _ = selfheal.probe("http://127.0.0.1:8001/health", timeout=1)
        assert ok is True and hard is False

    def test_http_503_is_soft_not_hard(self):
        import urllib.error

        err = urllib.error.HTTPError(
            "url", 503, "Service Unavailable", None, None  # type: ignore[arg-type]
        )
        with patch.object(
            selfheal.urllib.request, "urlopen", side_effect=err
        ):
            ok, hard, _ = selfheal.probe("http://127.0.0.1:8001/health", timeout=1)
        assert ok is False and hard is False


# ─── supervisor against a real child process ─────────────────────────────────


def _sleep_child():
    return [sys.executable, "-c", "import time; time.sleep(60)"]


class TestSupervise:
    def test_child_exit_code_propagates(self):
        rc = selfheal.supervise(
            [sys.executable, "-c", "raise SystemExit(7)"],
            probe=lambda url, timeout: (True, False, "ok"),
            sleep=lambda _s: None,
        )
        assert rc == 7

    def test_wedged_server_trips_and_terminates_child(self):
        # the prod incident shape: healthy at boot (arms the gate), THEN
        # wedges — probe refuses from the 2nd call on
        probes = {"n": 0}

        def _healthy_then_hard(url, timeout):
            probes["n"] += 1
            if probes["n"] == 1:
                return (True, False, "ok")
            return (False, True, "connection refused")

        rc = selfheal.supervise(
            _sleep_child(),
            probe=_healthy_then_hard,
            sleep=lambda _s: None,
        )
        assert rc == 1
        assert probes["n"] >= 4  # armed + fails_needed hard failures

    def test_boot_never_healthy_times_out_and_exits(self):
        rc = selfheal.supervise(
            _sleep_child(),
            probe=lambda url, timeout: (False, True, "refused"),
            sleep=lambda _s: None,
            boot_timeout_s=0.0,
        )
        assert rc == 1

    def test_healthy_child_is_never_killed(self):
        rc = selfheal.supervise(
            [sys.executable, "-c", "raise SystemExit(0)"],
            probe=lambda url, timeout: (True, False, "ok"),
            sleep=lambda _s: None,
        )
        assert rc == 0

    def test_soft_503s_do_not_trip_the_supervisor(self):
        # a serving process reporting 503 must outlive any number of soft
        # fails: the child exits 0 on its own after 2s; if soft fails tripped
        # the supervisor it would kill the child first and return 1 instead.
        rc = selfheal.supervise(
            [sys.executable, "-c", "import time; time.sleep(2); raise SystemExit(0)"],
            probe=lambda url, timeout: (False, False, "HTTP 503"),
            sleep=lambda _s: None,
        )
        assert rc == 0
    def test_kill_switch_execs_the_command_directly(self):
        recorded = {}

        def _fake_execvp(cmd, argv):
            recorded["cmd"] = cmd
            recorded["argv"] = argv
            raise SystemExit(99)

        with patch.object(selfheal.os, "execvp", side_effect=_fake_execvp):
            with patch.dict(os.environ, {"BROWSER_SERVICE_SELFHEAL": "0"}):
                with pytest.raises(SystemExit):
                    selfheal.supervise(["uvicorn", "x:app"])
        assert recorded["argv"][0] == "uvicorn"
