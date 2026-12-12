"""[wave-92] sustained-fetch probe verification — server core (Build 1).

A probe tier may only be declared GOOD (become ``method_that_worked``
upstream) if it SUSTAINS: the same URL fetched N× consecutively (default 3
at wave-92; 5 with cap 10 since wave-93), incl. the initial, each passing
the rung's OWN single-shot success
predicate — no new detector anywhere. PX-class sites serve the first request
and block sustained crawling, so single-shot successes LIE (job 2425:
``fingerprint_chrome_none`` probed SUCCEEDED → strategy ``http_requests`` →
extraction 0/156; job 2427 lied one rung higher on
``fingerprint_chrome_residential``).

Surfaces (plan §4, docs/plans/wave92-sustained-probe-plan.md):
  S3/S4 — guard pins: kill-switch byte-identity + verify-on-success-only
          (written FIRST, pass against today's code; their RED pairing is
          delivered by S1/S2's implementation).
  S1/S2 — sustain driver + HTTP-rung wiring + the per-failure-class matrix.
  S5    — uc session-per-fetch (W91-11: never a 2nd uc_open in-session).
  S9/S13— knobs + injectable sleep + caller-budget contextvar.
  S10   — browser ctx reuse (ONE launch, N gotos).
  S7    — observability fields on success AND failure dicts.

Server-side only: server.py contracts are asserted against SOURCE (the
test_w4_w5 pattern — fastapi is absent in the django test image); probe.py
loads via the stub-package pattern (test_wave14/test_wave91). No real
network anywhere.

Run (SERIALIZED — never two concurrent pytest runs):
  cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 \\
    python -m pytest tests/test_wave92_sustained_probe.py -q
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import types
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE_PATH = os.path.join(ROOT, "browser_service", "probe.py")
SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")

# ── Build 2: the django-side pairs (S2/S6/S7/S8/S12) run in the same file,
# bootstrapped the test_wave71 way. Server-side tests never touch django.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django as _django  # noqa: E402

_django.setup()

from agents import graph as dj_graph  # noqa: E402
from agents.tools import probe_tools as dj_pt  # noqa: E402


# ── loaders (test_wave91 pattern) ──────────────────────────────────────────


def _load_probe():
    """Load probe.py without the real package __init__ (fastapi)."""
    pkg_name = "browser_service"
    saved_pkg = sys.modules.get(pkg_name)
    saved = {
        name: sys.modules.get(name)
        for name in (
            "browser_service.probe",
            "browser_service.config",
            "browser_service.capacity",
        )
    }
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [os.path.join(ROOT, "browser_service")]
    sys.modules[pkg_name] = pkg
    try:
        spec = importlib.util.spec_from_file_location("browser_service.probe", PROBE_PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["browser_service.probe"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved_pkg is not None:
            sys.modules[pkg_name] = saved_pkg
        else:
            sys.modules.pop(pkg_name, None)
        sys.modules.pop("browser_service.probe", None)
        for name, mod in saved.items():
            if mod is not None:
                sys.modules[name] = mod


probe = _load_probe()


def _server_src() -> str:
    with open(SERVER_PATH, encoding="utf-8") as fh:
        return fh.read()


# ── fixtures + content ─────────────────────────────────────────────────────

SUSTAIN_ENV = "SCRAPER_PROBE_SUSTAIN"
SUSTAIN_N_ENV = "SCRAPER_PROBE_SUSTAIN_N"
SUSTAIN_DELAY_ENV = "SCRAPER_PROBE_SUSTAIN_DELAY_S"
SUSTAIN_BUDGET_ENV = "SCRAPER_PROBE_SUSTAIN_BUDGET_S"

_FILLER = ("<p>Durable granite-gray fabric with a compression-molded shell, "
           "weatherproof zipper, and a lifetime warranty. </p>")


def _page_html(title: str, marker: str = "") -> str:
    body = f"<h1>{title}</h1><span>{marker}</span>" + _FILLER * 60
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body>{body}</body></html>"
    )


CLEAN_HTML = _page_html("Camino 20 Tote Bag | Example Outfitters")
# measured-block body: PX markers + an Akamai signal so the S2 matrix can
# prove needs_akamai_bypass is copied from the FAILING fetch via
# _detect_akamai (probe.py:2185-2200 — "akamai_beacon" is one of its
# head-signals), distinct from the rung's own block classifier.
BLOCK_HTML = _page_html(
    "Attention Required",
    marker="px-captcha unusual activity press & hold akamai_beacon",
)
NOT_FOUND_HTML = _page_html("Page Not Found | Example Outfitters")
# 404 whose BODY trips the block classifier ("just a moment" is one of
# _classify_block's captcha markers) — the S2 precedence row.
BLOCK_SHAPED_404_HTML = _page_html(
    "Please wait...", marker="just a moment — checking your browser"
)
STATUS_500_HTML = _page_html("Internal Server Error")

URL = "https://example.com/p/camino-20"
LISTING_URL = "https://www.example.com/personalized-books/kids/age/0-3"

# ── baseline single-shot key-sets, captured from TODAY's code BEFORE any
# wave-92 production change (plan §9 step 1 / §4 S3). Literal, so any drift
# (a new key leaking into the single-shot path) fails the pin.
_DIRECT_SUCCESS_KEYS = frozenset({
    "success", "method", "proxy_tier", "status_code", "title", "body_length",
    "body_text", "needs_browser", "blocked", "jsonld", "meta",
    "selector_results", "error", "spa_detected", "spa_framework",
    "item_link_count",
})
_DIRECT_REJECT_KEYS = frozenset({
    "success", "method", "proxy_tier", "status_code", "title", "body_length",
    "body_text", "needs_browser", "blocked", "jsonld", "meta",
    "selector_results", "error",
})
_FP_SUCCESS_KEYS = _DIRECT_SUCCESS_KEYS | {"fingerprint_profile"}
_FP_REJECT_KEYS = _DIRECT_REJECT_KEYS | {"fingerprint_profile"}
_PW_SUCCESS_KEYS = frozenset({
    "success", "method", "proxy_tier", "status_code", "title", "body_length",
    "body_text", "needs_browser", "blocked", "jsonld", "meta",
    "selector_results", "error",
})
_CLOAK_SUCCESS_KEYS = _PW_SUCCESS_KEYS | {"needs_stealth"}
_UC_SUCCESS_KEYS = frozenset({
    "success", "method", "proxy_tier", "title", "body_length", "body_text",
    "needs_browser", "needs_stealth", "needs_uc", "blocked",
    "needs_akamai_bypass", "jsonld", "meta", "selector_results", "error",
})


@pytest.fixture(autouse=True)
def _clean_sustain_env(monkeypatch):
    """Prod-default env for every test (switch on, N default 5 since
    wave-93, delay 1.5, auto budget); the captured-html side-channel resets
    around each test."""
    for name in (SUSTAIN_ENV, SUSTAIN_N_ENV, SUSTAIN_DELAY_ENV, SUSTAIN_BUDGET_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(probe.UC_TRANSPORT_ENV, raising=False)
    probe._render_captured_html = ""
    yield
    probe._render_captured_html = ""


@pytest.fixture()
def sleep_recorder(monkeypatch):
    """Records _sustain_sleep calls instead of stalling (S9 injectable
    sleep). Guarded by hasattr so the S3/S4 guard pins also pass against
    pre-wave-92 code, where the indirection does not exist yet."""
    calls: list = []

    def _rec(seconds):
        calls.append(seconds)

    if hasattr(probe, "_sustain_sleep"):
        monkeypatch.setattr(probe, "_sustain_sleep", _rec)
    yield calls


# ── transport seams ────────────────────────────────────────────────────────


class _ScriptCursor:
    """Shared fetch cursor: a fresh transport object per fetch (the real
    semantics — new httpx client / curl session each time) but ONE script
    position across all of them."""

    def __init__(self, script):
        self.script = list(script)
        self.i = 0

    def next(self):
        entry = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        return entry


class _ScriptedHttpx:
    """httpx.Client seam: scripted (status, html) per get; last repeats."""

    def __init__(self, cursor, calls, on_fetch=None):
        self._cursor = cursor
        self._calls = calls
        self._on_fetch = on_fetch

    def get(self, url, **_kw):
        if self._on_fetch is not None:
            self._on_fetch(self._cursor.i)
        entry = self._cursor.next()
        self._calls.append(entry[0])
        return SimpleNamespace(status_code=entry[0], text=entry[1])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _arm_direct_http(monkeypatch, script, on_fetch=None):
    calls: list = []
    cursor = _ScriptCursor(script)

    def _factory(**_kw):
        return _ScriptedHttpx(cursor, calls, on_fetch)

    monkeypatch.setattr("httpx.Client", _factory)
    return calls


class _ScriptedCurlSession:
    def __init__(self, cursor, calls, on_fetch=None):
        self._cursor = cursor
        self._calls = calls
        self._on_fetch = on_fetch

    def get(self, url, timeout=None):
        if self._on_fetch is not None:
            self._on_fetch(self._cursor.i)
        entry = self._cursor.next()
        self._calls.append(entry[0])
        return SimpleNamespace(status_code=entry[0], text=entry[1])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _arm_fingerprint(monkeypatch, script, on_fetch=None):
    calls: list = []
    cursor = _ScriptCursor(script)

    def _factory(profile, proxy_url, timeout):
        return _ScriptedCurlSession(cursor, calls, on_fetch)

    monkeypatch.setattr(probe, "_fingerprint_session", _factory)
    return calls


# ── browser-rung seam (playwright/cloak): fake ctx + scripted gotos ────────


class _ScriptedPage:
    def __init__(self, script, gotos, on_fetch=None):
        self._script = list(script)
        self._gotos = gotos
        self._on_fetch = on_fetch
        self._i = 0

    def goto(self, url, wait_until="domcontentloaded", timeout=0):
        if self._on_fetch is not None:
            self._on_fetch(self._i)
        self._gotos.append(url)
        entry = self._script[min(self._i, len(self._script) - 1)]
        self._i += 1
        if isinstance(entry, Exception):
            raise entry
        status, html = entry
        return SimpleNamespace(status=status)

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, script):
        return ""


def _arm_browser_rung(monkeypatch, script, method="playwright", on_fetch=None):
    """Fake the shared browser-launch seam used by _try_playwright/_try_cloak.

    ONE ctx whose page scripts one (status, html) per goto (last repeats) or
    raises. Returns (launches, gotos) recorders. The per-fetch html flows
    through _settle_past_challenge (stubbed per call, same order as gotos).
    """
    launches: list = []
    gotos: list = []
    settle_reads: list = []
    page = _ScriptedPage(script, gotos, on_fetch)

    def _launch(**_kw):
        launches.append(_kw.get("method"))
        return SimpleNamespace(page=page, close=lambda: None)

    def _settle(_page):
        entry = script[min(page._i - 1 if page._i else 0, len(script) - 1)]
        if isinstance(entry, Exception):
            return ""
        settle_reads.append(entry[1])
        return entry[1]

    monkeypatch.setattr(probe, "_launch_page", _launch)
    monkeypatch.setattr(probe, "_settle_past_challenge", _settle)
    monkeypatch.setattr(probe, "_safe_title", lambda _page: "Camino 20 Tote")
    import src.page_analysis as _pa

    monkeypatch.setattr(_pa, "run_selector_tests", lambda _page: {"sel": 1})
    return launches, gotos


# ── uc seam (test_wave91 _arm_uc_rung pattern; SB planted via sys.modules) ──


class _FakeSB:
    """Minimal SeleniumBase SB context manager for the uc seam."""

    source_html = CLEAN_HTML
    title_text = "Camino 20 Tote Bag | Example Outfitters"
    instances: list = []
    clock_advance = None  # set by tests that drive a fake clock
    # when non-empty: one scripted page consumed per get_page_source call
    # (class-level, in fetch order); falls back to source_html afterwards.
    source_script: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.opens: list = []
        self.reconnect_time = None
        self.captcha_calls = 0
        self.quit_called = False
        _FakeSB.instances.append(self)
        self.driver = SimpleNamespace(
            service=SimpleNamespace(process=SimpleNamespace(pid=424242)),
            quit=self._quit,
        )

    def _quit(self):
        self.quit_called = True

    def uc_open_with_reconnect(self, url, reconnect_time=4):
        self.opens.append(url)
        self.reconnect_time = reconnect_time
        if _FakeSB.clock_advance is not None:
            _FakeSB.clock_advance(19.0)  # one measured fetch-1 cost per session

    def uc_gui_handle_captcha(self):
        self.captcha_calls += 1

    def get_page_source(self):
        if _FakeSB.source_script:
            return _FakeSB.source_script.pop(0)
        return _FakeSB.source_html

    def get_title(self):
        return _FakeSB.title_text

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _arm_uc_rung(monkeypatch, html):
    """Point every uc rung dependency at fakes; SB planted via sys.modules."""
    _FakeSB.instances.clear()
    _FakeSB.source_script = []
    _FakeSB.source_html = html
    monkeypatch.setattr(probe, "_proxy_tier_configured", lambda tier: True)
    monkeypatch.setattr(probe, "_cgroup_memory_ratio", lambda: 0.10)
    monkeypatch.setattr(probe, "probe_slots_available", lambda: True)
    monkeypatch.setattr(probe, "get_relay_port", lambda: 45679)
    monkeypatch.setattr(probe, "UC_SETTLE_BUDGET_S", 0.3)
    monkeypatch.setattr(probe, "_UC_SETTLE_POLL_S", 0.05)
    fake_module = types.ModuleType("seleniumbase")
    fake_module.SB = _FakeSB
    monkeypatch.setitem(sys.modules, "seleniumbase", fake_module)


# ═══════════════════════════════════════════════════════════════════════════
# S3 — kill switch off = byte-identical single-shot (GUARD PIN; passes
# against today's code; its RED pairing is delivered by S1/S2's impl).
# ═══════════════════════════════════════════════════════════════════════════


class TestS3KillSwitchByteIdentity:
    def test_direct_http_single_shot_untouched(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        calls = _arm_direct_http(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_direct_http(URL, timeout=10)
        assert out is not None and out["success"] is True
        assert calls == [200], "kill switch off → exactly ONE fetch"
        assert set(out.keys()) == set(_DIRECT_SUCCESS_KEYS)
        assert sleep_recorder == [], "no sleep on the single-shot path"

    def test_fingerprint_single_shot_untouched(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        calls = _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=10)
        assert out is not None and out["success"] is True
        assert calls == [200], "kill switch off → exactly ONE fetch"
        assert set(out.keys()) == set(_FP_SUCCESS_KEYS)
        assert sleep_recorder == []

    def test_playwright_single_shot_untouched(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        launches, gotos = _arm_browser_rung(
            monkeypatch, [(200, CLEAN_HTML)], method="playwright"
        )
        out = probe._try_playwright(URL, "none", timeout=10)
        assert out is not None and out["success"] is True
        assert len(launches) == 1 and gotos == [URL], "ONE launch, ONE goto"
        assert set(out.keys()) == set(_PW_SUCCESS_KEYS)
        assert sleep_recorder == []

    def test_cloak_single_shot_untouched(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        launches, gotos = _arm_browser_rung(
            monkeypatch, [(200, CLEAN_HTML)], method="cloak"
        )
        out = probe._try_cloak(URL, "none", timeout=10)
        assert out is not None and out["success"] is True
        assert len(launches) == 1 and gotos == [URL]
        assert set(out.keys()) == set(_CLOAK_SUCCESS_KEYS)
        assert sleep_recorder == []

    def test_uc_single_shot_untouched(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        out = probe._try_uc_residential(URL, "residential", timeout=10)
        assert out is not None and out["success"] is True
        assert len(_FakeSB.instances) == 1, "kill switch off → ONE SB session"
        assert _FakeSB.instances[0].opens == [URL]
        assert set(out.keys()) == set(_UC_SUCCESS_KEYS)
        assert sleep_recorder == []


# ═══════════════════════════════════════════════════════════════════════════
# S4 — verify-on-success-only (GUARD PIN): a rung failing its initial gate
# pays ZERO extra fetches, zero sleeps, byte-identical failure dict.
# ═══════════════════════════════════════════════════════════════════════════


class TestS4FailFastZeroExtra:
    def test_direct_http_initial_reject_makes_one_fetch(self, monkeypatch, sleep_recorder):
        calls = _arm_direct_http(monkeypatch, [(403, NOT_FOUND_HTML)])
        out = probe._try_direct_http(URL, timeout=10)
        assert out is not None and out["success"] is False
        assert calls == [403], "initial gate failed → NO refetches"
        assert set(out.keys()) == set(_DIRECT_REJECT_KEYS)
        assert sleep_recorder == [], "no sleeps on the fail-fast path"

    def test_fingerprint_initial_reject_makes_one_fetch(self, monkeypatch, sleep_recorder):
        calls = _arm_fingerprint(monkeypatch, [(403, NOT_FOUND_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=10)
        assert out is not None and out["success"] is False
        assert calls == [403]
        assert set(out.keys()) == set(_FP_REJECT_KEYS)
        assert sleep_recorder == []

    def test_uc_initial_block_makes_one_session(self, monkeypatch, sleep_recorder):
        _arm_uc_rung(monkeypatch, BLOCK_HTML)
        out = probe._try_uc_residential(URL, "residential", timeout=10)
        assert out is not None and out["success"] is False
        assert out["blocked"] is True
        assert len(_FakeSB.instances) == 1, "blocked page → NO second session"
        assert sleep_recorder == []


# ═══════════════════════════════════════════════════════════════════════════
# S1 — sustained GOOD only after N passes (RED: today the seam is called
# once and the success dict carries no sustained_fetches).
# ═══════════════════════════════════════════════════════════════════════════


_FAILURE_SHAPE_KEYS = frozenset({
    "success", "method", "proxy_tier", "status_code", "title", "body_length",
    "needs_browser", "blocked", "jsonld", "meta", "selector_results", "error",
})
_SUSTAIN_FIELD_KEYS = frozenset({
    "sustained_verify", "sustained_fetches", "sustained_ok",
    "sustained_fail_reason", "sustained_status_codes",
    "sustained_fetch_elapsed_s",
})


class TestS1SustainedGoodOnly:
    def test_fingerprint_sustains_default_n(self, monkeypatch, sleep_recorder):
        """[wave-93 retarget] the DEFAULT sustain count is 5 total fetches
        (was 3 at wave-92); SCRAPER_PROBE_SUSTAIN_N=3 reproduces wave-92."""
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        calls = _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert out is not None and out["success"] is True
        assert out["sustained_fetches"] == 5, "TOTAL fetches incl. initial"
        assert out["sustained_ok"] is True
        assert out["sustained_verify"] is True
        assert out["sustained_fail_reason"] == ""
        assert out["sustained_status_codes"] == [200] * 5
        assert len(out["sustained_fetch_elapsed_s"]) == 5
        assert calls == [200] * 5, "initial + 4 refetches"
        assert sleep_recorder == [0.0] * 4, "four inter-fetch sleeps, injected"

    def test_direct_http_sustains_default_n(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        calls = _arm_direct_http(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_direct_http(URL, timeout=10)
        assert out is not None and out["success"] is True
        assert out["sustained_fetches"] == 5
        assert out["sustained_ok"] is True
        assert calls == [200] * 5
        # single-shot key set is PRESERVED and extended (additive-safe)
        assert set(out.keys()) == set(_DIRECT_SUCCESS_KEYS) | set(_SUSTAIN_FIELD_KEYS)

    def test_success_dict_contents_from_last_fetch(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        fresh = _page_html("Camino 20 Tote Bag | Example Outfitters — v2")
        _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML), (200, fresh)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert out is not None and out["success"] is True
        assert out["title"] == "Camino 20 Tote Bag | Example Outfitters — v2", (
            "success contents from the LAST fetch (freshest)"
        )


# ═══════════════════════════════════════════════════════════════════════════
# S2 — mid-sequence failure → PER-CLASS honest blocked, tier FAILS.
# (RED: today [pass, block] returns the lying success dict.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS2PerClassFailureMatrix:
    def _run_fp(self, monkeypatch, script, on_fetch=None):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        calls = _arm_fingerprint(monkeypatch, script, on_fetch=on_fetch)
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        return out, calls

    def test_measured_block_honest_blocked_and_akamai_copied(self, monkeypatch):
        out, calls = self._run_fp(
            monkeypatch, [(200, CLEAN_HTML), (403, BLOCK_HTML)]
        )
        assert out is not None and out["success"] is False, (
            "a measured mid-sustain block must FAIL the tier (today: lying success)"
        )
        assert out["blocked"] is True, "a measured block IS a block"
        assert out["sustained_fail_reason"] == "blocked"
        assert out["needs_akamai_bypass"] is True, (
            "copied from the FAILING fetch via _detect_akamai (akamai_beacon)"
        )
        assert out["status_code"] == 403, "the failing fetch's observed status"
        assert out["sustained_fetches"] == 2
        assert out["sustained_status_codes"] == [200, 403]
        assert out["sustained_ok"] is False
        assert calls == [200, 403]

    def test_transport_exception_not_a_block(self, monkeypatch):
        def _boom(i):
            if i == 1:
                raise RuntimeError("session died mid-sequence")

        out, calls = self._run_fp(
            monkeypatch, [(200, CLEAN_HTML), (0, "")], on_fetch=_boom
        )
        assert out is not None and out["success"] is False
        assert out["blocked"] is False, "a probe failure is NOT a measured block"
        assert out["sustained_fail_reason"] == "transport"
        assert set(out.keys()) == (
            set(_FAILURE_SHAPE_KEYS)
            | {"fingerprint_profile"}
            | set(_SUSTAIN_FIELD_KEYS)
        ), "the _failure_result DICT SHAPE (never the helper verbatim)"
        assert out["status_code"] == 0

    def test_refetch_404_scrubs_top_level_status(self, monkeypatch):
        out, calls = self._run_fp(
            monkeypatch, [(200, CLEAN_HTML), (404, NOT_FOUND_HTML)]
        )
        assert out is not None and out["success"] is False
        assert out["blocked"] is False, "a missing page is not a block (wave-21 T4)"
        assert out["sustained_fail_reason"] == "refetch_not_found"
        assert out["status_code"] == 200, (
            "TOP-LEVEL status scrubbed to the last non-404 status (the initial "
            "200) — the untouched django 404 gate must never see the refetch 404"
        )
        assert out["sustained_status_codes"] == [200, 404], (
            "the ONLY place the mid-sustain 404 is recorded"
        )

    def test_refetch_404_status_outranks_block_classifier(self, monkeypatch):
        # A styled/SPA 404 shell trips BLOCK_PATTERNS; the 404-STATUS rule must
        # take PRECEDENCE over the block classifier for REFETCHES (§3c) — a
        # mis-classified "blocked" 404 would re-open the terminal not_found arm.
        out, calls = self._run_fp(
            monkeypatch, [(200, CLEAN_HTML), (404, BLOCK_SHAPED_404_HTML)]
        )
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "refetch_not_found", (
            "404-status outranks the block classifier for refetches"
        )
        assert out["blocked"] is False
        assert out["status_code"] == 200
        assert out["sustained_status_codes"] == [200, 404]

    def test_other_non_block_status_class(self, monkeypatch):
        out, calls = self._run_fp(
            monkeypatch, [(200, CLEAN_HTML), (500, STATUS_500_HTML)]
        )
        assert out is not None and out["success"] is False
        assert out["blocked"] is False, "server noise is not a block"
        assert out["sustained_fail_reason"] == "status"
        assert out["status_code"] == 500
        assert out["sustained_status_codes"] == [200, 500]

    def test_direct_http_measured_block_matrix(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        calls = _arm_direct_http(monkeypatch, [(200, CLEAN_HTML), (403, BLOCK_HTML)])
        out = probe._try_direct_http(URL, timeout=10)
        assert out is not None and out["success"] is False
        assert out["blocked"] is True
        assert out["sustained_fail_reason"] == "blocked"
        assert out["needs_akamai_bypass"] is True
        assert calls == [200, 403]


# ═══════════════════════════════════════════════════════════════════════════
# S10 — browser ctx reuse: ONE _launch_page for all N fetches, N gotos on
# the SAME ctx (the crawl model of the generated navigation scrapers —
# launch once, paginate). ctx death mid-sequence is an honest transport
# failure. (RED: today 1 launch + 1 goto, no sustained keys.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS10BrowserCtxReuse:
    def test_playwright_one_launch_n_gotos_same_ctx(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        launches, gotos = _arm_browser_rung(
            monkeypatch, [(200, CLEAN_HTML)], method="playwright"
        )
        out = probe._try_playwright(URL, "none", timeout=10)
        assert out is not None and out["success"] is True
        assert len(launches) == 1, "ONE _launch_page for all N fetches"
        assert gotos == [URL] * 5, "N gotos on the SAME ctx (today: 1 goto)"
        assert out["sustained_fetches"] == 5
        assert out["sustained_ok"] is True
        assert sleep_recorder == [0.0] * 4

    def test_cloak_one_launch_n_gotos_same_ctx(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        launches, gotos = _arm_browser_rung(
            monkeypatch, [(200, CLEAN_HTML)], method="cloak"
        )
        out = probe._try_cloak(URL, "none", timeout=10)
        assert out is not None and out["success"] is True
        assert len(launches) == 1
        assert gotos == [URL] * 5
        assert out["sustained_fetches"] == 5
        assert out["sustained_ok"] is True
        assert set(out.keys()) == set(_CLOAK_SUCCESS_KEYS) | set(_SUSTAIN_FIELD_KEYS)

    def test_ctx_death_on_second_goto_is_transport(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        launches, gotos = _arm_browser_rung(
            monkeypatch,
            [(200, CLEAN_HTML), RuntimeError("ctx died mid-sequence")],
            method="playwright",
        )
        out = probe._try_playwright(URL, "none", timeout=10)
        assert out is not None and out["success"] is False
        assert out["blocked"] is False, "a ctx death is NOT a measured block"
        assert out["sustained_fail_reason"] == "transport"
        assert out["sustained_fetches"] == 2
        assert out["sustained_status_codes"] == [200, 0]
        assert set(out.keys()) == set(_FAILURE_SHAPE_KEYS) | set(_SUSTAIN_FIELD_KEYS)


# ── fake clock + caller-budget contextvar (S5 budget cases / S9 / S13) ─────


class _FakeClock:
    """Replaces probe.time for driver tests; advance() drives the wall."""

    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def advance(self, dt):
        self.now += dt


@pytest.fixture()
def caller_budget():
    """Set/reset the sustain caller-budget contextvar (the S13 seam the
    server worker sets INSIDE the executor thread)."""
    holder = {}

    def _set(value):
        holder["token"] = probe.sustain_caller_budget_s.set(float(value))

    yield _set
    if "token" in holder:
        probe.sustain_caller_budget_s.reset(holder["token"])


# ═══════════════════════════════════════════════════════════════════════════
# S5 — uc sustain = a NEW complete SB session + relay PER fetch, never a
# 2nd uc_open in-session (W91-11); capacity re-checked per fetch.
# (RED: today 1 session, no sustained keys.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS5UcSessionPerFetch:
    def test_session_per_fetch_at_default_n(self, monkeypatch, sleep_recorder):
        """[wave-93 retarget] the default is N=5 (was 3 at wave-92); the
        session-per-fetch shape is unchanged."""
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        capacity_calls: list = []
        monkeypatch.setattr(
            probe,
            "_uc_capacity_available",
            lambda: capacity_calls.append(1) or True,
        )
        hooks: list = []
        out = probe._try_uc_residential(
            URL, "residential", timeout=60,
            launch_hook=lambda ctx: hooks.append(ctx),
        )
        assert out is not None and out["success"] is True
        assert len(_FakeSB.instances) == 5, "a NEW complete SB session per fetch"
        for sb in _FakeSB.instances:
            assert sb.opens == [URL], "no instance opened twice (W91-11)"
        assert len(capacity_calls) == 5, "capacity gate consulted per fetch"
        assert len(hooks) == 5 and all(
            h.root_pid == 424242 for h in hooks
        ), "orphan-hygiene pid captured per session (F9)"
        assert out["sustained_fetches"] == 5
        assert out["sustained_ok"] is True
        assert out["sustained_status_codes"] == [0] * 5, (
            "uc entries 0 — no status by design"
        )
        assert set(out.keys()) == set(_UC_SUCCESS_KEYS) | set(_SUSTAIN_FIELD_KEYS)
        assert sleep_recorder == [0.0] * 4

    def test_mid_sustain_block_honest_and_d12_preserved(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        _arm_uc_rung(monkeypatch, BLOCK_HTML)
        _FakeSB.source_script = [CLEAN_HTML]  # fetch 1 clean, fetch 2 blocked
        out = probe._try_uc_residential(URL, "residential", timeout=60)
        assert out is not None and out["success"] is False
        assert out["blocked"] is True, "a measured uc block IS a block"
        assert out["sustained_fail_reason"] == "blocked"
        assert out["needs_akamai_bypass"] is False, "D12 — never from uc"
        assert out["needs_uc"] is True, "the uc-shaped failure dict"
        assert len(_FakeSB.instances) == 2
        assert out["sustained_status_codes"] == [0, 0]

    def test_capacity_refusal_mid_sustain(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        seq = [True, False]  # fetch 1 passes, fetch 2 refused
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        monkeypatch.setattr(probe, "_uc_capacity_available", lambda: seq.pop(0))
        out = probe._try_uc_residential(URL, "residential", timeout=60)
        assert out is not None and out["success"] is False
        assert out["blocked"] is False, "a capacity refusal is not a block"
        assert out["sustained_fail_reason"] == "capacity"
        assert len(_FakeSB.instances) == 1, "no hammering after refusal"


class TestS5UcBudgetFitAndFloor:
    def test_fit_case_three_sessions_under_ladder_budget(self, monkeypatch, caller_budget):
        """90s-ladder shape: 3×~19s + delays ≈ 60s < 90−10 → all 3 run.

        [wave-93] N pinned to the wave-92 value 3 — this pin's intent is the
        90s-ladder BUDGET MATH, not the default count (the default moved to
        5, and its fit under the RAISED walls is wave-93's own file)."""
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        monkeypatch.setenv(SUSTAIN_N_ENV, "3")
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        _FakeSB.clock_advance = clock.advance
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        caller_budget(90)
        try:
            out = probe._try_uc_residential(URL, "residential", timeout=60)
        finally:
            _FakeSB.clock_advance = None
        assert out is not None and out["success"] is True
        assert out["sustained_fetches"] == 3
        assert len(_FakeSB.instances) == 3, "the fit case runs every session"
        assert out["sustained_fetch_elapsed_s"][0] > 18, (
            "fetch 1's cost is INSIDE the subtraction (sustained_fetch_"
            "elapsed_s[0] is the receipt)"
        )
        assert sum(out["sustained_fetch_elapsed_s"]) < 80, (
            "3×~19s + delays ≈ 60s fits caller_budget 90 − margin 10"
        )

    def test_floor_case_budget_gone_before_fetch_2(self, monkeypatch, caller_budget):
        """§3c LOOP-ENTRY floor: uc fetch 1 (19s) against a 30s caller
        budget → cap = 30 − 19 − 10 = 1s → the tier FAILS HONESTLY with only
        the initial fetch recorded — NEVER the single-shot success dict."""
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        _FakeSB.clock_advance = clock.advance
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        caller_budget(30)
        try:
            out = probe._try_uc_residential(URL, "residential", timeout=60)
        finally:
            _FakeSB.clock_advance = None
        assert out is not None and out["success"] is False, (
            "unproven ≠ GOOD — never the single-shot success dict"
        )
        assert out["blocked"] is False
        assert out["sustained_fail_reason"] == "budget"
        assert out["sustained_fetches"] == 1, "the initial fetch only"
        assert out["sustained_ok"] is False
        assert len(_FakeSB.instances) == 1, "NO second session launches"
        assert set(out.keys()) == (
            (set(_FAILURE_SHAPE_KEYS) - {"status_code"})
            | {"needs_browser", "needs_stealth", "needs_uc",
               "needs_akamai_bypass"}
            | set(_SUSTAIN_FIELD_KEYS)
        ), "the _failure_result shape, uc flavor (no status_code by design)"


# ═══════════════════════════════════════════════════════════════════════════
# S9 — knobs N/delay/budget, injectable sleep, malformed-value tolerance.
# (The call-time readers shipped with the S1 driver, so the knob behavior
# assertions here double as pins; their RED pairing was consumed there.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS9Knobs:
    def _run_fp(self, monkeypatch, caller=None, delay="0"):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, delay)
        calls = _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML)])
        return probe._try_fingerprint(URL, "none", profile="chrome", timeout=20), calls

    def test_n_two_makes_two_fetches(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_N_ENV, "2")
        out, calls = self._run_fp(monkeypatch)
        assert out["success"] is True
        assert out["sustained_fetches"] == 2
        assert calls == [200, 200], "N=2 → 2 fetches, not 3"

    def test_n_clamped_to_ten(self, monkeypatch):
        """[wave-93] the cost-bound clamp moved 5 → 10."""
        monkeypatch.setenv(SUSTAIN_N_ENV, "15")
        out, calls = self._run_fp(monkeypatch)
        assert out["sustained_fetches"] == 10, "cost bound: clamp to ≤10"
        assert calls == [200] * 10

    def test_malformed_n_falls_back_to_default_five(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_N_ENV, "abc")
        out, calls = self._run_fp(monkeypatch)
        assert out["sustained_fetches"] == 5
        assert calls == [200] * 5

    def test_n_below_two_is_single_shot(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_N_ENV, "1")
        out, calls = self._run_fp(monkeypatch)
        assert out["success"] is True
        assert calls == [200], "N<2 → single-shot"
        assert "sustained_fetches" not in out

    def test_delay_honored_via_injected_sleep(self, monkeypatch, sleep_recorder):
        out, calls = self._run_fp(monkeypatch, delay="0.75")
        assert out["sustained_fetches"] == 5
        assert sleep_recorder == [0.75] * 4, "inter-fetch delay via the seam"

    def test_malformed_delay_falls_back_to_default(self, monkeypatch, sleep_recorder):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "abc")
        out, calls = self._run_fp(monkeypatch, delay="zzz")
        assert out["sustained_fetches"] == 5
        assert sleep_recorder == [1.5] * 4, "malformed delay → default 1.5"

    def test_budget_floor_at_loop_entry_positive_but_infeasible(
        self, monkeypatch, caller_budget
    ):
        # cap = 21 − 10 − 10 = 1s: positive but below one feasible refetch
        # (delay 0 + min refetch 2s) → honest budget failure at entry.
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        calls = _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML)], on_fetch=lambda i: clock.advance(10.0)
        )
        caller_budget(21)
        try:
            out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        finally:
            caller_budget(0)
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "budget"
        assert out["sustained_fetches"] == 1
        assert calls == [200], "no refetch when the cap cannot fit one"

    def test_budget_expiry_mid_sequence(self, monkeypatch, caller_budget):
        monkeypatch.setenv(SUSTAIN_N_ENV, "5")
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        calls = _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML)], on_fetch=lambda i: clock.advance(20.0)
        )
        caller_budget(80)  # cap = 80 − 20 − 10 = 50 → fetches 2..4 fit, 5th not
        try:
            out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        finally:
            caller_budget(0)
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "budget"
        assert out["sustained_fetches"] == 4, "3 passes recorded, 5th unfunded"
        assert out["sustained_ok"] is False, "unproven ≠ GOOD"
        assert calls == [200] * 4

    def test_refetch_killed_by_budget_timeout_is_budget_not_transport(
        self, monkeypatch, caller_budget
    ):
        # fetch 1 advances 10 → cap = 30 − 10 − 10 = 10 → per-fetch timeout =
        # min(rung_timeout 20, remaining 10) = 10 < 20 → budget-derived; the
        # refetch burns that wall then dies → the honest class is budget.
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)

        def _on_fetch(i):
            clock.advance(10.1 if i == 1 else 10.0)
            if i == 1:
                raise RuntimeError("killed at the budget wall")

        calls = _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML), (0, "")], on_fetch=_on_fetch
        )
        caller_budget(30)
        try:
            out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        finally:
            caller_budget(0)
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "budget", (
            "the kill was budget-derived — the honest class is budget"
        )
        assert out["blocked"] is False

    def test_transport_death_under_full_timeout_is_transport(self, monkeypatch):
        # CONTROL for the budget heuristic: the same raise with the rung's
        # full timeout (no caller budget → 85s fallback never binds) is a
        # transport death, not a budget kill.
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")

        def _die_second(i):
            if i == 1:
                raise RuntimeError("session died")

        calls = _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML), (0, "")], on_fetch=_die_second
        )
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "transport"


# ═══════════════════════════════════════════════════════════════════════════
# S13 — budget safety vs caller deadline: the cap DERIVES from the caller's
# budget (contextvar), never a constant; explicit values only tighten; the
# four server endpoints set the var INSIDE their executor worker with a
# token+finally reset (server.py contracts asserted against SOURCE — fastapi
# is absent in the django test image). (RED: today server.py has no wrapper.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS13BudgetDerivation:
    def test_auto_cap_derives_from_caller_budget_not_constant(self, monkeypatch):
        monkeypatch.delenv(SUSTAIN_BUDGET_ENV, raising=False)
        assert probe._sustain_budget_s(60, 2) == 48, (
            "60 − elapsed 2 − margin 10 — NOT the old constant 110"
        )
        assert probe._sustain_budget_s(0, 0) == 85, (
            "no known caller budget → 85s hard fallback"
        )

    def test_explicit_value_only_tightens(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_BUDGET_ENV, "1000")
        assert probe._sustain_budget_s(60, 0) == 50, (
            "explicit clamped to the derived cap (can tighten, never exceed)"
        )
        monkeypatch.setenv(SUSTAIN_BUDGET_ENV, "30")
        assert probe._sustain_budget_s(60, 0) == 30, "a tighter explicit wins"

    def test_explicit_value_hard_capped_without_caller_budget(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_BUDGET_ENV, "1000")
        assert probe._sustain_budget_s(0, 0) == 85

    def test_malformed_and_negative_env_fall_back_to_auto(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_BUDGET_ENV, "abc")
        assert probe._sustain_budget_s(60, 2) == 48
        monkeypatch.setenv(SUSTAIN_BUDGET_ENV, "-5")
        assert probe._sustain_budget_s(60, 2) == 48

    def test_advisory_floor_case_fetch1_exhausts_the_cap(
        self, monkeypatch, caller_budget
    ):
        # S13 RED floor case: a rung whose fetch-1 elapsed already exhausts
        # the cap (advisory cloak goto45+settle ≈ 55s vs budget 60 →
        # remaining −5) must FAIL — NEVER the single-shot success dict.
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        calls = _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML)], on_fetch=lambda i: clock.advance(55.0)
        )
        caller_budget(60)
        try:
            out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        finally:
            caller_budget(0)
        assert out is not None and out["success"] is False
        assert out["sustained_fail_reason"] == "budget"
        assert out["sustained_fetches"] == 1
        assert out["blocked"] is False
        assert calls == [200]


class TestS13ServerWrappingSource:
    """server.py sets the var INSIDE the worker (run_in_executor does NOT
    propagate the caller's context into the thread) at ALL FOUR endpoints
    that reach the _try_* rungs, with token + finally reset (pooled threads
    must not leak one request's budget into the next)."""

    def _src(self):
        return _server_src()

    def test_wrapper_exists_with_token_and_finally_reset(self):
        src = self._src()
        # [wave-93.3 D1] 6 = 1 definition + the 4 sync endpoint sites + the
        # async probe lane's executor entry (B3 sustain-budget parity: the
        # async lane must set the same contextvar inside its probe thread).
        assert src.count("_run_with_sustain_budget(") == 6, (
            "1 definition + 4 sync endpoint sites + the wave-93.3 D1 async site"
        )
        i = src.index("def _run_with_sustain_budget(")
        body = src[i:src.index("\ndef ", i + 10)]
        assert "sustain_caller_budget_s.set(" in body
        assert "finally:" in body
        assert "sustain_caller_budget_s.reset(token)" in body, (
            "pooled PROBE/NAVIGATE threads must not leak a stale budget"
        )
        assert "float(" in body, "budget carried as float seconds"

    def test_top_level_probe_import_carries_the_contextvar(self):
        src = self._src()
        head = src[:src.index("logger = logging.getLogger")]
        assert "sustain_caller_budget_s" in head, (
            "imported from .probe at module level alongside run_probe"
        )

    def _endpoint_slice(self, src, start_marker, end_marker):
        i = src.index(start_marker)
        return src[i:src.index(end_marker, i + 10)]

    def test_probe_endpoint_wraps_run_probe(self):
        src = self._src()
        body = self._endpoint_slice(src, '@app.post("/probe")', '@app.post("/probe-single")')
        assert "_run_with_sustain_budget(" in body
        assert "request.timeout" in body, "caller budget = request.timeout"

    def test_probe_single_endpoint_wraps_the_method_map(self):
        src = self._src()
        body = self._endpoint_slice(src, '@app.post("/probe-single")', '@app.post("/render")')
        assert "_run_with_sustain_budget(" in body
        assert "method_map[method]" in body

    def test_render_endpoint_wraps_render_page(self):
        src = self._src()
        body = self._endpoint_slice(src, '@app.post("/render")', '@app.post("/scrape")')
        assert "_run_with_sustain_budget(" in body

    def test_navigate_uc_arm_wraps_with_its_own_timeout(self):
        src = self._src()
        i = src.index('if method == "uc":')
        j = src.index("# B2: two attempts.", i)
        body = src[i:j]
        assert "_run_with_sustain_budget(" in body
        assert "_navigate_uc_fetch(" in body
        assert "request.timeout" in body, (
            "NavigateRequest.timeout is the uc arm's caller budget — its cap "
            "derives from it, never the 85s unknown-caller fallback"
        )


# ═══════════════════════════════════════════════════════════════════════════
# S7 (server-side portion) — observability fields on success AND failure
# dicts, exactly per the §3e table. Fields exist ONLY when sustain engaged
# (kill-switch-off + initial-fail dicts stay byte-identical — pinned in
# S3/S4). The per-class reason VALUES are asserted with S2's matrix; this
# class pins the field SET and the reason VOCABULARY itself.
# ═══════════════════════════════════════════════════════════════════════════


class TestS7ObservabilityFields:
    def test_reason_vocabulary_is_exact(self):
        assert set(probe.SUSTAIN_FAIL_REASONS) == {
            "", "blocked", "transport", "budget", "capacity", "status",
            "refetch_not_found",
        }, "the §3c class map, nothing else"

    def test_success_dict_carries_all_six_fields(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert out["sustained_verify"] is True
        assert isinstance(out["sustained_fetches"], int)
        assert out["sustained_fetches"] >= 2
        assert out["sustained_ok"] is True
        assert out["sustained_fail_reason"] == ""
        assert out["sustained_status_codes"] == [200] * 5
        assert len(out["sustained_fetch_elapsed_s"]) == 5
        assert all(isinstance(e, float) for e in out["sustained_fetch_elapsed_s"])

    def test_failure_dicts_carry_all_six_fields_per_class(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        cases = {
            "blocked": [(200, CLEAN_HTML), (403, BLOCK_HTML)],
            "refetch_not_found": [(200, CLEAN_HTML), (404, NOT_FOUND_HTML)],
            "status": [(200, CLEAN_HTML), (500, STATUS_500_HTML)],
        }
        seen_reasons = []
        for reason, script in cases.items():
            _arm_fingerprint(monkeypatch, script)
            out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
            assert out["success"] is False
            for field in _SUSTAIN_FIELD_KEYS:
                assert field in out, f"{reason}: missing {field}"
            assert out["sustained_ok"] is False
            assert out["sustained_verify"] is True
            assert out["sustained_fail_reason"] == reason
            seen_reasons.append(out["sustained_fail_reason"])
            assert out["sustained_fail_reason"] in probe.SUSTAIN_FAIL_REASONS
        assert sorted(seen_reasons) == sorted(cases.keys())

    def test_transport_failure_records_history_and_elapsed(self, monkeypatch):
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")

        def _die_second(i):
            if i == 1:
                raise RuntimeError("session died")

        _arm_fingerprint(
            monkeypatch, [(200, CLEAN_HTML), (0, "")], on_fetch=_die_second
        )
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert out["sustained_fail_reason"] == "transport"
        assert out["sustained_status_codes"] == [200, 0]
        assert len(out["sustained_fetch_elapsed_s"]) == 2, (
            "the failing fetch's wall is recorded too"
        )

    def test_unengaged_dicts_carry_no_sustained_keys(self, monkeypatch):
        # kill-switch off AND initial-fail paths: zero new keys anywhere.
        calls = _arm_fingerprint(monkeypatch, [(403, NOT_FOUND_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert not any(k.startswith("sustained_") for k in out), (
            "initial-fail dict stays byte-identical"
        )
        monkeypatch.setenv(SUSTAIN_ENV, "0")
        calls = _arm_fingerprint(monkeypatch, [(200, CLEAN_HTML)])
        out = probe._try_fingerprint(URL, "none", profile="chrome", timeout=20)
        assert not any(k.startswith("sustained_") for k in out), (
            "kill-switch-off success dict stays byte-identical"
        )


# ═══════════════════════════════════════════════════════════════════════════
# Build 2 — webapp surfaces. django-side harness mirrors
# tests/test_wave71_probe_ladder_restart.py (_fake_post over
# probe_tools.httpx.post; sustain lives INSIDE one server response, so the
# django call counts are unchanged — plan §5 non-retargets).
# ═══════════════════════════════════════════════════════════════════════════

DURL = "https://sustain.example.com/p/camino-20"
DCACHED = "playwright_residential"  # an EXPENSIVE browser rung (wave71 shape)

# Build 1's server-side mid-sustain failure dicts exactly as they arrive at
# django's _try_single_step over /probe-single (§3c class map).
D_REFETCH_404 = {
    "success": False,
    "blocked": False,
    # TOP-LEVEL status scrubbed to the last non-404 status (the initial 200):
    # the untouched django 404 gate (probe_tools.py:626-639) reads THIS field.
    "status_code": 200,
    "sustained_verify": True,
    "sustained_ok": False,
    "sustained_fail_reason": "refetch_not_found",
    "sustained_fetches": 2,
    "sustained_status_codes": [200, 404],
    "sustained_fetch_elapsed_s": [0.4, 1.2],
}
# the PRE-wave-92 shape for contrast: an UNscrubbed mid-sustain 404 would
# re-open the terminal not_found arm (the defect the server-side scrub kills).
D_REFETCH_404_UNSCRUBBED = {
    "success": False,
    "blocked": False,
    "status_code": 404,
    "sustained_verify": True,
    "sustained_ok": False,
    "sustained_fail_reason": "refetch_not_found",
    "sustained_fetches": 2,
    "sustained_status_codes": [200, 404],
    "sustained_fetch_elapsed_s": [0.4, 1.2],
}
D_SUSTAINED_OK_CLOAK = {
    "success": True,
    "method": "cloak_none",
    "status_code": 200,
    "blocked": False,
    "body_length": 9000,
    "title": "Shop",
    "needs_browser": True,
    "sustained_verify": True,
    "sustained_ok": True,
    "sustained_fail_reason": "",
    "sustained_fetches": 3,
    "sustained_status_codes": [200, 200, 200],
    "sustained_fetch_elapsed_s": [1.0, 1.1, 1.2],
}
# measured mid-sustain block, NO akamai marker (plain PX 403) — the S6 shape.
D_SUSTAINED_BLOCK = {
    "success": False,
    "blocked": True,
    "status_code": 403,
    "sustained_verify": True,
    "sustained_ok": False,
    "sustained_fail_reason": "blocked",
    "sustained_fetches": 2,
    "sustained_status_codes": [200, 403],
    "sustained_fetch_elapsed_s": [0.4, 0.6],
}
# fetch-1-only 404 (no sustained keys) — the CONTROL dict.
D_INITIAL_404 = {"success": False, "status_code": 404, "blocked": False}
# the LYING single-shot fp win (pre-wave-92 shape, no sustained keys) — S8.
D_LYING_FP_WIN = {
    "success": True,
    "method": "fingerprint_chrome_none",
    "status_code": 200,
    "blocked": False,
    "body_length": 200_000,
    "title": "Shop",
    "needs_browser": False,
}

_D_FAIL = {"success": False, "status_code": 403, "blocked": True}


@pytest.fixture()
def d_ladder_env(monkeypatch):
    """Unit-pure django ladder: captcha check auto-clears, no cache read
    (wave71 ladder_env, minus the _save_probe_cache no-op — the S2/S6 tests
    need to observe or exercise real cache-write behavior)."""
    monkeypatch.setattr(
        dj_pt, "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.setattr(dj_pt, "_get_cached_method", lambda domain: None)
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)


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
        dj_pt, "_save_probe_cache",
        lambda domain, data: saved.append(data.get("method")),
    )
    return saved


# ═══════════════════════════════════════════════════════════════════════════
# S2 (django pair) — a mid-sustain refetch-404 failure dict NEVER reaches the
# terminal not_found arm: the ladder continues, no cache write, and
# method_that_worked never names the failed rung. django is UNTOUCHED — the
# fix is Build 1's server-side status scrub; these pins hold the contract.
# (Their RED pairing was consumed server-side in Build 1: today's UNscrubbed
# shape is proven terminal by the contrast test below.)
# ═══════════════════════════════════════════════════════════════════════════


class TestS2DjangoWalkPair:
    def test_refetch_404_failure_continues_the_ladder(
        self, d_ladder_env, monkeypatch
    ):
        saved = _cache_saver_recorder(monkeypatch)
        calls = _d_fake_post(
            monkeypatch,
            {
                "fingerprint_chrome_none": D_REFETCH_404,
                "cloak_none": D_SUSTAINED_OK_CLOAK,
            },
        )
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert "fingerprint_safari184_none" in calls, (
            "ladder CONTINUES past the sustained failure (next rung was sent)"
        )
        assert calls.index("cloak_none") > calls.index("fingerprint_chrome_none")
        assert result.get("success") is True
        assert not result.get("not_found"), "NO terminal not_found verdict"
        assert result.get("method") == "cloak_none", (
            "method_that_worked never names the failed rung"
        )
        assert "fingerprint_chrome_none" not in saved, (
            "the failed rung never reaches _handle_success/_save_probe_cache"
        )

    def test_unscrubbed_refetch_404_would_terminate(self, d_ladder_env, monkeypatch):
        """The defect the scrub exists for (the S2 RED pairing, documented):
        the SAME mid-sustain 404 with the status left top-level walks into
        the untouched terminal gate and kills the ladder as a missing page."""
        calls = _d_fake_post(
            monkeypatch, {"fingerprint_chrome_none": D_REFETCH_404_UNSCRUBBED}
        )
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert result.get("not_found") is True
        assert "fingerprint_safari184_none" not in calls, "the walk STOPPED"

    def test_initial_404_still_terminates(self, d_ladder_env, monkeypatch):
        """CONTROL: a fetch-1-only 404 (no sustained keys) terminates via the
        untouched gate (probe_tools.py:626-639) — the scrub is refetch-only."""
        saved = _cache_saver_recorder(monkeypatch)
        calls = _d_fake_post(monkeypatch, {"fingerprint_chrome_none": D_INITIAL_404})
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert result.get("not_found") is True
        assert "fingerprint_safari184_none" not in calls, (
            "the walk STOPPED at the 404 rung"
        )
        assert saved == [], "no cache write on a terminal 404"


# ═══════════════════════════════════════════════════════════════════════════
# S6 — cache honesty pair.
#   server-side (cache-truth harness, test_wave32 pattern): a [pass,block]
#   sustained failure NEVER mints a ProbeCache.method — success never reaches
#   _handle_success (probe_tools.py:577), so _save_probe_cache cannot fire.
#   django-side: a cached skip_to walk with a sustained-PASS cached-rung
#   response still sends the cached rung exactly once (wave71 pins, no
#   regression).
# ═══════════════════════════════════════════════════════════════════════════


class TestS6CacheHonesty:
    @pytest.mark.django_db
    def test_sustained_block_never_mints_a_cache_method(self, d_ladder_env, monkeypatch):
        """Every rung comes back [pass,block]-sustained-FAILED: the ladder
        all-fails and the wave-32 field-scoped tail may record flags — but
        NO method is ever minted (wave-32 parity: 'the last-tried rung never
        worked')."""
        from scraper.models import ProbeCache

        domain = "sustaincache.example.com"
        ProbeCache.objects.filter(domain=domain).delete()
        calls = _d_fake_post(monkeypatch, {m: D_SUSTAINED_BLOCK for m in (
            "direct_http", "fingerprint_chrome_none", "cloak_none",
        )})
        result = dj_pt.run_probe_with_captcha_check(
            f"https://{domain}/p/camino-20", job_id=0
        )
        assert result.get("success") is False
        assert len(calls) > 1, "the walk ran past the first sustained failure"
        row = ProbeCache.objects.get(domain=domain)
        assert row.method == "", (
            "a [pass,block] sustained failure never writes a ProbeCache "
            "method (success never reached _handle_success)"
        )
        assert row.captcha_detected is False, "a measured block is not captcha"

    def test_cached_skip_to_sends_cached_rung_exactly_once(
        self, d_ladder_env, monkeypatch
    ):
        """No-regression pin: the cached-rung re-send re-verifies sustain
        INSIDE one server call; the django walk still sends it exactly once
        (wave71 skip contract) and accepts a sustained-PASS dict."""
        monkeypatch.setattr(
            dj_pt, "_get_cached_method",
            lambda domain: {"method": DCACHED, "needs_akamai_bypass": False},
        )
        saved = _cache_saver_recorder(monkeypatch)
        calls = _d_fake_post(
            monkeypatch,
            {
                DCACHED: {
                    **D_SUSTAINED_OK_CLOAK,
                    "method": DCACHED,
                    "needs_browser": True,
                },
            },
        )
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert calls[0] == DCACHED, "pass 0 starts at the cached rung"
        assert calls.count(DCACHED) == 1, "the cached rung is sent exactly once"
        assert result.get("success") is True
        assert result.get("method") == DCACHED
        assert result.get("sustained_ok") is True, (
            "the sustained-PASS dict flows through the walk verbatim"
        )
        assert saved == [DCACHED], "exactly the winner is cached"


# ═══════════════════════════════════════════════════════════════════════════
# S7 (webapp half) — additive observability copies. RED: the sustained keys
# are absent from connectivity after the check_accessibility write, from the
# _persist_probe_summary SessionLog line, and from the listing-probe
# attempts rows. The walk itself is unchanged (plan §3e: the ONLY webapp
# touches are observability + the run_node TTL gate).
# ═══════════════════════════════════════════════════════════════════════════


class TestS7WebappObservability:
    @pytest.mark.django_db
    def test_connectivity_carries_sustained_keys_on_sustained_win(
        self, monkeypatch
    ):
        """check_accessibility copies sustained_ok/sustained_fetches into
        probe_result["connectivity"] (2 additive .get lines, graph.py:2976)."""
        monkeypatch.setattr(
            dj_pt, "run_probe_with_captcha_check",
            lambda *a, **k: {**D_SUSTAINED_OK_CLOAK, "method": "cloak_none"},
        )
        monkeypatch.setattr(dj_graph, "_persist_probe_summary", lambda *a, **k: None)
        state = {
            "job_id": 0,
            "url": DURL,
            "input_mode": "url_list",
        }
        cmd = dj_graph.check_accessibility(state, None)
        conn = cmd.update["probe_result"]["connectivity"]
        assert conn["method_that_worked"] == "cloak_none"
        assert conn["sustained_ok"] is True, (
            "RED: connectivity lacked sustained_ok after the write"
        )
        assert conn["sustained_fetches"] == 3

    @pytest.mark.django_db
    def test_connectivity_unengaged_fallbacks_are_honest(self, monkeypatch):
        """A pre-wave-92 (unengaged) success dict copies False/0 — truthfully
        'not verified', never a fabricated sustained pass."""
        monkeypatch.setattr(
            dj_pt, "run_probe_with_captcha_check",
            lambda *a, **k: {**D_LYING_FP_WIN},
        )
        monkeypatch.setattr(dj_graph, "_persist_probe_summary", lambda *a, **k: None)
        state = {"job_id": 0, "url": DURL, "input_mode": "url_list"}
        cmd = dj_graph.check_accessibility(state, None)
        conn = cmd.update["probe_result"]["connectivity"]
        assert conn["sustained_ok"] is False
        assert conn["sustained_fetches"] == 0

    @pytest.mark.django_db
    def test_persist_probe_summary_logs_sustained_keys(self, monkeypatch):
        """_persist_probe_summary's SessionLog line states WHY a method won
        (sustained_ok/sustained_fetches) so SessionLog/RCA can read it."""
        captured: dict = {}

        def fake_create(**kw):
            captured.update(kw)
            return SimpleNamespace(id=1)

        monkeypatch.setattr(
            "scraper.models.SessionLog.objects.create", fake_create
        )
        conn = {
            "method_that_worked": "cloak_none",
            "proxy_tier": "none",
            "js_rendering_needed": True,
            "anti_bot_detected": True,
            "http_method": None,
            "browser_method": "cloak_none",
            "sustained_ok": True,
            "sustained_fetches": 3,
        }
        dj_graph._persist_probe_summary(
            7, DURL, {"connectivity": conn},
            {"status_code": 200, "methods_tried": ["cloak_none"]},
        )
        content = captured.get("content", "")
        assert "Sustained" in content, (
            "RED: _persist_probe_summary did not log the sustained keys"
        )
        assert "True" in content and "3" in content

    def test_listing_attempts_rows_carry_sustained_keys(self, monkeypatch):
        """The listing advisory's selected-key attempts dict gains
        sustained_ok/sustained_fetches (2 additive .get lines,
        probe_tools.py:1221) — an attempts row shows whether a listed
        winner actually sustained."""
        payload = {
            **D_SUSTAINED_OK_CLOAK,
            "method": "direct_http",
            "needs_browser": False,
        }

        def fake_post(url, json=None, timeout=None):
            return _d_resp(dict(payload))

        monkeypatch.setattr(dj_pt.httpx, "post", fake_post)
        result = dj_pt.run_listing_probe_advisory(
            "https://www.example.com/c/kids", {"http_method": "direct_http"}, job_id=0
        )
        row = result["attempts"][0]
        assert row["method"] == "direct_http" and row["success"] is True
        assert row["sustained_ok"] is True, "RED: attempts row lacked sustained_ok"
        assert row["sustained_fetches"] == 3

    def test_listing_attempts_unengaged_row_is_honest(self, monkeypatch):
        """An older browser_service (no sustained keys) yields False/0 —
        never a fabricated sustained pass."""
        payload = {
            "success": True,
            "method": "direct_http",
            "status_code": 200,
            "blocked": False,
            "body_length": 142_000,
            "item_link_count": 0,
        }

        def fake_post(url, json=None, timeout=None):
            return _d_resp(dict(payload))

        monkeypatch.setattr(dj_pt.httpx, "post", fake_post)
        result = dj_pt.run_listing_probe_advisory(
            "https://www.example.com/c/kids", {"http_method": "direct_http"}, job_id=0
        )
        row = result["attempts"][0]
        assert row["sustained_ok"] is False
        assert row["sustained_fetches"] == 0


# ═══════════════════════════════════════════════════════════════════════════
# S12 — run_node TTL gate (webapp touch 3). run_node's ProbeCache read has NO
# freshness check, so a pre-wave-92 single-shot row keeps minting
# connectivity.method_that_worked forever. The gate mirrors probe_tools' 4h
# freshness (probe_tools.py:142-144 / CACHE_EXPIRY_HOURS :33): a stale row
# behaves exactly as no row — hint missed, run proceeds.
# ═══════════════════════════════════════════════════════════════════════════


class TestS12RunNodeTtlGate:
    def _make_row(self, domain: str, method: str = "cloak_none"):
        from scraper.models import ProbeCache

        ProbeCache.objects.filter(domain__icontains=domain).delete()
        row = ProbeCache.objects.create(
            domain=domain, method=method,
            needs_akamai_bypass=False, captcha_detected=False,
        )
        return row

    @pytest.mark.django_db
    def test_stale_row_is_not_a_hint(self):
        """A >4h row behaves exactly as no row: the hint is missed and the
        run proceeds (never a mint from a pre-wave-92 single-shot row)."""
        from datetime import timedelta

        from django.utils import timezone as dj_tz

        from scraper.management.commands.run_node import _fresh_probe_cache
        from scraper.models import ProbeCache

        domain = "stalerow.example.com"
        row = self._make_row(domain)
        row.cached_at = dj_tz.now() - timedelta(hours=5)
        row.save(update_fields=["cached_at"])
        # the OLD read (no TTL) would still hand back the row — proving the
        # GATE is what denies it, not the data being gone:
        legacy = (
            ProbeCache.objects.filter(domain__icontains=domain)
            .order_by("-last_used_at")
            .first()
        )
        assert legacy is not None and legacy.method == "cloak_none", (
            "precondition: the stale row exists and WOULD mint under the "
            "old (pre-wave-92) read"
        )
        assert _fresh_probe_cache(domain) is None, (
            "RED: run_node minted method_that_worked from a stale row"
        )

    @pytest.mark.django_db
    def test_fresh_row_is_used_exactly_as_today(self):
        from scraper.management.commands.run_node import _fresh_probe_cache

        domain = "freshrow.example.com"
        self._make_row(domain, method="cloak_none")
        hint = _fresh_probe_cache(domain)
        assert hint is not None, "a fresh row is a live hint, exactly as today"
        assert hint.method == "cloak_none"
        assert hint.needs_akamai_bypass is False
        # NOTE on ordering: _fresh_probe_cache keeps the pre-wave read's
        # `.order_by("-last_used_at")` verbatim; last_used_at is auto_now, so
        # cross-row ordering semantics are Django's, not the gate's — not
        # asserted here.

    @pytest.mark.django_db
    def test_no_row_and_empty_host_are_no_hint(self):
        from scraper.management.commands.run_node import _fresh_probe_cache

        assert _fresh_probe_cache("norow.example.com") is None
        assert _fresh_probe_cache("") is None


# ═══════════════════════════════════════════════════════════════════════════
# S8 — _derive_strategy verification chain (plan §3g; NO graph.py strategy
# change). The trust relationship is preserved on purpose: the walk (and
# _derive_strategy) still BELIEVE whatever method_that_worked says — the lie
# is killed upstream where Build 1 sustains every fingerprint win before a
# success dict can exist.
#   1. unit pin — an fp-string input still derives "http_requests" (branch
#      graph.py:7548 unchanged);
#   2. the lying shape — a fp SINGLE-SHOT success dict (pre-wave-92) walked
#      today still mints method_that_worked="fingerprint_chrome_none" →
#      "http_requests" (the job-2425 defect, kept visible as the RED
#      evidence);
#   3. GREEN proof — the same walk with the fp rung sustained-FAILING and a
#      later stealth rung sustained-PASSING names the stealth rung and
#      derives "http_navigation": the http_requests branch can only ever
#      fire on sustained-honest values now.
# ═══════════════════════════════════════════════════════════════════════════


class TestS8DeriveStrategyChain:
    def _walk_and_derive(self, monkeypatch, responses: dict) -> tuple[dict, str]:
        monkeypatch.setattr(dj_graph, "_persist_probe_summary", lambda *a, **k: None)
        _d_fake_post(monkeypatch, responses)
        state = {"job_id": 0, "url": DURL, "input_mode": "url_list"}
        cmd = dj_graph.check_accessibility(state, None)
        probe_result = cmd.update["probe_result"]
        conn = probe_result["connectivity"]
        analysis = dj_graph._derive_strategy(
            {"probe_result": probe_result, "url": DURL, "input_mode": "url_list"}
        )
        return conn, analysis["strategy"]

    def test_unit_pin_fingerprint_string_derives_http_requests(self):
        """The branch itself (graph.py:7548) is unchanged: an fp-string
        method_that_worked still derives http_requests."""
        state = {
            "url": DURL,
            "site_slug": "example-com",
            "input_mode": "url_list",
            "probe_result": {
                "connectivity": {"method_that_worked": "fingerprint_chrome_none"},
                "anti_bot": {"detected": False},
            },
        }
        assert dj_graph._derive_strategy(state)["strategy"] == "http_requests"

    @pytest.mark.django_db
    def test_lying_shape_single_shot_fp_win_still_derives_http_requests(
        self, d_ladder_env, monkeypatch
    ):
        """THE LYING SHAPE (the S8 RED evidence): feed today's walk a
        pre-wave-92 single-shot fp success dict and it still mints
        method_that_worked="fingerprint_chrome_none" → "http_requests".
        Nothing in webapp/ stops this — the probe simply no longer emits it
        (server-side S1/S2 sustain-gate every fp win before a success dict
        exists)."""
        conn, strategy = self._walk_and_derive(
            monkeypatch, {"fingerprint_chrome_none": D_LYING_FP_WIN}
        )
        assert conn["method_that_worked"] == "fingerprint_chrome_none"
        assert conn["sustained_ok"] is False, (
            "the unengaged dict carries the honest False/0 fallback"
        )
        assert strategy == "http_requests", "the lying shape derives http_requests"

    @pytest.mark.django_db
    def test_honest_walk_fp_sustained_fail_names_the_stealth_rung(
        self, d_ladder_env, monkeypatch
    ):
        """GREEN proof (negative-existence claim, integration arm): the fp
        rung returns Build 1's sustained-FAIL dict (refetch-404 scrub) and a
        later stealth rung returns a sustained-PASS dict — the walk names
        cloak_none and derives http_navigation."""
        conn, strategy = self._walk_and_derive(
            monkeypatch,
            {
                "fingerprint_chrome_none": D_REFETCH_404,
                "cloak_none": D_SUSTAINED_OK_CLOAK,
            },
        )
        assert conn["method_that_worked"] == "cloak_none", (
            "the failed fp rung never becomes method_that_worked"
        )
        assert conn["sustained_ok"] is True
        assert conn["sustained_fetches"] == 3, (
            "S7's additive copy rides the same walk"
        )
        assert conn["fingerprint_profile"] == "", "no fp profile leaked"
        assert strategy == "http_navigation", (
            "a sustained-honest stealth win derives the browser-backed strategy"
        )
