"""[wave-93 item 1] sustain ceiling N=5/cap 10 + the uc caller-wall raise.

The wave-92 sustain loop entered at the uc rung's 90s ladder wall and died
MID-LOOP around fetch 3-4 with ``sustained_fail_reason="budget"`` — producing
NO evidence and silently disabling ``uc_residential`` for exactly the PX-class
sites that need it (the companion regression wave-93 item 1 exists to fix).
Three surfaces (plan §1a-§1d, docs/plans/wave93-yeti-reversal-plan.md):

  A. django ladder step walls (_try_single_step): the uc rung's /probe-single
     payload timeout becomes step-shaped — SCRAPER_PROBE_UC_STEP_TIMEOUT_S
     (default 300) instead of the HTTP rungs' min(PROBE_TIMEOUT, 90); the
     httpx client covers the server deadline (payload + 30 margin). Every
     non-uc rung stays byte-identical (payload 90 / client 190).
  B. probe_single_rung uc floor: the graph.py reverify caller passes NO
     timeout_s, so v1's cap idea was a no-op — the floor fires INSIDE on the
     method name (payload min(floored, 300), client floored+40 when raised,
     byte-identical +10 when not). SCRAPER_PROBE_UC_STEP_TIMEOUT_S=90
     restores today's walls on BOTH surfaces (byte-identical kill).
  C. probe.py sustain ceiling: _SUSTAIN_MAX_N 5 → 10 and the _sustain_count
     default 3 → 5 (both try-default and except fallback);
     SCRAPER_PROBE_SUSTAIN_N=3 reproduces today exactly, and the
     SCRAPER_PROBE_SUSTAIN=0 kill switch is untouched.

No real network anywhere; probe.py loads via the wave-92 stub-package
pattern; the django ladder walk is driven with faked httpx.post exactly as
tests/test_wave92_sustained_probe.py does it.

Run (SERIALIZED — never two concurrent pytest runs):
  cd /app && PYTHONPATH=/app:/app/webapp PYTEST_TIMEOUT=240 \\
    python -m pytest tests/test_wave93_uc_step_budget.py -q
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE_PATH = os.path.join(ROOT, "browser_service", "probe.py")

# ── django side (test_wave92 bootstrap) ────────────────────────────────────
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django as _django  # noqa: E402

_django.setup()

from agents.tools import probe_tools as dj_pt  # noqa: E402

# ── probe.py loader (test_wave92/_wave91 pattern — fastapi absent) ─────────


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


# ── env fixtures (wave-92 parity) ──────────────────────────────────────────

SUSTAIN_ENV = "SCRAPER_PROBE_SUSTAIN"
SUSTAIN_N_ENV = "SCRAPER_PROBE_SUSTAIN_N"
SUSTAIN_DELAY_ENV = "SCRAPER_PROBE_SUSTAIN_DELAY_S"
SUSTAIN_BUDGET_ENV = "SCRAPER_PROBE_SUSTAIN_BUDGET_S"
UC_STEP_ENV = "SCRAPER_PROBE_UC_STEP_TIMEOUT_S"

_FILLER = ("<p>Durable granite-gray fabric with a compression-molded shell, "
           "weatherproof zipper, and a lifetime warranty. </p>")


def _page_html(title: str, marker: str = "") -> str:
    body = f"<h1>{title}</h1><span>{marker}</span>" + _FILLER * 60
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body>{body}</body></html>"
    )


CLEAN_HTML = _page_html("Camino 20 Tote Bag | Example Outfitters")
URL = "https://example.com/p/camino-20"
DURL = "https://ucwall.example.com/p/camino-20"


@pytest.fixture(autouse=True)
def _clean_probe_env(monkeypatch):
    """Prod-default env for every test: sustain switch on, N/delay/budget
    auto, uc step wall auto (300), uc transport on; the captured-html
    side-channel resets around each test."""
    for name in (
        SUSTAIN_ENV, SUSTAIN_N_ENV, SUSTAIN_DELAY_ENV, SUSTAIN_BUDGET_ENV,
        UC_STEP_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)
    probe._render_captured_html = ""
    yield
    probe._render_captured_html = ""


# ── fake clock + caller-budget contextvar (wave-92 S5/S13 pattern) ─────────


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
    """Set/reset the sustain caller-budget contextvar (the seam the server
    worker sets INSIDE the executor thread)."""
    holder = {}

    def _set(value):
        holder["token"] = probe.sustain_caller_budget_s.set(float(value))

    yield _set
    if "token" in holder:
        probe.sustain_caller_budget_s.reset(holder["token"])


# ── uc seam (wave-92 _arm_uc_rung pattern; SB planted via sys.modules) ─────


class _FakeSB:
    """Minimal SeleniumBase SB context manager for the uc seam."""

    source_html = CLEAN_HTML
    title_text = "Camino 20 Tote Bag | Example Outfitters"
    instances: list = []
    clock_advance = None  # set by tests that drive a fake clock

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
            _FakeSB.clock_advance(19.0)  # one measured fetch cost per session

    def uc_gui_handle_captcha(self):
        self.captcha_calls += 1

    def get_page_source(self):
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


# ── django-side ladder harness (wave-92 S8 pattern) ────────────────────────

# a uc-shaped single-shot WIN dict as it arrives at django over
# /probe-single (sustain runs server-side; the django walk only sees the
# final dict — this test file pins the WIRE SHAPE, not the sustain loop).
UC_WIN = {
    "success": True,
    "method": "uc_residential",
    "status_code": 200,
    "blocked": False,
    "body_length": 185_000,
    "title": "Camino 20 Tote Bag | Example Outfitters",
    "needs_browser": True,
    "needs_uc": True,
}
_D_FAIL = {"success": False, "status_code": 403, "blocked": True}


@pytest.fixture()
def d_ladder_env(monkeypatch):
    """Unit-pure django ladder: captcha check auto-clears, no cache IO
    (wave-92 d_ladder_env parity). The async floor is raised past every
    payload this file pins so the rung WALLS (its actual subject) are
    exercised on the sync surface — the async lane has its own suite."""
    monkeypatch.setattr(
        dj_pt, "_verify_captcha_free",
        lambda data: {"captcha_detected": False, "confidence": 1.0},
    )
    monkeypatch.setattr(dj_pt, "_get_cached_method", lambda domain: None)
    monkeypatch.setattr(dj_pt, "_save_probe_cache", lambda domain, data: None)
    monkeypatch.setenv("SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S", "1000")


def _d_resp(payload: dict, status: int = 200):
    r = SimpleNamespace(status_code=status)
    r.json = lambda: payload
    r.raise_for_status = lambda: None
    return r


def _fake_post_capture(monkeypatch, responses: dict | None = None,
                       default: dict | None = None) -> list:
    """Record every httpx.post as (method, payload_timeout, client_timeout).

    ``responses`` keys by rung name (missing rungs + the default fall back
    to ``default``, itself defaulting to a plain 403 fail)."""
    calls: list[tuple] = []
    fail = _D_FAIL if default is None else default

    def fake_post(url, json=None, timeout=None):
        method = (json or {}).get("method", "?")
        calls.append((method, (json or {}).get("timeout"), timeout))
        payload = (responses or {}).get(method, fail)
        return _d_resp(dict(payload))

    monkeypatch.setattr(dj_pt.httpx, "post", fake_post)
    return calls


def _by_method(calls: list) -> dict:
    return {method: (payload_t, client_t) for method, payload_t, client_t in calls}


# ═══════════════════════════════════════════════════════════════════════════
# A — the django ladder step walls (_try_single_step, run_probe_with_
# captcha_check's inner walk). RED today: the uc rung's payload is
# min(PROBE_TIMEOUT, 90)=90 — the wall the wave-92 sustain loop dies inside.
# ═══════════════════════════════════════════════════════════════════════════


class TestUcLadderStepWalls:
    def test_uc_step_payload_timeout_raised(self, d_ladder_env, monkeypatch):
        """A ladder whose ONLY passing rung is uc_residential: the uc POST's
        payload timeout defaults to 300 (SCRAPER_PROBE_UC_STEP_TIMEOUT_S)
        while direct_http keeps its 90 — step-shaped, not global."""
        calls = _fake_post_capture(monkeypatch, {"uc_residential": dict(UC_WIN)})
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert result.get("success") is True, "the uc win is accepted"
        assert result.get("method") == "uc_residential"
        walls = _by_method(calls)
        assert walls["direct_http"][0] == 90, (
            "HTTP rungs keep today's payload wall min(PROBE_TIMEOUT, 90)"
        )
        assert walls["uc_residential"][0] == 300, (
            f"RED: uc payload timeout is {walls['uc_residential'][0]} today — "
            "the 90s wall is what kills the wave-92 sustain loop mid-sequence"
        )

    def test_uc_step_client_timeout_covers_server_deadline(
        self, d_ladder_env, monkeypatch
    ):
        """The uc call's httpx client timeout must cover the raised payload
        plus the server's own +30 deadline margin (340 ≥ 300 + 30); HTTP
        rungs keep 190. [C9] the kill env (=90) restores today's numbers on
        BOTH surfaces; malformed env falls back to the default, not 90."""
        calls = _fake_post_capture(monkeypatch, {"uc_residential": dict(UC_WIN)})
        dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        walls = _by_method(calls)
        assert walls["uc_residential"][1] == 340, (
            f"RED: uc client timeout is {walls['uc_residential'][1]} today — "
            "the client must outwait the server deadline (payload 300 + 30)"
        )
        assert walls["uc_residential"][1] >= walls["uc_residential"][0] + 30, (
            "client ≥ payload + deadline margin 30"
        )
        assert walls["direct_http"][1] == 190, "HTTP rungs keep PROBE_TIMEOUT + 10"

        assert dj_pt._uc_step_timeout_s() == 300, "helper default is 300"
        monkeypatch.setenv(UC_STEP_ENV, "abc")
        assert dj_pt._uc_step_timeout_s() == 300, "malformed env → default 300"

        # [C9] kill switch: byte-identical today on the ladder surface
        monkeypatch.setenv(UC_STEP_ENV, "90")
        calls2 = _fake_post_capture(monkeypatch, {"uc_residential": dict(UC_WIN)})
        result2 = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert result2.get("success") is True
        walls2 = _by_method(calls2)
        assert walls2["uc_residential"] == (90, 190), (
            "SCRAPER_PROBE_UC_STEP_TIMEOUT_S=90 → today's 90/190 walls exactly"
        )
        assert walls2["direct_http"] == (90, 190)

        # [C9] ...and == 100 on the probe_single_rung surface
        calls3 = _fake_post_capture(monkeypatch, default=dict(UC_WIN))
        dj_pt.probe_single_rung(DURL, "uc_residential")
        assert calls3[-1][2] == 100, "kill env → reverify uc client stays +10"

    def test_uc_step_raise_env_kill(self, d_ladder_env, monkeypatch):
        """GUARD PIN (byte-identical today, stays green post-change): the
        kill env restores today's walls on BOTH surfaces — ladder uc payload
        90/client 190 and probe_single_rung uc payload 90/client 100."""
        monkeypatch.setenv(UC_STEP_ENV, "90")
        calls = _fake_post_capture(monkeypatch, {"uc_residential": dict(UC_WIN)})
        result = dj_pt.run_probe_with_captcha_check(DURL, job_id=0)
        assert result.get("success") is True
        walls = _by_method(calls)
        assert walls["uc_residential"] == (90, 190), "ladder uc walls unchanged"
        assert walls["direct_http"] == (90, 190), "HTTP rungs untouched"

        calls2 = _fake_post_capture(monkeypatch, default=dict(UC_WIN))
        data = dj_pt.probe_single_rung(DURL, "uc_residential")
        assert data.get("success") is True
        assert calls2[-1][1] == 90, "reverify uc payload stays min(timeout_s, 120)"
        assert calls2[-1][2] == 100, "reverify uc client stays timeout_s + 10"


# ═══════════════════════════════════════════════════════════════════════════
# B — probe_single_rung uc floor ([B1]): the only production caller (graph.py
# reverify) passes NO timeout_s, so the raise must fire INSIDE on the method
# name. RED today: payload min(90, 120)=90 / client 100.
# ═══════════════════════════════════════════════════════════════════════════


class TestProbeSingleRungUcFloor:
    def test_probe_single_rung_uc_raise_on_default_call(self, monkeypatch):
        """probe_single_rung(url, "uc_residential") with NO timeout_s (the
        reverify shape): payload 300, client 340 — while direct_http with no
        timeout_s stays payload 90 / client 100 (byte-identical)."""
        calls = _fake_post_capture(monkeypatch, default=dict(UC_WIN))
        data = dj_pt.probe_single_rung(DURL, "uc_residential")
        assert data.get("success") is True, "the win flows through untouched"
        assert calls[-1][1] == 300, (
            f"RED: reverify uc payload is {calls[-1][1]} today (min(90, 120)) — "
            "the floor must fire inside on the uc_ method name"
        )
        assert calls[-1][2] == 340, (
            f"RED: reverify uc client is {calls[-1][2]} today (+10) — raised "
            "floors carry the +40 deadline margin"
        )

        calls2 = _fake_post_capture(monkeypatch, default=dict(UC_WIN))
        data2 = dj_pt.probe_single_rung(DURL, "direct_http")
        assert data2.get("success") is True
        assert calls2[-1][1] == 90, "non-uc payload stays min(timeout_s, 120)"
        assert calls2[-1][2] == 100, "non-uc client stays timeout_s + 10"


# ═══════════════════════════════════════════════════════════════════════════
# C — probe.py sustain ceiling: default 5, clamp 10.
# ═══════════════════════════════════════════════════════════════════════════


class TestSustainCountCeiling:
    def test_sustain_count_default_five_and_clamp_ten(self, monkeypatch):
        """_sustain_count(): default 5 (was 3); clamp ≤ 10 (was ≤ 5);
        malformed → 5; SCRAPER_PROBE_SUSTAIN_N=3 reproduces today exactly."""
        monkeypatch.delenv(SUSTAIN_N_ENV, raising=False)
        assert probe._sustain_count() == 5, (
            f"RED: default is {probe._sustain_count()} today — the ceiling "
            "moves 3 → 5 (owner-directed)"
        )
        monkeypatch.setenv(SUSTAIN_N_ENV, "15")
        assert probe._sustain_count() == 10, (
            f"RED: env 15 clamps to {probe._sustain_count()} today — the cap "
            "moves 5 → 10"
        )
        monkeypatch.setenv(SUSTAIN_N_ENV, "abc")
        assert probe._sustain_count() == 5, "malformed → the new default 5"
        monkeypatch.setenv(SUSTAIN_N_ENV, "3")
        assert probe._sustain_count() == 3, "=3 reproduces today exactly"


class TestUcSustainUnderRaisedBudget:
    def test_uc_sustains_five_under_raised_budget(self, monkeypatch, caller_budget):
        """The point of the raise: at caller_budget 300 the uc rung runs the
        FULL default sustain (5 fetches, 5 cold SB sessions) — and N=10 via
        env also fits. Wave-92 S5 harness: _FakeClock + 19s per session."""
        monkeypatch.setenv(SUSTAIN_DELAY_ENV, "0")
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        _FakeSB.clock_advance = clock.advance
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        caller_budget(300)
        try:
            out = probe._try_uc_residential(URL, "residential", timeout=60)
        finally:
            _FakeSB.clock_advance = None
        assert out is not None and out["success"] is True
        assert out["sustained_fetches"] == 5, (
            f"RED: default N sustains {out['sustained_fetches']} today — 3, "
            "not the new ceiling default 5"
        )
        assert len(_FakeSB.instances) == 5, "a NEW complete SB session per fetch"
        assert all(sb.opens == [URL] for sb in _FakeSB.instances), (
            "no instance opened twice (W91-11)"
        )
        assert sum(out["sustained_fetch_elapsed_s"]) < 220, (
            "5 × ~19s ≈ 95s — comfortably under the raised wall"
        )

        # N=10 (the new cap) also fits under caller_budget 300
        monkeypatch.setenv(SUSTAIN_N_ENV, "10")
        clock2 = _FakeClock()
        monkeypatch.setattr(probe, "time", clock2)
        _FakeSB.clock_advance = clock2.advance
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        try:
            out10 = probe._try_uc_residential(URL, "residential", timeout=60)
        finally:
            _FakeSB.clock_advance = None
        assert out10 is not None and out10["success"] is True
        assert out10["sustained_fetches"] == 10, (
            "the raised cap is real: 10 sustained fetches under budget 300"
        )
        assert len(_FakeSB.instances) == 10
        assert sum(out10["sustained_fetch_elapsed_s"]) < 220

    def test_uc_five_under_today_budget_fails_honest(self, monkeypatch, caller_budget):
        """[C1 shape] TODAY's 90s uc wall at the NEW default N=5: the loop
        ENTERS (cap 90-19-10=61 ≥ one refetch) and dies MID-LOOP around
        fetch 3-4 with sustained_fail_reason="budget" — never single-shot
        GOOD, never an entry fail. Locks BOTH the companion's necessity and
        the true failure shape; stays green post-change."""
        clock = _FakeClock()
        monkeypatch.setattr(probe, "time", clock)
        _FakeSB.clock_advance = clock.advance
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        caller_budget(90)
        try:
            out = probe._try_uc_residential(URL, "residential", timeout=60)
        finally:
            _FakeSB.clock_advance = None
        assert out is not None and out["success"] is False, (
            f"RED-shape: at today's N=3 the 90s wall FITS (3×19s+delays < 90) "
            f"so the rung PASSES (success={out.get('success')}, "
            f"fetches={out.get('sustained_fetches')}) — at N=5 it must fail "
            "mid-loop instead"
        )
        assert out["blocked"] is False, "a budget death is not a block"
        assert out["sustained_fail_reason"] == "budget"
        assert out["sustained_fetches"] in (3, 4), (
            f"mid-loop (got {out['sustained_fetches']}) — never the loop-entry "
            "floor (1) and never a full pass"
        )
        assert out["sustained_ok"] is False
        assert len(_FakeSB.instances) == out["sustained_fetches"], (
            "one session per recorded fetch"
        )


class TestProbeSingleServerModelCeiling:
    """[wave-93 E2E-caught] /probe-single's SingleProbeRequest caps timeout at
    le=120 — the raised uc payload (300) is a 422 BEFORE any fetch. The
    round-1 wall map verified ProbeRequest (the /probe model, le=300) but
    missed this sibling model. The two models must agree: a uc-shaped payload
    the django floor sends must be ACCEPTABLE to the server model. Source pin
    (browser_service/server.py cannot be imported in the django test env —
    fastapi lives only in the browser_service image)."""

    def _single_probe_request_timeout_field(self, src: str) -> str:
        import ast as _ast

        tree = _ast.parse(src)
        for node in _ast.walk(tree):
            if (
                isinstance(node, _ast.ClassDef)
                and node.name == "SingleProbeRequest"
            ):
                for stmt in node.body:
                    if (
                        isinstance(stmt, _ast.AnnAssign)
                        and getattr(stmt.target, "id", "") == "timeout"
                    ):
                        return _ast.unparse(stmt)
        raise AssertionError("SingleProbeRequest.timeout field not found")

    def test_single_probe_request_accepts_uc_payload_ceiling(self):
        import pathlib

        src = pathlib.Path(
            pathlib.Path(__file__).resolve().parent.parent
            / "browser_service"
            / "server.py"
        ).read_text(encoding="utf-8")
        field = self._single_probe_request_timeout_field(src)
        assert "le=120" not in field, (
            "RED [E2E-caught]: SingleProbeRequest.timeout still caps at 120 — "
            f"the raised uc payload (300) is a 422 before any fetch; got: {field}"
        )
        assert "le=300" in field, (
            "the uc payload ceiling (300, matching ProbeRequest) must be "
            f"legal on /probe-single too; got: {field}"
        )
