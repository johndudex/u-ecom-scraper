"""[wave-93.1 W93.1-3] Flip-aware probe walk — spend the uc rung.

RCA (scratch/rca_yeti_dec, jobs 2425/2427/2481/2482/2647): on a flip-eligible
domain (``agents.site_history.site_history_flip_signal`` non-empty — >= 2
measured crawl-block rows, zero completions), a walk that stops at the FIRST
fingerprint sustained success never spends the uc rung, so the derivation
carries a measured fingerprint identity (which the writer layer then
weaponizes — the job-2425 extraction-0/156 class) instead of a measured uc
identity. Three stop shapes, one defect:

  1. fresh walk: the first HTTP-classified win sets phase2_type="browser" and
     the phase-2 filter skips every browser rung — uc_residential is never
     POSTed;
  2. cache-skip walk: ``_walk(skip_to, skip_to + 1)`` tries ONLY the cached
     rung and the outer code skips restart/resume once method_1 exists;
  3. cache-skip restart walk: the cached rung FAILS, the cheap prefix wins,
     and method_1 short-circuits the resume — same never-uc outcome.

FIX: the walk evaluates the flip signal ONCE at start (exception-safe, None
fast on kill-switch/no-rows — byte-identical when it returns None) and, when
the walk ends with a non-uc winner while uc was never spent, spends
``uc_residential`` once more so its success/failure is measured:

  - uc FAILS → the walk completes with the fingerprint method as
    method_that_worked (the uc attempt rides the rung census);
  - uc SUCCEEDS → method_that_worked becomes the uc identity and the probe
    cache stores the FINAL (uc) winner;
  - bounded: one extra rung, shared max_steps budget, 404/429 semantics and
    the SCRAPER_UC_TRANSPORT kill switch untouched (rollback ladder-identical).

Harness: mirrors tests/test_wave92_sustained_probe.py's django-side pair
(``d_ladder_env`` / ``_d_fake_post``) for the walk plus
tests/test_wave93_site_history_flip.py's ``_install_fake_models`` sys.modules
fake for the seeded history — no real network, no DB markers needed (both
cache helpers are stubbed; the flip helper reads the fake ORM).

Run (SERIALIZED — never two concurrent pytest runs):
  docker compose exec -T django sh -c 'cd /app && PYTHONPATH=/app:/app/webapp \\
    PYTEST_TIMEOUT=240 python -m pytest tests/test_wave931_probe_walk.py -q'
"""

from __future__ import annotations

import os
import sys
import types
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django as _django  # noqa: E402

_django.setup()

from agents import graph as dj_graph  # noqa: E402
from agents import site_history as site_history  # noqa: E402
from agents.tools import probe_tools as dj_pt  # noqa: E402

FLIP_ENV = "SCRAPER_SITE_HISTORY_FLIP"

# A 2-label host so registrable_domain stays exactly this domain (no pooling).
DURL = "https://flipwalk.com/p/camino-20"

# Class-A measured-block rows (the yeti cascade shape): "testing cascade
# exhausted", no outage tokens, no discriminator suffix. created_at omitted →
# age-unbounded (the helper counts timestamp-less rows by design).
_CLASS_A_1 = (
    "Testing cascade exhausted after 3 tester cycles — the probe reached the "
    "site but no strategy passed (yeti-class measured crawl block)."
)
_CLASS_A_2 = (
    "Testing cascade exhausted after 2 tester cycles — every transport "
    "measured a sustained block on this domain."
)
FLIP_ROWS = [
    (DURL, "failed", _CLASS_A_1),
    ("https://flipwalk.com/c/bags", "failed", _CLASS_A_2),
]
OTHER_DOMAIN_ROWS = [
    ("https://othermart.com/bags", "failed", _CLASS_A_1),
    ("https://othermart.com/c/kids", "failed", _CLASS_A_2),
]


# ── fake scraper.models (tests/test_wave93_site_history_flip.py pattern) ───


class _FakeQS:
    # rows are (url, status, error_message[, created_at]) ordered id DESC
    _FIELD_INDEX = {"url": 0, "status": 1, "error_message": 2, "created_at": 3}

    def __init__(self, rows):
        self._rows = rows

    def order_by(self, *args, **kwargs):
        return self

    def values_list(self, *fields, flat=False):
        if flat:
            return [r[0] for r in self._rows]
        idxs = [self._FIELD_INDEX[f] for f in fields]
        return [tuple(r[i] if i < len(r) else None for i in idxs) for r in self._rows]


class _FakeObjects:
    def __init__(self, rows):
        self._rows = rows
        self.calls: list[dict] = []

    def filter(self, **kw):
        self.calls.append(kw)
        rows = self._rows
        if "url__icontains" in kw:
            rows = [r for r in rows if kw["url__icontains"] in (r[0] or "")]
        if "status" in kw:
            rows = [r for r in rows if r[1] == kw["status"]]
        return _FakeQS(rows)


def _install_fake_models(monkeypatch, rows) -> _FakeObjects:
    mgr = _FakeObjects(list(rows))
    fake_mod = types.ModuleType("scraper.models")
    fake_mod.ScrapeJob = types.SimpleNamespace(objects=mgr)
    monkeypatch.setitem(sys.modules, "scraper.models", fake_mod)
    return mgr


# ── django ladder harness (wave-92 S8 pattern) ─────────────────────────────

# a SUSTAINED fingerprint win as it arrives at django over /probe-single
# (wave-92 server shape: the success dict only exists after the sustain pass).
D_FP_SUSTAINED_WIN = {
    "success": True,
    "method": "fingerprint_chrome_none",
    "status_code": 200,
    "blocked": False,
    "body_length": 200_000,
    "title": "Shop",
    "needs_browser": False,
    "sustained_verify": True,
    "sustained_ok": True,
    "sustained_fail_reason": "",
    "sustained_fetches": 5,
    "sustained_status_codes": [200] * 5,
    "sustained_fetch_elapsed_s": [0.4] * 5,
}
# a SUSTAINED uc win (wave-93: the raised 300s wall lets N=5 fit)
D_UC_SUSTAINED_WIN = {
    "success": True,
    "method": "uc_residential",
    "status_code": 200,
    "blocked": False,
    "body_length": 185_000,
    "title": "Camino 20 Tote Bag | Example Outfitters",
    "needs_browser": True,
    "needs_uc": True,
    "sustained_verify": True,
    "sustained_ok": True,
    "sustained_fail_reason": "",
    "sustained_fetches": 5,
    "sustained_status_codes": [0] * 5,
    "sustained_fetch_elapsed_s": [19.0] * 5,
}
_D_FAIL = {"success": False, "status_code": 403, "blocked": True}


@pytest.fixture()
def walk_env(monkeypatch):
    """Unit-pure django ladder (wave-92 d_ladder_env parity) + flip-gate
    hygiene: captcha auto-clears, no cached method, uc transport ON, flip
    kill switch OFF, age bound default."""
    monkeypatch.setattr(
        dj_pt,
        "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.setattr(dj_pt, "_get_cached_method", lambda domain: None)
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
    monkeypatch.delenv(FLIP_ENV, raising=False)
    monkeypatch.delenv("SCRAPER_SITE_HISTORY_MAX_AGE_DAYS", raising=False)


def _d_resp(payload: dict, status: int = 200):
    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _d_fake_post(monkeypatch, responses: dict) -> list:
    calls: list[str] = []

    def fake_post(url, json=None, timeout=None):
        method = (json or {}).get("method", "?")
        calls.append(method)
        payload = responses.get(method)
        if payload is None:
            return _d_resp(dict(_D_FAIL))
        return _d_resp(dict(payload))

    monkeypatch.setattr(dj_pt.httpx, "post", fake_post)
    return calls


def _cache_saver_recorder(monkeypatch) -> list:
    saved: list = []
    monkeypatch.setattr(
        dj_pt,
        "_save_probe_cache",
        lambda domain, data: saved.append(data.get("method")),
    )
    return saved


def _walk(monkeypatch, walk_env, rows, responses) -> tuple[list, dict, list]:
    """One walk over the scripted ladder with the given history rows."""
    _install_fake_models(monkeypatch, rows)
    saved = _cache_saver_recorder(monkeypatch)
    calls = _d_fake_post(monkeypatch, responses)
    result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
    return calls, result, saved


# ═══════════════════════════════════════════════════════════════════════════
# The flip-aware walk
# ═══════════════════════════════════════════════════════════════════════════


class TestFlipAwareWalk:
    def test_flip_eligible_fp_sustained_win_spends_the_uc_rung(
        self, walk_env, monkeypatch
    ):
        """RED (shape 1 — fresh walk): a flip-eligible domain's walk must not
        stop at the first fingerprint sustained success — the uc rung is
        spent (POSTed) so its identity is measured."""
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert result.get("method") == "fingerprint_chrome_none"
        assert "uc_residential" in calls, (
            f"RED: the walk stopped at the fp win without ever POSTing "
            f"uc_residential (calls={calls}) — the derivation carries a "
            "fingerprint identity no flip can re-verify against"
        )
        assert calls.index("uc_residential") > calls.index("fingerprint_chrome_none"), (
            "the uc rung is spent AFTER the fp win (one more rung set)"
        )

    def test_uc_fail_keeps_the_fp_method_and_records_the_rung(
        self, walk_env, monkeypatch
    ):
        """The bounded outcome: uc is spent and FAILS → the walk still
        completes with the fingerprint method as method_that_worked (the uc
        evidence rides the rung census — methods_tried/rung_outcomes)."""
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert result.get("success") is True
        assert result.get("method") == "fingerprint_chrome_none", (
            "a failed uc spend never displaces the measured fp winner"
        )
        assert result.get("browser_method") in (None, "uc_residential")
        assert "uc_residential" in calls, (
            "RED: uc_residential never POSTed — the uc failure is unmeasured"
        )
        assert _saved == ["fingerprint_chrome_none"], (
            "the cache keeps the fp winner when uc failed (final result)"
        )

    def test_uc_win_promotes_the_uc_identity_everywhere(self, walk_env, monkeypatch):
        """uc SUSTAINED → method_that_worked becomes the uc identity, the
        browser_method carries it, and the probe cache stores the FINAL
        winner (uc), not the fp rung the walk short-circuited on."""
        calls, result, saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {
                "fingerprint_chrome_none": D_FP_SUSTAINED_WIN,
                "uc_residential": D_UC_SUSTAINED_WIN,
            },
        )
        assert "uc_residential" in calls, "RED: the uc rung was never spent"
        assert result.get("method") == "uc_residential", (
            "RED: the walk kept the fp identity even though uc SUSTAINED"
        )
        assert result.get("browser_method") == "uc_residential"
        assert result.get("http_method") == "fingerprint_chrome_none", (
            "the fp measurement stays recorded as the http option"
        )
        assert saved[-1] == "uc_residential", (
            "the cache stores the FINAL (uc) winner — the next walk skips "
            "straight to the uc identity (the fp intermediate write is the "
            "walk's own method_1 cache moment)"
        )

    def test_cache_skip_fp_win_still_spends_uc(self, walk_env, monkeypatch):
        """RED (shape 2 — cache-skip walk): a cached fingerprint method
        short-circuits the walk to ONE rung; on a flip-eligible domain the uc
        rung must still be spent after it wins."""
        monkeypatch.setattr(
            dj_pt,
            "_get_cached_method",
            lambda domain: {
                "method": "fingerprint_chrome_none",
                "needs_akamai_bypass": False,
            },
        )
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert calls[0] == "fingerprint_chrome_none"
        assert calls.count("fingerprint_chrome_none") == 1, (
            "the cached rung is sent exactly once (wave-71 skip contract)"
        )
        assert "uc_residential" in calls, (
            "RED: the cache-skip walk ended after the cached fp rung — uc "
            f"never measured (calls={calls})"
        )

    def test_cache_skip_restart_fp_win_still_spends_uc(self, walk_env, monkeypatch):
        """RED (shape 3 — cache-skip restart): the cached fp rung FAILS, the
        cheap prefix wins (direct_http), and the walk ends — the uc rung must
        still be spent on a flip-eligible domain."""
        monkeypatch.setattr(
            dj_pt,
            "_get_cached_method",
            lambda domain: {
                "method": "fingerprint_chrome_none",
                "needs_akamai_bypass": False,
            },
        )
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"direct_http": {**D_FP_SUSTAINED_WIN, "method": "direct_http"}},
        )
        assert calls[0] == "fingerprint_chrome_none", "pass 0 starts at the cached rung"
        assert result.get("method") == "direct_http"
        assert "uc_residential" in calls, (
            f"RED: the restart walk ended at the prefix win — uc never "
            f"measured (calls={calls})"
        )

    def test_walk_budget_respects_max_steps(self, walk_env, monkeypatch):
        """The shared budget bounds the flip follow-up: the intake check-site
        cap (max_steps) must not be silently extended by one uc launch."""
        _install_fake_models(monkeypatch, FLIP_ROWS)
        _cache_saver_recorder(monkeypatch)
        calls = _d_fake_post(
            monkeypatch, {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN}
        )
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0, max_steps=2)
        assert result.get("method") == "fingerprint_chrome_none"
        assert "uc_residential" not in calls, (
            "max_steps budget spent → no flip follow-up rung (bounded walk)"
        )


# ═══════════════════════════════════════════════════════════════════════════
# Byte-identity controls — the site_history helper returning None (or the uc
# kill switch) must leave the walk EXACTLY as today.
# ═══════════════════════════════════════════════════════════════════════════


class TestByteIdentityControls:
    def test_no_history_walk_stops_at_fp_exactly_as_today(self, walk_env, monkeypatch):
        """CONTROL (green today, must stay green): no history rows for this
        domain → flip signal None → the walk stops at the fp win with ZERO uc
        POSTs — today's exact shape."""
        calls, result, saved = _walk(
            monkeypatch,
            walk_env,
            OTHER_DOMAIN_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert "uc_residential" not in calls, (
            "non-flip-eligible walk must not lengthen: zero uc POSTs"
        )
        assert result.get("method") == "fingerprint_chrome_none"
        assert saved == ["fingerprint_chrome_none"]
        # today's stop shape: the phase-2 filter skips every browser rung —
        # only HTTP-family rungs were POSTed.
        assert all(c.startswith(("direct_http", "fingerprint_")) for c in calls), (
            f"today's walk never POSTs browser rungs after an fp win (got {calls})"
        )

    def test_kill_switch_uc_transport_walk_is_ladder_identical(
        self, walk_env, monkeypatch
    ):
        """CONTROL: SCRAPER_UC_TRANSPORT=0 → the flip follow-up never sends
        uc — the rollback is ladder-identical (wave-91 F5 parity)."""
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert "uc_residential" not in calls, (
            "kill switch ON → no uc POST even on a flip-eligible domain"
        )
        assert result.get("method") == "fingerprint_chrome_none"

    def test_flip_kill_switch_returns_the_walk_to_today(self, walk_env, monkeypatch):
        """CONTROL: SCRAPER_SITE_HISTORY_FLIP=0 → the helper returns None
        without the ORM and the walk is byte-identical (the documented
        rollback for the whole wave-93 flip layer)."""
        monkeypatch.setenv(FLIP_ENV, "0")
        mgr = _install_fake_models(monkeypatch, FLIP_ROWS)
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert mgr.calls == [], "flip kill switch → zero ORM queries"
        assert "uc_residential" not in calls
        assert result.get("method") == "fingerprint_chrome_none"


# ═══════════════════════════════════════════════════════════════════════════
# Derivation chain (wave-92 S8 mirror): what the flip walk's verdict does to
# _derive_strategy via check_accessibility's connectivity.
# ═══════════════════════════════════════════════════════════════════════════


class TestFlipWalkDerivationChain:
    def _walk_and_derive(self, monkeypatch, walk_env, responses: dict, rows=FLIP_ROWS):
        _install_fake_models(monkeypatch, rows)
        _cache_saver_recorder(monkeypatch)
        _d_fake_post(monkeypatch, responses)
        monkeypatch.setattr(dj_graph, "_persist_probe_summary", lambda *a, **k: None)
        state = {"job_id": 0, "url": DURL, "input_mode": "url_list"}
        cmd = dj_graph.check_accessibility(state, None)
        probe_result = cmd.update["probe_result"]
        conn = probe_result["connectivity"]
        analysis = dj_graph._derive_strategy(
            {"probe_result": probe_result, "url": DURL, "input_mode": "url_list"}
        )
        return conn, analysis["strategy"]

    def test_uc_fail_connectivity_keeps_the_fp_identity(self, walk_env, monkeypatch):
        """The spec's bounded outcome travels in connectivity: uc spent and
        FAILED → method_that_worked stays the measured fingerprint identity
        (no uc recipe manufactured from a FAILED uc rung)."""
        conn, _strategy = self._walk_and_derive(
            monkeypatch, walk_env, {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN}
        )
        assert conn["method_that_worked"] == "fingerprint_chrome_none"
        assert conn["sustained_ok"] is True

    def test_uc_fail_derivation_without_history_is_the_fp_strategy(
        self, walk_env, monkeypatch
    ):
        """CONTROL (flip derivation interplay): with NO site-history signal
        the FAILED-uc connectivity (fp identity) derives http_requests — the
        failed uc spend never leaks a uc recipe into the derivation. With the
        flip ARMED the wave-93 derivation flip owns the pick instead (it
        re-verifies uc on the next cycle by design)."""
        _conn, strategy = self._walk_and_derive(
            monkeypatch,
            walk_env,
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
            rows=OTHER_DOMAIN_ROWS,
        )
        assert strategy == "http_requests"

    def test_uc_win_derivation_carries_the_uc_identity(self, walk_env, monkeypatch):
        """The flip's whole point: uc SUSTAINED on a PX-class domain → the
        derivation's evidence is a measured uc identity (http_navigation with
        the stealth/anti-bot recipe), not the fp single-rung lie."""
        conn, strategy = self._walk_and_derive(
            monkeypatch,
            walk_env,
            {
                "fingerprint_chrome_none": D_FP_SUSTAINED_WIN,
                "uc_residential": D_UC_SUSTAINED_WIN,
            },
        )
        assert conn["method_that_worked"] == "uc_residential", (
            "RED: connectivity carried the fp identity — the uc win never traveled"
        )
        assert conn.get("needs_browser") is True
        assert strategy == "http_navigation", (
            "a measured uc identity derives the browser-backed strategy"
        )


# ═══════════════════════════════════════════════════════════════════════════
# The flip gate itself (wiring pins): exception-safe, kill-switch fast-lane.
# ═══════════════════════════════════════════════════════════════════════════


class TestFlipGateWiring:
    def test_flip_gate_consulted_by_the_walk(self, walk_env, monkeypatch):
        """RED (wiring): the walk consults the site-history flip signal at
        walk start — the seeded verdict is what arms the follow-up spend."""
        mgr = _install_fake_models(monkeypatch, FLIP_ROWS)
        _cache_saver_recorder(monkeypatch)
        _d_fake_post(monkeypatch, {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN})
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert mgr.calls, "RED: the walk never consulted the site-history flip gate"
        assert result.get("method") == "fingerprint_chrome_none"

    def test_db_guard_runtimeerror_degrades_to_byte_identical(
        self, walk_env, monkeypatch
    ):
        """A pytest-django DB-guard RuntimeError raised INSIDE the helper's
        query → caught → None → the walk behaves exactly as today (the
        documented [N3] contract: hostile environments degrade, never raise)."""
        mgr = _FakeObjects([])
        mgr.filter = lambda **kw: (_ for _ in ()).throw(
            RuntimeError("Database access not allowed")
        )
        fake_mod = types.ModuleType("scraper.models")
        fake_mod.ScrapeJob = types.SimpleNamespace(objects=mgr)
        monkeypatch.setitem(sys.modules, "scraper.models", fake_mod)
        _cache_saver_recorder(monkeypatch)
        calls = _d_fake_post(
            monkeypatch, {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN}
        )
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert "uc_residential" not in calls, "DB-guarded helper → byte-identical walk"
        assert result.get("method") == "fingerprint_chrome_none"

    def test_flip_signal_threshold_holds_for_the_walk_gate(self, walk_env, monkeypatch):
        """One block row is below MIN_BLOCK_JOBS → not flip-eligible → the
        walk stays byte-identical (the gate is the same helper, not a looser
        copy)."""
        calls, result, _saved = _walk(
            monkeypatch,
            walk_env,
            FLIP_ROWS[:1],
            {"fingerprint_chrome_none": D_FP_SUSTAINED_WIN},
        )
        assert site_history.site_history_flip_signal({"url": DURL}) is None
        assert "uc_residential" not in calls
        assert result.get("method") == "fingerprint_chrome_none"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
