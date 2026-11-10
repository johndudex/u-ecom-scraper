"""[wave-71 W3] Cached-rung ladder restart (D7).

On a ProbeCache hit, ``run_probe_with_captcha_check`` skip-starts the
ladder at the cached rung index (``if i < skip_to: continue``). If the
CACHED (expensive, e.g. browser) rung fails — browser-service storm, our
own 429/502 pressure (Nov-9 prod: the residential tier died, http=0) —
the skipped CHEAP rungs (direct_http, the fingerprints) are never tried
and the ladder reports ALL-FAIL for a site a 2-second HTTP GET would have
passed. The cache suppressed the measurements; the restart recovers them.

Contract:
- ``_ladder_restart_enabled()`` — env ``SCRAPER_PROBE_LADDER_RESTART``,
  DEFAULT-ON deny-set ("0/false/off" disables) — idiom asymmetry with
  D1/D4 is deliberate: this recovers suppressed measurements, it does not
  flip a leniency gate;
- when the cached rung FAILED and ``skip_to > 0`` with no method found,
  no 404-terminal and no 429 park: run rungs 0..skip_to-1 (the cached rung
  is NOT re-tried — it just failed; attempts budget shared);
- every negative tail keeps its medicine: a 404 during the restart pass
  still terminates (wave-21), a 429 still parks (wave-33), the honest
  all-fail tail is unchanged (wave-55 H1);
- a cached rung that SUCCEEDS never restarts (today's skip contract —
  the cheap prefix stays skipped).

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave71_probe_ladder_restart.py -q"
"""
from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

probe_tools = importlib.import_module("agents.tools.probe_tools")  # noqa: E402

ENV = "SCRAPER_PROBE_LADDER_RESTART"
URL = "https://storm.example.com/"
CACHED_METHOD = "playwright_residential"  # an EXPENSIVE browser rung


def _resp(payload: dict, status: int = 200):
    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _ok(method_payload=None):
    p = {
        "success": True,
        "status_code": 200,
        "blocked": False,
        "body_length": 9000,
        "title": "Shop",
    }
    p.update(method_payload or {})
    return p


_FAIL = {"success": False, "status_code": 403, "blocked": True}


@pytest.fixture()
def ladder_env(monkeypatch):
    """Unit-pure ladder: cache writes no-ops, captcha check auto-clears,
    httpx.post faked per-test (same harness as test_wave21)."""
    monkeypatch.setattr(probe_tools, "_save_probe_cache", lambda *a, **kw: None)
    monkeypatch.setattr(
        probe_tools,
        "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.delenv(ENV, raising=False)
    return None


def _fake_post(monkeypatch, responses: dict) -> list:
    calls: list[str] = []

    def fake_post(url, json=None, timeout=None):
        method = (json or {}).get("method", "?")
        calls.append(method)
        payload = responses.get(method)
        if payload is None:
            return _resp(_FAIL)
        if isinstance(payload, tuple):  # (payload, http_status)
            return _resp(payload[0], status=payload[1])
        return _resp(payload)

    monkeypatch.setattr(probe_tools.httpx, "post", fake_post)
    return calls


def _cache_hit(monkeypatch, method=CACHED_METHOD):
    monkeypatch.setattr(
        probe_tools,
        "_get_cached_method",
        lambda domain: {"method": method, "needs_akamai_bypass": False},
    )


class TestLadderRestart:
    def test_storm_failed_cached_rung_restarts_to_direct_http(
        self, ladder_env, monkeypatch
    ):
        """The 1630 class: cache names playwright_residential; the browser
        storm 403s it and everything after; the skipped cheap prefix finds
        direct_http works in 2s. Today: ALL-FAIL."""
        _cache_hit(monkeypatch)
        calls = _fake_post(monkeypatch, {"direct_http": _ok()})
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert calls[0] == CACHED_METHOD, (
            "pass 0 must still start at the cached rung (the skip contract)"
        )
        assert calls[1] == "direct_http", (
            "after the cached rung failed, the skipped cheap prefix must be "
            "measured (the restart pass)"
        )
        assert result.get("success") is True
        assert result.get("http_method") == "direct_http"

    def test_cached_rung_not_retried(self, ladder_env, monkeypatch):
        """The restart measures rungs 0..skip_to-1 — the cached rung just
        failed and is not re-tried."""
        _cache_hit(monkeypatch)
        calls = _fake_post(monkeypatch, {"direct_http": _ok()})
        probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert calls.count(CACHED_METHOD) == 1, (
            f"cached rung retried: {calls}"
        )

    def test_restart_is_default_on(self, ladder_env, monkeypatch):
        assert probe_tools._ladder_restart_enabled() is True

    @pytest.mark.parametrize("val", ("0", "false", "no", "off"))
    def test_deny_set_disables(self, ladder_env, monkeypatch, val):
        monkeypatch.setenv(ENV, val)
        assert probe_tools._ladder_restart_enabled() is False

    def test_kill_switch_restores_all_fail(self, ladder_env, monkeypatch):
        monkeypatch.setenv(ENV, "0")
        _cache_hit(monkeypatch)
        calls = _fake_post(monkeypatch, {"direct_http": _ok()})
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert "direct_http" not in calls, (
            "kill switch must restore today's byte-identical skip semantics"
        )
        assert result.get("success") is False


class TestSkipContractUnchanged:
    def test_cached_success_never_restarts(self, ladder_env, monkeypatch):
        """The cached rung WORKED: the cheap prefix stays skipped (the whole
        point of the cache — don't re-pay for a known-good lane)."""
        _cache_hit(monkeypatch)
        calls = _fake_post(
            monkeypatch,
            {
                CACHED_METHOD: _ok(),
                "cloak_residential": _ok(),
            },
        )
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert "direct_http" not in calls
        assert result.get("success") is True

    def test_no_cache_starts_from_rung_zero(self, ladder_env, monkeypatch):
        monkeypatch.setattr(probe_tools, "_get_cached_method", lambda d: None)
        calls = _fake_post(monkeypatch, {"direct_http": _ok()})
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert calls[0] == "direct_http"
        assert result.get("success") is True


class TestNegativeTailsKeepTheirMedicine:
    def test_404_during_restart_terminates(self, ladder_env, monkeypatch):
        """wave-21: a terminal 404 stops the walk — including the restart
        pass — and no captcha cache is written."""
        _cache_hit(monkeypatch)
        calls = _fake_post(
            monkeypatch,
            {"direct_http": {"success": False, "status_code": 404,
                             "blocked": False}},
        )
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert result.get("not_found") is True
        assert calls[1] == "direct_http"
        assert calls.count("direct_http") == 1, "404 must stop the restart pass"

    def test_429_during_restart_parks(self, ladder_env, monkeypatch):
        """wave-33: a saturated browser-service parks the ladder — no rung
        escalation — and the verdict says so. A 429 AT the cached rung must
        NOT trigger a restart pass (park is the medicine). The 429 reaches
        the ladder as an httpx.HTTPStatusError from raise_for_status() (the
        real contract throttle_retry_after keys on)."""
        import httpx

        _cache_hit(monkeypatch)
        calls: list[str] = []

        def fake_post(url, json=None, timeout=None):
            calls.append((json or {}).get("method", "?"))
            req = httpx.Request("POST", url)
            resp_429 = httpx.Response(429, request=req)
            resp_429.raise_for_status = (  # type: ignore[method-assign]
                lambda: (_ for _ in ()).throw(
                    httpx.HTTPStatusError(
                        "429 Too Many Requests", request=req, response=resp_429
                    )
                )
            )
            return resp_429

        monkeypatch.setattr(probe_tools.httpx, "post", fake_post)
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert result.get("throttled") is True, (
            "429 backpressure must park, not restart"
        )
        assert calls == [CACHED_METHOD], (
            "the 429 at the cached rung must park before any restart pass"
        )

    def test_honest_all_fail_tail_unchanged_when_restart_finds_nothing(
        self, ladder_env, monkeypatch
    ):
        """wave-55 H1: when the restart pass also fails, the honest
        all-fail verdict stands (per-rung census, no false captcha)."""
        _cache_hit(monkeypatch)
        calls = _fake_post(monkeypatch, {})  # every rung 403-blocked
        result = probe_tools.run_probe_with_captcha_check(URL, job_id=0)
        assert result.get("success") is False
        assert result.get("probe_failed") is True
        assert result.get("captcha_detected") is False
        assert result.get("blocked") is False
        assert calls[0] == CACHED_METHOD
        assert "direct_http" in calls, "the restart pass must have run"
