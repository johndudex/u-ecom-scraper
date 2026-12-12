"""[wave-93.3 D2] django health consumers move to the fast lane.

browser_service serves a READ-ONLY ``/health`` mirror on a fast lane
(:8004, ``browser_service/fast_health.py`` — the parallel browser_service
item) so the django dashboard poll and the celery pre-flight gates stop
queueing behind the main event loop on :8001. This file pins the django
consumer side of that lane:

- settings: ``BROWSER_SERVICE_HEALTH_URL`` exists and defaults FALSY — the
  URL is DERIVED (BROWSER_SERVICE_URL with the port swapped to 8004); the
  explicit setting is an ops-rollback/deploy-pinning override only. There
  is deliberately NO underscore-hostname default (Railway private DNS is
  hyphenated — an underscore default would DNS-fail).
- ``_check_browser_service``: ONE GET at the derived fast URL
  (``timeout=5``), the four-state body mapping intact (ok→up,
  degraded/degraded_persistent→degraded, dead→down), 503→down with the
  code in the detail, exception→down with the httpx "timed out"
  vocabulary, and the fast lane's ``loop_status`` surfaced in components.
- ``browser_service_healthy`` / ``browser_service_strict_ok``: same
  derived fast URL, with a DEPLOY-WINDOW fallback — ``httpx.ConnectError``
  (listener ABSENT, e.g. old browser_service image mid-deploy) on the fast
  lane falls back to ONE legacy ``{BROWSER_SERVICE_URL}/health`` GET;
  refused on both is a definitive False. A timeout NEVER falls back (the
  legacy lane shares the same loop — polling it again cannot rescue a
  wedge; the old definitive-False behavior stands).

Keep-green context: tests/test_w6_w7_health_truth.py pins three components
keys verbatim; tests/test_wave33_tier_a.py pins the body-status mapping
source and exec's the two gate functions; tests/test_wave96_claim_preflight
drives the real gate at claim time.
"""

from __future__ import annotations

import urllib.parse
from unittest.mock import patch

import httpx
import pytest
import scraper.views as views
from agents.tools import browser_http as bh
from django.conf import settings
from django.test import TestCase, override_settings

FAST_LANE_PORT = 8004


class _Resp:
    """Minimal httpx.Response stand-in for the consumers' single GET."""

    def __init__(self, status_code: int, body: dict | None = None):
        self.status_code = status_code
        self._body = body if body is not None else {}

    def json(self):
        return self._body


def _swap_port(url: str, port: int) -> str:
    """Test-local expectation of the port swap — deliberately independent
    of the code under test, so a drift on EITHER side fails the asserts."""
    parts = urllib.parse.urlsplit(url)
    userinfo, sep, hostport = parts.netloc.rpartition("@")
    host = hostport.split(":", 1)[0]
    return urllib.parse.urlunsplit(
        parts._replace(netloc=f"{userinfo}{sep}{host}:{port}")
    )


def _base_url() -> str:
    return getattr(settings, "BROWSER_SERVICE_URL", "") or "http://browser_service:8001"


def _expected_fast_url() -> str:
    return _swap_port(f"{_base_url()}/health", FAST_LANE_PORT)


def _legacy_url() -> str:
    return f"{_base_url()}/health"


def _fast_body(status: str = "ok", **extra) -> dict:
    """A fast-lane body: the 17-key superset collapsed to the keys the
    dashboard reads, plus the loop heartbeat verdict."""
    body = {
        "status": status,
        "mcp_chrome_running": True,
        "scraper_chrome_running": True,
        "xvfb_running": True,
        "mcp_process_alive": True,
        "scraper_chrome_state": "idle",
        "navigate_recent": {"ok": 3, "fail": 0},
        "gauges": {"memory": 123456},
        "loop_status": "ok",
        "browsable": True,
    }
    body.update(extra)
    return body


class TestFastLaneSetting(TestCase):
    def test_setting_exists_and_defaults_falsy(self):
        """The DERIVATION is the primary path — the setting exists purely as
        an ops override, so the default MUST be falsy (no unsafe underscore
        hostname default: it would DNS-fail on Railway)."""
        self.assertTrue(hasattr(settings, "BROWSER_SERVICE_HEALTH_URL"))
        self.assertFalse(settings.BROWSER_SERVICE_HEALTH_URL)


class TestDashboardFastLane(TestCase):
    """``_check_browser_service`` — one GET at the fast lane, mapping
    intact, ``loop_status`` surfaced."""

    def _check_with(self, resp=None, exc=None):
        with patch.object(views.httpx, "get", side_effect=exc) as get:
            if exc is not None:
                result = views._check_browser_service()
            else:
                get.return_value = resp
                result = views._check_browser_service()
        return result, get

    def test_probes_derived_fast_url(self):
        result, get = self._check_with(_Resp(200, _fast_body()))
        get.assert_called_once_with(_expected_fast_url(), timeout=5)
        self.assertEqual(result["status"], "up")

    def test_explicit_override_wins_over_derivation(self):
        """Ops rollback: pin the setting → the check probes IT verbatim
        (kill switch back to the legacy :8001 lane, no code change)."""
        pinned = "http://browser-health-pin.example:9999/health"
        with override_settings(BROWSER_SERVICE_HEALTH_URL=pinned):
            with patch.object(
                views.httpx, "get", return_value=_Resp(200, _fast_body())
            ) as get:
                views._check_browser_service()
        get.assert_called_once_with(pinned, timeout=5)

    def test_ok_body_maps_up(self):
        result, _ = self._check_with(_Resp(200, _fast_body("ok")))
        self.assertEqual(result["status"], "up")
        self.assertIn("ok", result["detail"])

    def test_degraded_maps_degraded(self):
        result, _ = self._check_with(_Resp(200, _fast_body("degraded")))
        self.assertEqual(result["status"], "degraded")
        self.assertIn("degraded", result["detail"])

    def test_degraded_persistent_maps_degraded(self):
        result, _ = self._check_with(_Resp(200, _fast_body("degraded_persistent")))
        self.assertEqual(result["status"], "degraded")
        self.assertIn("degraded_persistent", result["detail"])

    def test_dead_maps_down(self):
        result, _ = self._check_with(_Resp(200, _fast_body("dead")))
        self.assertEqual(result["status"], "down")
        self.assertIn("dead", result["detail"])

    def test_http_503_with_dead_body_maps_down(self):
        """A parseable 503 body flows through the four-state mapping (the
        wave-33 contract: degraded_persistent/dead ride 503 with a body) —
        down, carrying the body state in the detail."""
        result, _ = self._check_with(_Resp(503, _fast_body("dead")))
        self.assertEqual(result["status"], "down")
        self.assertIn("dead", result["detail"])

    def test_http_500_maps_down_with_code(self):
        """A non-body status hits the HTTP-code branch: down, code in the
        detail (the mcp-row convention)."""
        result, _ = self._check_with(_Resp(500, _fast_body("ok")))
        self.assertEqual(result["status"], "down")
        self.assertIn("500", result["detail"])

    def test_exception_maps_down_with_timeout_vocabulary(self):
        result, _ = self._check_with(exc=httpx.ReadTimeout("timed out"))
        self.assertEqual(result["status"], "down")
        self.assertIn("timed out", result["detail"])

    def test_loop_status_surfaced_in_components(self):
        result, _ = self._check_with(_Resp(200, _fast_body("ok")))
        self.assertEqual(result["components"]["loop_status"], "ok")

        result, _ = self._check_with(
            _Resp(200, _fast_body("degraded", loop_status="handler_error"))
        )
        self.assertEqual(result["components"]["loop_status"], "handler_error")


@pytest.mark.real_health_gates
class TestBrowserHttpFastLane(TestCase):
    """The celery pre-flight gates — derived fast URL + refused-only
    legacy fallback (connect-refused = the listener is ABSENT, which a
    timeout is not)."""

    def _run_gate(self, gate_name: str, outcomes: list):
        calls: list[tuple[str, float]] = []
        seq = list(outcomes)

        def fake_get(url, timeout=None):
            calls.append((url, timeout))
            if not seq:
                raise AssertionError("unexpected extra /health GET")
            outcome = seq.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(bh.httpx, "get", fake_get):
            result = getattr(bh, gate_name)()
        return result, calls

    # ── fast lane is the primary target ─────────────────────────────────

    def test_healthy_hits_derived_fast_url(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [_Resp(200, {"status": "ok", "browsable": True})],
        )
        self.assertTrue(result)
        self.assertEqual(calls, [(_expected_fast_url(), bh.HEALTH_TIMEOUT_S)])

    def test_ok_browsable_true(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [_Resp(200, {"status": "ok", "browsable": True})],
        )
        self.assertTrue(result)
        self.assertEqual(len(calls), 1)

    def test_degraded_browsable_true(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [_Resp(200, {"status": "degraded", "browsable": True})],
        )
        self.assertTrue(result)
        self.assertEqual(len(calls), 1)

    def test_degraded_not_browsable_false(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [_Resp(200, {"status": "degraded", "browsable": False})],
        )
        self.assertFalse(result)
        self.assertEqual(len(calls), 1)

    def test_503_false(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [_Resp(503, {"status": "dead", "browsable": False})],
        )
        self.assertFalse(result)
        self.assertEqual(len(calls), 1)

    # ── deploy-window fallback: ConnectError ONLY ───────────────────────

    def test_connect_error_on_fast_falls_back_to_legacy_once(self):
        """Refused on :8004 = the fast listener does not exist yet (old
        browser_service image mid-deploy) — ONE legacy GET decides."""
        result, calls = self._run_gate(
            "browser_service_healthy",
            [
                httpx.ConnectError("Connection refused"),
                _Resp(200, {"status": "ok", "browsable": True}),
            ],
        )
        self.assertTrue(result)
        self.assertEqual(
            [url for url, _ in calls], [_expected_fast_url(), _legacy_url()]
        )
        self.assertEqual([t for _, t in calls], [bh.HEALTH_TIMEOUT_S] * 2)

    def test_connect_error_on_both_is_definitive_false(self):
        result, calls = self._run_gate(
            "browser_service_healthy",
            [httpx.ConnectError("refused fast"), httpx.ConnectError("refused legacy")],
        )
        self.assertFalse(result)
        self.assertEqual(
            [url for url, _ in calls], [_expected_fast_url(), _legacy_url()]
        )

    def test_timeout_on_fast_never_falls_back(self):
        """A wedged loop must NOT be rescued by polling the same loop on the
        legacy port — the old definitive-False behavior stands (R18 leg)."""
        result, calls = self._run_gate(
            "browser_service_healthy", [httpx.ReadTimeout("timed out")]
        )
        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], _expected_fast_url())

    # ── strict gate: literal ok only, same fallback shape ───────────────

    def test_strict_ok_literal_via_fast_lane(self):
        result, calls = self._run_gate(
            "browser_service_strict_ok",
            [_Resp(200, {"status": "ok", "browsable": True})],
        )
        self.assertTrue(result)
        self.assertEqual(calls, [(_expected_fast_url(), bh.HEALTH_TIMEOUT_S)])

    def test_strict_rejects_degraded_from_fast_lane(self):
        result, _ = self._run_gate(
            "browser_service_strict_ok",
            [_Resp(200, {"status": "degraded", "browsable": True})],
        )
        self.assertFalse(result)

    def test_strict_fallback_refused_fast_ok_legacy(self):
        result, calls = self._run_gate(
            "browser_service_strict_ok",
            [
                httpx.ConnectError("Connection refused"),
                _Resp(200, {"status": "ok", "browsable": True}),
            ],
        )
        self.assertTrue(result)
        self.assertEqual(
            [url for url, _ in calls], [_expected_fast_url(), _legacy_url()]
        )

    def test_strict_fallback_refused_fast_degraded_legacy(self):
        """The resumer's conservative gate survives the fallback: a legacy
        degraded body still reads strict-no even when browsable."""
        result, calls = self._run_gate(
            "browser_service_strict_ok",
            [
                httpx.ConnectError("Connection refused"),
                _Resp(200, {"status": "degraded", "browsable": True}),
            ],
        )
        self.assertFalse(result)
        self.assertEqual(
            [url for url, _ in calls], [_expected_fast_url(), _legacy_url()]
        )

    def test_strict_timeout_on_fast_never_falls_back(self):
        result, calls = self._run_gate(
            "browser_service_strict_ok", [httpx.ReadTimeout("timed out")]
        )
        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], _expected_fast_url())
