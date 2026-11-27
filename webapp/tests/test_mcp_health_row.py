"""W6 — MCP service row on the health dashboard (django side).

The mcp_service container serves ``GET /health`` → ``{"status": "ok"|
"degraded", "upstream_ok": bool}`` (200 for BOTH — a django outage must
not restart-loop the container). The dashboard check mirrors the existing
``_check_*`` conventions (``_check_file_master`` / ``_check_browser_service``
shape: ``{status, latency_ms, detail}``) and maps:

  * body ``ok``        → row "up"     (Ready)
  * body ``degraded``  → row "degraded" — the dashboard's WARNING state
                         (amber dot); the service is alive but its seam isn't
  * anything else      → row "down"   (unknown body state, non-200, error)

Pinned: the check probes ``settings.MCP_SERVICE_URL + "/health"``, is
registered in health_api's checks dict under ``mcp_service`` with label
"MCP Service", and the dashboard template renders the row (order array +
icon — the file_master gap is NOT repeated here).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import scraper.views as views
from django.test import TestCase
from django.urls import reverse

TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1]
    / "scraper"
    / "templates"
    / "scraper"
    / "health.html"
)


class _Resp:
    """Minimal httpx.Response stand-in for the check's single GET."""

    def __init__(self, status_code: int, body: dict | None = None):
        self.status_code = status_code
        self._body = body if body is not None else {}

    def json(self):
        return self._body


def _ok_body():
    return {"status": "ok", "upstream_ok": True}


def _degraded_body():
    return {"status": "degraded", "upstream_ok": False}


class CheckMcpServiceTests(TestCase):
    def _check_with(self, resp=None, exc=None):
        with patch.object(views.httpx, "get", side_effect=exc) as get:
            if exc is not None:
                result = views._check_mcp_service()
            else:
                get.return_value = resp
                result = views._check_mcp_service()
        return result, get

    def test_ok_body_maps_up(self):
        result, _ = self._check_with(_Resp(200, _ok_body()))
        self.assertEqual(result["status"], "up")
        self.assertEqual(result["detail"], "Ready")
        self.assertIsInstance(result["latency_ms"], int)

    def test_degraded_body_maps_to_warning_state(self):
        result, _ = self._check_with(_Resp(200, _degraded_body()))
        self.assertEqual(result["status"], "degraded")  # the amber row
        self.assertIn("upstream", result["detail"].lower())

    def test_unknown_body_status_maps_down(self):
        result, _ = self._check_with(_Resp(200, {"status": "weird"}))
        self.assertEqual(result["status"], "down")

    def test_non_200_maps_down(self):
        result, _ = self._check_with(_Resp(503, _ok_body()))
        self.assertEqual(result["status"], "down")
        self.assertIn("503", result["detail"])

    def test_exception_maps_down(self):
        result, _ = self._check_with(exc=ConnectionError("boom-refused"))
        self.assertEqual(result["status"], "down")
        self.assertIn("boom-refused", result["detail"])

    def test_probes_settings_mcp_service_url(self):
        from django.conf import settings as dj_settings

        with patch.object(views.httpx, "get", return_value=_Resp(200, _ok_body())) as get:
            views._check_mcp_service()
        expected = f"{dj_settings.MCP_SERVICE_URL}/health"
        get.assert_called_once_with(expected, timeout=5)


class HealthApiRegistrationTests(TestCase):
    """The row is registered in health_api's checks dict (with a label) —
    the other checks are stubbed so the view exercises ONLY the mcp row."""

    NEIGHBORS = (
        "_check_db",
        "_check_redis",
        "_check_celery_worker",
        "_check_celery_beat",
        "_check_browser_service",
        "_check_file_master",
        "_check_queue",
        "_check_maintenance_lock",
    )

    def test_health_api_includes_mcp_service_row(self):
        stub = {"status": "up", "latency_ms": 0, "detail": "OK"}
        patches = [
            patch.object(views, name, lambda: dict(stub))
            for name in self.NEIGHBORS
        ]
        for p in patches:
            p.start()
        try:
            with patch.object(
                views.httpx, "get", return_value=_Resp(200, _degraded_body())
            ):
                resp = self.client.get(reverse("health_api"))
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(resp.status_code, 200)
        services = resp.json()
        self.assertIn("mcp_service", services)
        row = services["mcp_service"]
        self.assertEqual(row["label"], "MCP Service")
        self.assertEqual(row["status"], "degraded")  # flows through unmolested
        self.assertIn("upstream", row["detail"].lower())


class TemplateRowTests(TestCase):
    def test_dashboard_template_renders_the_row(self):
        src = TEMPLATE_PATH.read_text(encoding="utf-8")
        # The client-side order array drives rendering — a check missing
        # from it is invisible (the existing file_master gap, not repeated).
        self.assertIn("'mcp_service'", src)
        self.assertIn("mcp_service:", src)  # SERVICE_ICONS entry exists too
