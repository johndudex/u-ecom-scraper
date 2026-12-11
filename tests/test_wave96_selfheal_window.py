"""[wave-96 A3] Selfheal: non-clearing hard-only window + fingerprint canary
(+ hang-streak bypass) + hung-thread ceiling.

Spec: docs/plans/wave96-stability-package-plan.md REV 2 §3.5 / §4 (A3 list).

RED-first discipline: every test marked RED below failed before the
implementation existed (missing ctor kwargs / functions / knobs = the failure
itself). Tests marked GREEN-pin pass before AND after — they pin behavior
that must not regress while the new layers land.

selfheal.py is stdlib-only, but browser_service/__init__ imports server →
fastapi, absent in the django test image — load it BY PATH (the
test_browser_service_selfheal.py:40-43 W9 idiom).
"""

import json
import os
import sys
import urllib.error
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import importlib.util  # noqa: E402

_SELFHEAL_PATH = os.path.join(ROOT, "browser_service", "selfheal.py")
_spec = importlib.util.spec_from_file_location(
    "browser_service_selfheal_w96", _SELFHEAL_PATH
)
selfheal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(selfheal)

HEALTH_URL = "http://127.0.0.1:8001/health"
# [E2E-T1 red finding, 2026-12-11] /health is NOT a viable canary target:
# its body is ~1.9KB at idle, UNDER the fingerprint rung's
# len(html) > 2000 content gate (probe.py:1813/:1985-1987) — every canary
# fetch returns success:false "fingerprint fetch rejected (block=unknown)"
# and the arm-on-first-success discipline keeps layer 3 LOG-ONLY forever
# (live-caught on the primary: "canary never armed within the 600s boot
# grace"). /openapi.json is 200 + ~11.8KB schema-deterministic — live
# re-verified through the exact payload: success:true, sustained_fetches:5.
CANARY_URL = "http://127.0.0.1:8001/openapi.json"
PROBE_SINGLE = "http://127.0.0.1:8001/probe-single"


def _sleep_child(seconds: int = 60):
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


class _JsonResp:
    """Minimal urlopen() response: a JSON body over a context manager."""

    def __init__(self, obj, status=200):
        self.status = status
        self._body = json.dumps(obj).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code, phrase):
    return urllib.error.HTTPError("url", code, phrase, None, None)  # type: ignore[arg-type]


# ─── §3.5a HealthGate windowed trip ──────────────────────────────────────────


class TestHealthGateWindow:
    def test_window_counts_hard_only_within_window(self):
        # RED (BL4+BL5): 5 hard fails spaced 400s apart, EACH followed by an
        # ok — the streak must never trip (ok resets it), but the window
        # accumulates and trips on the 5th hard entry. ok must NOT clear the
        # window (entries age out ONLY by now - t >= window_s).
        g = selfheal.HealthGate(fails_needed=3, window_s=1800, window_fails=5)
        assert g.observe_at(True, False, 0.0) == "armed"
        t = 400.0
        for _ in range(4):
            assert g.observe_at(False, True, t) == "wait"  # streak 1 of 3
            assert g.observe_at(True, False, t + 1.0) == "ok"  # resets streak
            assert g._window, "ok must not clear the window"
            t += 400.0
        assert g.observe_at(False, True, t) == "trip"  # 5th hard entry
        assert g.trip_reason == "windowed"

    def test_soft_503s_never_enter_the_window(self):
        # RED (BL5): soft failures (HTTP 503 / degraded) increment the
        # consecutive streak (today's armed-path behavior, preserved) but
        # must NEVER enter the window — the window is hard-only.
        g = selfheal.HealthGate(fails_needed=10, window_s=1800, window_fails=5)
        g.observe_at(True, False, 0.0)
        for i in range(1, 6):
            assert g.observe_at(False, False, 100.0 * i) == "wait"
        assert g._window == []
        assert g._streak == 5  # streak still counts, as today

    def test_window_disabled_at_zero(self):
        # RED (C4): window_s=0 disables the window path entirely — hard
        # entries never accumulate into a windowed trip; the consecutive
        # path still works.
        g = selfheal.HealthGate(fails_needed=10, window_s=0, window_fails=5)
        g.observe_at(True, False, 0.0)
        for i in range(1, 6):
            assert g.observe_at(False, True, 100.0 * i) == "wait"  # no M=5 trip
        assert g._window == []
        g2 = selfheal.HealthGate(fails_needed=3, window_s=0, window_fails=5)
        g2.observe_at(True, False, 0.0)
        assert g2.observe_at(False, True, 1.0) == "wait"
        assert g2.observe_at(False, True, 2.0) == "wait"
        assert g2.observe_at(False, True, 3.0) == "trip"
        assert g2.trip_reason == "consecutive streak"

    def test_windowed_trip_vs_consecutive_equivalence(self):
        # RED: both mechanisms trip; with default-shaped knobs 3 CONSECUTIVE
        # hard fails trip FIRST (the streak wins the race it should win),
        # and with a deeper fails_needed 5 consecutive hard fails trip via
        # the window alone.
        g = selfheal.HealthGate(fails_needed=3, window_s=1800, window_fails=5)
        g.observe_at(True, False, 0.0)
        assert g.observe_at(False, True, 100.0) == "wait"
        assert g.observe_at(False, True, 200.0) == "wait"
        assert g.observe_at(False, True, 300.0) == "trip"
        assert g.trip_reason == "consecutive streak"

        g2 = selfheal.HealthGate(fails_needed=10, window_s=1800, window_fails=5)
        g2.observe_at(True, False, 0.0)
        for i in range(1, 5):
            assert g2.observe_at(False, True, 100.0 * i) == "wait"
        assert g2.observe_at(False, True, 500.0) == "trip"
        assert g2.trip_reason == "windowed"

    def test_observe_delegates_with_clock(self):
        # GREEN-pin (R2-C6): observe() still arms/resets exactly as today —
        # it passed BEFORE the window existed and must keep passing.
        g = selfheal.HealthGate(fails_needed=3)
        assert g.observe(True) == "armed"
        assert g.observe(False) == "wait"
        assert g.observe(True) == "ok"
        assert g.observe(False) == "wait"


# ─── §3.5c hung-thread ceiling: the reader ───────────────────────────────────


class TestThreadCount:
    def test_thread_count_reader(self):
        # RED: /proc/<pid>/task reader; unreadable/dead/non-Linux → 0.
        assert selfheal._thread_count(os.getpid()) >= 1
        assert selfheal._thread_count(10**9) == 0


# ─── §3.5b probe-lane canary ─────────────────────────────────────────────────


class TestCanaryPayloadAndClassification:
    def test_canary_payload_is_fingerprint_chrome_none(self):
        # RED (BL1): pin the payload against a regression to the dead
        # direct_http method (live-tested DOA: sustain budget hard-fails a
        # HEALTHY lane, so the canary would never arm).
        # RED-2 (E2E-T1): pin the target to /openapi.json — /health's ~1.9KB
        # body fails the rung's >2000B content gate, so the canary could
        # never arm on a healthy idle service (see CANARY_URL note).
        assert selfheal.canary_payload() == {
            "url": CANARY_URL,
            "method": "fingerprint_chrome_none",
            "timeout": 20,
            "country": "none",
        }

    def test_canary_classification(self):
        # RED (BL1, complete 4xx-inclusive classification):
        # 200+success:true → ok; 504/transport/timeout/refused → transport;
        # 500 / success:false → hard; 429 → skip (uncounted); other 4xx →
        # skip (canary payload/contract bug degrades to log-only).
        cases = [
            (
                dict(
                    return_value=_JsonResp(
                        {"success": True, "status_code": 200, "sustained_fetches": 5}
                    )
                ),
                "ok",
            ),
            (dict(return_value=_JsonResp({"success": False, "error": "boom"})), "hard"),
            (dict(side_effect=_http_error(504, "Gateway Timeout")), "transport"),
            (dict(side_effect=_http_error(500, "Internal Server Error")), "hard"),
            (
                dict(side_effect=urllib.error.URLError(TimeoutError("read timed out"))),
                "transport",
            ),
            (dict(side_effect=ConnectionRefusedError()), "transport"),
            (dict(side_effect=_http_error(429, "Too Many Requests")), "backpressure"),
            (dict(side_effect=_http_error(400, "Bad Request")), "bad_request"),
            (dict(side_effect=_http_error(404, "Not Found")), "bad_request"),
        ]
        for kwargs, expected in cases:
            with patch.object(selfheal.urllib.request, "urlopen", **kwargs):
                assert selfheal.canary_attempt(PROBE_SINGLE, 55.0) == expected, kwargs

        # skips never move the counter (neither increment nor reset)
        c = selfheal.ProbeCanary(fails_needed=3)
        c.armed = True
        assert c.observe("backpressure") == "skip"
        assert c.observe("bad_request") == "skip"
        assert c._streak == 0
        assert c.observe("hard") == "wait"  # plain hard DOES count
        assert c._streak == 1

    def test_canary_skip_guard_on_probe_queue(self):
        # RED (C9): when the /health JSON shows gauges.probe_queue > 0 the
        # canary POST is never issued and the counter is untouched — but the
        # /health JSON itself must still be read (it IS the guard's input).
        calls = []

        def _urlopen(req, timeout=None):
            calls.append(getattr(req, "method", "GET"))
            return _JsonResp({"status": "ok", "gauges": {"probe_queue": 1}})

        with patch.object(selfheal.urllib.request, "urlopen", side_effect=_urlopen):
            rc = selfheal.supervise(
                _sleep_child(2),
                probe=lambda url, timeout: (True, False, "ok"),
                sleep=lambda _s: None,
            )
        assert rc == 0
        assert "POST" not in calls
        assert calls, "the skip-guard must read the /health JSON"

    def test_canary_hang_streak_bypasses_queue_guard(self, caplog):
        # RED (R2-B1): beat 1 POSTs (queue empty) and succeeds (arms); beat 2
        # POSTs and 504s (count 1) — from then on the abandoned items pin
        # gauges.probe_queue at 1, but the consecutive transport-failure
        # streak bypasses the skip-guard, the canary keeps COUNTING, and
        # trips (naming the hang-streak layer).
        st = {"posts": 0, "failed": 0}

        def _urlopen(req, timeout=None):
            if getattr(req, "method", "GET") == "POST":
                st["posts"] += 1
                if st["posts"] == 1:
                    return _JsonResp({"success": True, "status_code": 200})
                st["failed"] += 1
                raise _http_error(504, "Gateway Timeout")
            # GET /health: the queue leaks (pins at 1) only after a 504
            return _JsonResp(
                {"status": "ok", "gauges": {"probe_queue": 1 if st["failed"] else 0}}
            )

        with patch.dict(os.environ, {"SELFHEAL_CANARY_FAILS": "3"}):
            with patch.object(selfheal.urllib.request, "urlopen", side_effect=_urlopen):
                rc = selfheal.supervise(
                    _sleep_child(2),
                    probe=lambda url, timeout: (True, False, "ok"),
                    sleep=lambda _s: None,
                )
        assert rc == 1
        assert "hang-streak" in caplog.text

    def test_canary_requires_arm_success(self, caplog):
        # RED (BL1 arm-on-first-success): a canary that never succeeds stays
        # LOG-ONLY (persistent-failure warning) — the supervisor must NOT
        # restart a healthy-/health child over a lane the canary never proved.
        class _NeverArms:
            armed = False
            transport_streak = 0
            fails_needed = 10

            def __init__(self):
                self.outcomes = []

            def observe(self, outcome):
                self.outcomes.append(outcome)
                return "wait"

        canary = _NeverArms()
        with patch.object(
            selfheal.urllib.request,
            "urlopen",
            return_value=_JsonResp({"status": "ok", "gauges": {"probe_queue": 0}}),
        ):
            rc = selfheal.supervise(
                _sleep_child(2),
                probe=lambda url, timeout: (True, False, "ok"),
                sleep=lambda _s: None,
                boot_timeout_s=0.0,
                canary=canary,
            )
        assert rc == 0  # the child's own exit — NOT a supervisor restart
        assert "never armed" in caplog.text
        assert canary.outcomes, "the canary beat ran"


# ─── §3.5a/c supervise-level wiring ──────────────────────────────────────────


class TestSuperviseA3Layers:
    def test_supervise_windowed_trip_restarts(self, caplog):
        # RED (the green-tests-red-world pin, R2-C1): supervise MUST feed the
        # probe's real `hard` flag into the window (observe_at(ok, _hard,
        # clock())) — if it kept the legacy observe(ok) delegate, hard=False
        # by construction would leave the window empty forever and this
        # supervise-level test goes red while every direct-observe_at unit
        # test stays green. Refuse/200 alternating after arm: the streak
        # never reaches 2, only the non-clearing window can trip.
        t = {"v": 0.0}

        def clock():
            t["v"] += 200.0  # 200 per clock call → hard fails 400s apart
            return t["v"]

        probes = {"n": 0}

        def _probe(url, timeout):
            probes["n"] += 1
            if probes["n"] == 1:
                return (True, False, "ok")  # arms the gate
            if probes["n"] % 2 == 0:
                return (False, True, "connection refused")  # hard
            return (True, False, "ok")

        rc = selfheal.supervise(
            _sleep_child(),
            probe=_probe,
            sleep=lambda _s: None,
            clock=clock,
            canary=None,
        )
        assert rc == 1
        assert "windowed" in caplog.text
        assert probes["n"] >= 10  # 5 hard entries alternating with oks

    def test_supervise_thread_ceiling(self, caplog):
        # RED (§3.5c): threads over the ceiling for SELFHEAL_THREAD_SUSTAIN
        # consecutive beats → the existing trip path (terminate + rc 1).
        with patch.dict(os.environ, {"SELFHEAL_THREAD_SUSTAIN": "3"}):
            with patch.object(selfheal, "_thread_count", return_value=999):
                rc = selfheal.supervise(
                    _sleep_child(),
                    probe=lambda url, timeout: (True, False, "ok"),
                    sleep=lambda _s: None,
                    canary=None,
                )
        assert rc == 1
        assert "thread ceiling" in caplog.text

    def test_thread_ceiling_zero_disables(self):
        # RED (§3.5c): SELFHEAL_MAX_THREADS=0 = log-only — the child outlives.
        with patch.dict(os.environ, {"SELFHEAL_MAX_THREADS": "0"}):
            with patch.object(selfheal, "_thread_count", return_value=999):
                rc = selfheal.supervise(
                    _sleep_child(2),
                    probe=lambda url, timeout: (True, False, "ok"),
                    sleep=lambda _s: None,
                    canary=None,
                )
        assert rc == 0

    def test_kill_switch_canary_disabled_never_posts(self):
        # GREEN-pin (today there is no canary at all, so nothing POSTs — this
        # pins that the SELFHEAL_CANARY=0 switch, once built, keeps the
        # canary fully inert even on a permanently healthy /health lane).
        calls = []

        def _recorder(req, timeout=None):
            calls.append(getattr(req, "method", "GET"))
            raise AssertionError("no HTTP expected with SELFHEAL_CANARY=0")

        with patch.dict(os.environ, {"SELFHEAL_CANARY": "0"}):
            with patch.object(
                selfheal.urllib.request, "urlopen", side_effect=_recorder
            ):
                rc = selfheal.supervise(
                    _sleep_child(2),
                    probe=lambda url, timeout: (True, False, "ok"),
                    sleep=lambda _s: None,
                )
        assert rc == 0
        assert calls == []

    def test_knob_defaults(self):
        # RED (§1 row A3 knob list): defaults are the plan's numbers.
        assert selfheal.DEFAULT_HEALTH_FAILS == 5
        assert selfheal.DEFAULT_HEALTH_WINDOW_S == 1800
        assert selfheal.DEFAULT_CANARY_FAILS == 10
        assert selfheal.DEFAULT_CANARY_TIMEOUT_S == 20
        assert selfheal.DEFAULT_MAX_THREADS == 150
        assert selfheal.DEFAULT_THREAD_SUSTAIN == 3
