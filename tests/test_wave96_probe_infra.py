"""[wave-96 B3+B4] Probe-ladder infra fail-fast + honest outage vocabulary.

Dec-2026 wedge RCA: browser_service wedged and every ``/probe-single`` POST
answered 504 (executor deadline) or transport-refused — but the ladder kept
walking all 16 rungs x 2 passes ≈ 50 min per job into a dead service, and
then branded every one of those rows ``captcha``.

B3 (plan §3.5c): ``SCRAPER_PROBE_INFRA_ABORT_N`` consecutive infra-class rung
failures (HTTP >= 500 / transport-refused / timeout — the 504-deadline class)
abort the walk early — 4 x ~120-190s client deadlines ≈ 8-13 min vs the ~50
min full burn — returning the EXISTING probe_failed dict shape (graph.py
needs zero edits). ``0`` disables (legacy walk). The counter bumps at BOTH
except sites (C7: the main rung POST and the akamai-bypass POST) and resets
on any non-infra rung outcome.

B4 (plan §3.5d): the all-fail tail stops misbranding. Two honest shapes:

- INFRA: ``[PROBE-FAILED 0/N browser_unavailable] all probe methods failed
  — browser service unavailable ({census})`` — carries an EXISTING
  site_history ``_OUTAGE_TOKENS`` member so ``row_is_block`` demotes outage
  rows to NOT-evidence (no vocabulary edit);
- SITE: ``[PROBE-FAILED 0/N] all probe methods failed ({census})`` — the
  word "captcha" is dropped entirely when no captcha rung was measured
  (wave-55 H1: 61/62 of these rows had no captcha rung).

Both keep the two load-bearing tokens: ``[PROBE-FAILED`` (views.py retryable
flag) and ``all probe methods failed`` (site_history Class-B detection).

DELIBERATE PIN MOVE (documented in the commit): the old all-fail literal is
asserted at tests/test_wave55_probe_honest_tail.py:132 — updated to the new
SITE literal in the same commit.

Run from repo root (SERIALIZED — never two concurrent pytest runs):
    cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 \\
    python -m pytest tests/test_wave96_probe_infra.py -q
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from agents import site_history  # noqa: E402
from agents.tools import probe_tools as pt  # noqa: E402
from scraper.models import ProbeCache  # noqa: E402
from scraper.views import PROBE_FAILED_MSG_PREFIX  # noqa: E402

ABORT_ENV = "SCRAPER_PROBE_INFRA_ABORT_N"

# the probe_failed tail's exact key set (the shape graph.py's existing
# probe_failed branch consumes — the abort must return the SAME keys)
PROBE_FAILED_KEYS = {
    "success",
    "probe_failed",
    "not_found",
    "method",
    "http_method",
    "browser_method",
    "proxy_tier",
    "status_code",
    "title",
    "body_length",
    "needs_browser",
    "blocked",
    "captcha_detected",
    "captcha_hits",
    "captcha_type",
    "captcha_confidence",
    "captcha_reasoning",
    "methods_tried",
    "rung_outcomes",
    "_request_url",
    "jsonld",
    "meta",
    "selector_results",
    "akamai_detected",
    "akamai_method_count",
    "error",
}

_counter = [0]


def _domain() -> str:
    _counter[0] += 1
    return f"w96infra{_counter[0]}.example.com"


def _resp(payload: dict, status: int = 200):
    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _no_captcha(data):
    return {
        "captcha_detected": False,
        "captcha_type": "",
        "confidence": 0.0,
        "reasoning": "stub",
    }


def _infra_exc(kind: str = "504") -> Exception:
    """One infra-class rung exception (the 504-deadline / transport class)."""
    if kind == "504":
        return httpx.HTTPStatusError(
            "504 gateway deadline (executor wait_for)",
            request=SimpleNamespace(url="http://bs/probe-single"),
            response=SimpleNamespace(status_code=504, headers={}),
        )
    if kind == "refused":
        return httpx.ConnectError("connection refused")
    if kind == "timeout":
        return httpx.ReadTimeout("read timed out")
    raise AssertionError(f"unknown infra kind {kind!r}")


def _throttled_exc() -> Exception:
    """A browser-service 429 — the park class (must NOT bump the counter)."""
    return httpx.HTTPStatusError(
        "429 throttled",
        request=SimpleNamespace(url="http://bs/probe-single"),
        response=SimpleNamespace(
            status_code=429,
            headers={},
            json=lambda: {"retry_after": 7.0},
        ),
    )


def _exc_post(exc: Exception):
    def fake_post(url, json=None, timeout=None):
        raise exc

    return fake_post


def _scripted_post(script):
    """script: callable(json_payload) -> response | Exception."""

    def fake_post(url, json=None, timeout=None):
        outcome = script(json or {})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return fake_post


def _fail_403(method=None, akamai=False):
    payload = {"success": False, "status_code": 403}
    if akamai:
        payload["needs_akamai_bypass"] = True
    return _resp(payload)


def _is_bypass_post(payload: dict) -> bool:
    """The akamai-bypass POST carries only {url, method, timeout} — the main
    rung POST always adds ``country`` (and the cloak_* MAIN rungs share their
    name with the bypass name for their tier)."""
    return "country" not in payload


# ═════════════════════════════════════════════════════════════════════════
# B3 — the infra fail-fast abort
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestInfraAbort:
    def test_four_infra_rungs_abort_walk(self, monkeypatch):
        """THE wedge shape (plan §4 RED): every rung answers the 504-deadline
        class → at 4 consecutive infra rungs the walk ABORTS instead of
        burning all 16 — probe_failed verdict, methods_tried stops at the
        abort point, message names the outage."""
        monkeypatch.delenv(ABORT_ENV, raising=False)  # default = 4
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("504")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("success") is False
        assert result.get("probe_failed") is True, (
            "the abort must ride the existing probe_failed verdict "
            "(graph.py's probe_failed branch consumes it unchanged)"
        )
        assert len(result.get("methods_tried", [])) == 4, (
            f"RED: the walk burned past the 4th consecutive infra rung "
            f"(tried {result.get('methods_tried')}) — the abort saves "
            "~8-13 min vs the ~50 min full burn"
        )
        assert result.get("methods_tried") == [
            "direct_http",
            "fingerprint_chrome_none",
            "fingerprint_safari184_none",
            "direct_http_datacenter",
        ], "the walk stops AT the aborting rung (census stops with it)"
        assert result.get("rung_outcomes")[-1] == "direct_http_datacenter error"
        assert "browser service unavailable" in result["error"]
        assert result["error"].startswith("[PROBE-FAILED 0/4 browser_unavailable]")

    def test_abort_dict_is_the_existing_probe_failed_shape(self, monkeypatch):
        """The abort returns the SAME keys as the all-fail tail — graph.py's
        probe_failed branch reads it with zero graph edits."""
        monkeypatch.setenv(ABORT_ENV, "4")
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("refused")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert set(result.keys()) == PROBE_FAILED_KEYS

    def test_akamai_bypass_except_also_counts(self, monkeypatch):
        """[C7] the bypass POST is a rung too: a rung that reaches the
        akamai-bypass and fails with transport errors bumps the same counter
        — 4 bypass-except failures abort via the :810-832 site."""
        monkeypatch.setenv(ABORT_ENV, "4")
        monkeypatch.setattr(
            pt.httpx,
            "post",
            _scripted_post(
                lambda payload: (
                    _infra_exc("refused")
                    if _is_bypass_post(payload)
                    else _fail_403(akamai=True)
                )
            ),
        )
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("probe_failed") is True, (
            "RED: 4 consecutive bypass-except transport failures did not "
            "abort — the :810-832 site must bump the same counter (C7)"
        )
        assert len(result.get("methods_tried", [])) == 4, (
            "each akamai rung contributes its main POST; the aborting 4th "
            "bypass failure stops the walk (bypass names never appended — "
            "they raised before the JSON answer)"
        )
        census = result.get("rung_outcomes", [])
        assert census[-1] == "cloak_datacenter error", (
            "the aborting outcome is the BYPASS rung's error line"
        )
        assert census.count("cloak_none error") == 3
        assert "browser service unavailable" in result["error"]
        # the abort's verdict is the OUTAGE shape even though stale akamai
        # census lines exist (the service is dead NOW — that is the live fact)
        assert result["error"].startswith("[PROBE-FAILED 0/4 browser_unavailable]")
        assert result.get("akamai_method_count") == 4, (
            "the measured akamai requirement stays in the census fields"
        )

    def test_counter_resets_on_site_class_rung(self, monkeypatch):
        """3 infra + 1 site-class (edge answered 403) + 1 infra + site-class
        … → NO abort: a site that 5xx's transiently then answers keeps its
        full ladder, and the tail is the SITE shape (no captcha, no outage
        token)."""
        monkeypatch.setenv(ABORT_ENV, "4")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        state = {"n": 0}

        def fake_post(url, json=None, timeout=None):
            state["n"] += 1
            if state["n"] in (1, 2, 3):
                raise _infra_exc("504")
            if state["n"] == 5:
                raise _infra_exc("timeout")
            return _fail_403()

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("probe_failed") is True
        assert len(result.get("methods_tried", [])) == 16, (
            "RED: the walk aborted on infra rungs that a site-class answer "
            "had already separated — non-infra outcomes reset the streak"
        )
        assert result["error"].startswith("[PROBE-FAILED 0/16]"), (
            "a census where rungs REACHED the site is the SITE shape"
        )
        assert "browser service unavailable" not in result["error"]
        assert "captcha" not in result["error"].lower()

    def test_success_resets_counter(self, monkeypatch, caplog):
        """3 infra, a real win (the streak restarts there), then 4 more infra
        rungs → the post-win abort fires at attempt 8
        (fingerprint_chrome_residential), not attempt 5
        (fingerprint_chrome_datacenter) — proving the win reset the count.
        (Post-win the phase-2 filter keeps walking HTTP rungs.) The census
        rides the abort log line: a mid-walk win means the primary return,
        which carries no methods_tried."""
        import logging

        monkeypatch.setenv(ABORT_ENV, "4")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        state = {"n": 0}

        def fake_post(url, json=None, timeout=None):
            state["n"] += 1
            if state["n"] == 4:
                return _resp(
                    {
                        "success": True,
                        "method": "direct_http_datacenter",
                        "status_code": 200,
                        "title": "Real page",
                        "body_length": 9000,
                        "jsonld": [],
                        "meta": {},
                        "selector_results": {},
                    }
                )
            if state["n"] != 4 and state["n"] <= 8:
                raise _infra_exc("504")
            return _fail_403()

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        with caplog.at_level(logging.WARNING, logger="agents.tools.probe_tools"):
            result = pt.run_probe_with_captcha_check(
                f"https://{_domain()}/p/x", job_id=0
            )

        assert result.get("success") is True, (
            "the mid-ladder win is the walk's primary return even when the "
            "phase-2 walk aborts afterwards"
        )
        assert result.get("method") == "direct_http_datacenter"
        abort_lines = [
            r.getMessage() for r in caplog.records if "infra abort" in r.getMessage()
        ]
        assert abort_lines, (
            "RED: no infra abort logged at all — the counter does not exist yet"
        )
        assert any("fingerprint_chrome_residential" in line for line in abort_lines), (
            f"RED: the win did not reset the streak — the post-win abort "
            f"fired at attempt 5 (fingerprint_chrome_datacenter) instead of "
            f"attempt 8 (abort lines: {abort_lines})"
        )

    def test_429_park_does_not_count(self, monkeypatch):
        """[C7] 429 keeps its park path FIRST: 3 infra rungs then a 429 →
        the ladder PARKS (throttled verdict) — the 429 never bumps the
        counter into an abort."""
        monkeypatch.setenv(ABORT_ENV, "4")
        state = {"n": 0}

        def fake_post(url, json=None, timeout=None):
            state["n"] += 1
            if state["n"] == 4:
                raise _throttled_exc()
            raise _infra_exc("504")

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("throttled") is True, (
            "RED: the 429 rung was counted as infra and aborted instead of "
            "parking — backpressure must keep the park path first (C7)"
        )
        assert result.get("probe_failed") is not True
        assert result.get("status_code") == 429

    def test_bypass_429_park_does_not_count(self, monkeypatch):
        """[C7] same park-first discipline at the bypass site: N=1 (any bump
        aborts) + a bypass 429 → the ladder still PARKS."""
        monkeypatch.setenv(ABORT_ENV, "1")
        monkeypatch.setattr(
            pt.httpx,
            "post",
            _scripted_post(
                lambda payload: (
                    _throttled_exc()
                    if _is_bypass_post(payload)
                    else _fail_403(akamai=True)
                )
            ),
        )
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("throttled") is True, (
            "RED: the bypass 429 bumped the counter (N=1 aborts on any "
            "bump) instead of parking at the :811-823 site"
        )
        assert result.get("probe_failed") is not True

    def test_env_zero_disables_abort(self, monkeypatch):
        """SCRAPER_PROBE_INFRA_ABORT_N=0 = legacy walk: all 16 rungs burn,
        verdict unchanged (probe_failed) — and the all-infra census renders
        the honest INFRA tail."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("504")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("probe_failed") is True
        assert len(result.get("methods_tried", [])) == 16, (
            "RED: 0 did not disable the abort — the legacy full walk must "
            "still run with the kill switch on"
        )
        # the natural tail of an all-infra census is the OUTAGE vocabulary
        assert result["error"].startswith("[PROBE-FAILED 0/16 browser_unavailable]")

    def test_env_threshold_respected(self, monkeypatch):
        """The env reads at call time: N=1 aborts on the FIRST infra rung."""
        monkeypatch.setenv(ABORT_ENV, "1")
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("refused")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert len(result.get("methods_tried", [])) == 1, (
            "RED: SCRAPER_PROBE_INFRA_ABORT_N=1 did not abort at the first "
            "infra rung — the env must read at call time"
        )
        assert result.get("probe_failed") is True


# ═════════════════════════════════════════════════════════════════════════
# B4 — the honest outage vocabulary
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.django_db
class TestHonestVocabulary:
    def test_infra_all_fail_tail_literal_exact(self, monkeypatch):
        """[§3.5d] The all-infra census renders the INFRA literal EXACTLY —
        prefix token + outage phrase, census slot, and the word "captcha"
        nowhere."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("504")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        census = ", ".join(result.get("rung_outcomes", []))
        expected = (
            f"[PROBE-FAILED 0/{len(result.get('methods_tried', []))} "
            "browser_unavailable] all probe methods failed — browser "
            f"service unavailable ({census})"
        )
        assert result["error"] == expected, result["error"]
        assert "captcha" not in result["error"].lower(), (
            "RED: the outage tail still brands itself captcha"
        )
        assert result["error"].startswith(PROBE_FAILED_MSG_PREFIX), (
            "views.py's retryable flag keys on [PROBE-FAILED — it must hold "
            "for the INFRA shape too"
        )

    def test_site_all_fail_tail_literal_exact(self, monkeypatch):
        """[§3.5d] The honest-tail case (rungs reached the site, all
        refused): the SITE literal drops the captcha word entirely — the
        exact string the moved wave-55:132 pin now asserts."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(
            pt.httpx,
            "post",
            lambda url, json=None, timeout=None: _resp(
                {"success": False, "status_code": 403}
            ),
        )
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        census = ", ".join(result.get("rung_outcomes", []))
        expected = (
            f"[PROBE-FAILED 0/{len(result.get('methods_tried', []))}] all "
            f"probe methods failed ({census})"
        )
        assert result["error"] == expected, result["error"]
        assert "captcha" not in result["error"].lower(), (
            "RED: an all-403 census still carries the captcha misbrand"
        )
        assert result["error"].startswith(PROBE_FAILED_MSG_PREFIX)
        assert "browser service unavailable" not in result["error"], (
            "the SITE shape must not claim an outage the census did not see"
        )

    def test_akamai_mixed_zero_captcha_arm_is_census_derived(self, monkeypatch):
        """[§3.5d] The akamai/mixed tail's captcha_count == 0 fallback arm
        gets the census treatment: akamai was measured but no captcha page
        ever was — the message says what happened, not "[0/N captcha]"."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)

        def fake_post(url, json=None, timeout=None):
            method = (json or {}).get("method", "")
            if method in ("direct_http", "fingerprint_chrome_none"):
                return _fail_403(akamai=True)
            return _fail_403()

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        # 16 mains + 2 bypass attempts = 18 methods; 2 akamai mains (mixed —
        # NOT the all-akamai arm), zero captcha pages
        assert len(result.get("methods_tried", [])) == 18
        assert result.get("akamai_detected") is True
        assert result.get("akamai_method_count") == 2
        census = ", ".join(result.get("rung_outcomes", []))
        expected = f"[PROBE-FAILED 0/18] all probe methods failed ({census})"
        assert result["error"] == expected, result["error"]
        assert "captcha" not in result["error"].lower(), (
            "RED: the mixed-akamai zero-captcha arm still says '0/18 captcha'"
        )

    def test_measured_captcha_arm_keeps_the_branded_literal(self, monkeypatch):
        """[§3.5d] The measured case stays: >=1 real captcha rung keeps the
        honest-count captcha message (B4 is a misbrand fix, not a
        captcha-verdict removal)."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        state = {"n": 0}

        def captcha_on_first(data):
            state["n"] += 1
            if state["n"] == 1:
                return {
                    "captcha_detected": True,
                    "captcha_type": "turnstile",
                    "confidence": 0.9,
                    "reasoning": "challenge page",
                }
            return {
                "captcha_detected": False,
                "captcha_type": "",
                "confidence": 0.0,
                "reasoning": "stub",
            }

        seen = {"n": 0}

        def fake_post(url, json=None, timeout=None):
            seen["n"] += 1
            if seen["n"] == 1:
                return _resp(
                    {
                        "success": True,
                        "status_code": 200,
                        "title": "t",
                        "body_length": 9000,
                        "method": "direct_http",
                        "jsonld": [],
                        "meta": {},
                        "selector_results": {},
                    }
                )
            return _fail_403()

        monkeypatch.setattr(pt.httpx, "post", fake_post)
        monkeypatch.setattr(pt, "_verify_captcha_free", captcha_on_first)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("captcha_detected") is True
        assert result.get("captcha_hits") == 1
        assert result["error"].startswith("[1/16 captcha] "), result["error"]
        assert result["error"].endswith(
            "probe methods returned captcha pages or failed"
        )

    def test_all_akamai_arm_stays(self, monkeypatch):
        """[§3.5d] The all-akamai arm is a measured claim and stays
        byte-identical: every rung akamai-flagged, every bypass killed by the
        service (abort disabled via N=0)."""
        monkeypatch.setenv(ABORT_ENV, "0")
        monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
        monkeypatch.setattr(
            pt.httpx,
            "post",
            _scripted_post(
                lambda payload: (
                    _infra_exc("refused")
                    if _is_bypass_post(payload)
                    else _fail_403(akamai=True)
                )
            ),
        )
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        result = pt.run_probe_with_captcha_check(f"https://{_domain()}/p/x", job_id=0)

        assert result.get("akamai_detected") is True
        assert result.get("akamai_method_count") == 16
        assert result["error"] == (
            "All 16 probe methods blocked by Akamai Bot Manager"
        ), result["error"]


# ═════════════════════════════════════════════════════════════════════════
# Consumer proofs (§8.6)
# ═════════════════════════════════════════════════════════════════════════


class TestConsumerProofs:
    """GREEN-pins: the new literals compose with the EXISTING consumers —
    no consumer edits (views.py / site_history.py untouched)."""

    def test_views_retryable_seam_constant(self):
        assert PROBE_FAILED_MSG_PREFIX == "[PROBE-FAILED"

    def test_site_history_demotes_the_infra_literal(self):
        """The INFRA literal carries an EXISTING _OUTAGE_TOKENS member →
        row_is_block demotes it to NOT-evidence (an outage is not a measured
        wall). Vocabulary verified, not edited."""
        assert "browser service unavailable" in site_history._OUTAGE_TOKENS
        outage_row = (
            "[PROBE-FAILED 0/4 browser_unavailable] all probe methods "
            "failed — browser service unavailable (direct_http error, "
            "fingerprint_chrome_none error, fingerprint_safari184_none "
            "error, direct_http_datacenter error)"
        )
        assert (
            site_history.row_is_block("https://wedge.example/p/1", "failed", outage_row)
            is False
        ), (
            "RED: the new outage literal still counts as Class-B block "
            "evidence — it must demote via the existing outage tokens"
        )

    def test_site_history_keeps_the_site_literal_as_evidence(self):
        site_row = (
            "[PROBE-FAILED 0/16] all probe methods failed (direct_http "
            "http=403, fingerprint_chrome_none http=403)"
        )
        assert (
            site_history.row_is_block("https://walled.example/p/2", "failed", site_row)
            is True
        ), (
            "the SITE literal has both Class-B tokens and no outage token — "
            "it stays measured block evidence"
        )
        # and the mixed-akamai census-derived arm (also zero-captcha) too
        mixed_row = (
            "[PROBE-FAILED 0/18] all probe methods failed (direct_http "
            "http=403 akamai, cloak_none http=403, cloak_none http=403)"
        )
        assert (
            site_history.row_is_block("https://walled.example/p/3", "failed", mixed_row)
            is True
        )


@pytest.mark.django_db
class TestProbeCacheIndependence:
    def test_abort_write_is_message_independent(self, monkeypatch):
        """[§8.6 item 6] The all-fail cache write keys on what the rungs
        MEASURED (captcha_detected=bool(captcha_info)=False), never on the
        message — the outage verdict must not poison or clear differently."""
        domain = _domain()
        monkeypatch.setenv(ABORT_ENV, "4")
        monkeypatch.setattr(pt.httpx, "post", _exc_post(_infra_exc("504")))
        monkeypatch.setattr(pt, "_verify_captcha_free", _no_captcha)

        pt.run_probe_with_captcha_check(f"https://{domain}/p/x", job_id=0)

        row = ProbeCache.objects.get(domain=domain)
        assert row.captcha_detected is False, (
            "an infra abort saw no captcha page — the cache must not mint one"
        )
        assert row.needs_akamai_bypass is False
