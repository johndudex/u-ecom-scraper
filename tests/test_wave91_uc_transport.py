"""[wave-91 Surfaces B + F] browser_service uc transport: probe rung,
capacity seam, /navigate uc arm, runner env staging.

Surface B — the ``uc_residential`` probe rung (LAST in the escalation ladder,
SeleniumBase UC mode + the src.uc_relay auth relay). seleniumbase IS
importable in the django image but the seam is deliberately sys.modules
(monkeypatch.setitem — round-2 minor 5), never setattr on the real module.

Surface F — /navigate accepts stealth/method_hint "uc" for the fetch shape
only (no actions, residential tier only), routed AFTER the W4 memory gate and
NAVIGATE_SEMAPHORE (critique F8), with the SB work in probe._navigate_uc_fetch.

Runner staging — SCRAPER_UC_RELAY_PORT staged for STEALTH_BROWSER=uc drafts
(D11), BROWSER_CDP_ENDPOINT popped for cloak AND uc.

server.py imports fastapi (absent in the django test image), so server
contracts are asserted against SOURCE (the test_w4_w5 pattern); probe.py and
scraper_runner.py load via the stub-package pattern (test_wave14).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave91_uc_transport.py -q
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
SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")
RUNNER_PATH = os.path.join(ROOT, "browser_service", "scraper_runner.py")


# ── loaders ────────────────────────────────────────────────────────────────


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


# ── fixtures ───────────────────────────────────────────────────────────────

_FILLER = ("<p>Durable granite-gray fabric with a compression-molded shell, "
           "weatherproof zipper, and a lifetime warranty. </p>")


def _page_html(title: str, marker: str = "") -> str:
    body = f"<h1>{title}</h1><span>{marker}</span>" + _FILLER * 60
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body>{body}</body></html>"
    )


CLEAN_HTML = _page_html("Camino 20 Tote Bag | Example Outfitters")
PX_HTML = _page_html(
    "Attention Required", marker="px-captcha unusual activity press & hold"
)


class _FakeSB:
    """Minimal SeleniumBase SB context manager for the uc seam."""

    source_html = CLEAN_HTML
    title_text = "Camino 20 Tote Bag | Example Outfitters"
    instances: list = []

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

    def uc_gui_handle_captcha(self):
        self.captcha_calls += 1
        raise RuntimeError("no keyring in unit test — must be swallowed")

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


@pytest.fixture(autouse=True)
def _kill_switch_default_on(monkeypatch):
    # [wave-93.5] the SCRAPER_UC_TRANSPORT switch is deleted; the env name
    # stays a delenv'd no-op so stray values cannot leak between tests.
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)


# ── Surface B: ladder + rung ───────────────────────────────────────────────


class TestUcRungLadder:
    def test_escalation_steps_append_uc_last(self):
        """uc_residential is the LAST rung (politeness), exactly one uc_*."""
        assert probe.ESCALATION_STEPS[-1] == ("uc_residential", "residential")
        uc_entries = [s for s in probe.ESCALATION_STEPS if s[0].startswith("uc_")]
        assert uc_entries == [("uc_residential", "residential")]

    def test_active_steps_keep_uc_with_switch_off(self, monkeypatch):
        # [wave-93.5] dead-switch regression: env=0 must NOT filter the rung —
        # uc_residential stays LAST (availability is checked at rung time).
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
        names = [name for name, _tier in probe.active_escalation_steps()]
        assert names[-1] == "uc_residential"
        uc_entries = [n for n in names if n.startswith("uc_")]
        assert uc_entries == ["uc_residential"]

    def test_dispatch_routes_uc_residential(self, monkeypatch):
        calls: list = []
        monkeypatch.setattr(
            probe,
            "_try_uc_residential",
            lambda url, tier, timeout=None, country=None, launch_hook=None:
                calls.append((url, tier, timeout)) or {"success": False},
        )
        out = probe._dispatch_step(
            "uc_residential", "https://example.com/p/1", 120, country="us"
        )
        assert out is not None
        assert calls == [("https://example.com/p/1", "residential", 60)]
        # no wildcard uc_ catch: an unknown uc_* name falls through to None
        assert probe._dispatch_step("uc_bogus", "https://example.com", 60) is None

    def test_tier_guard_skips_uc_without_creds(self, monkeypatch):
        """No residential creds configured → run_probe never launches uc."""
        launched: list = []
        monkeypatch.setattr(
            probe, "_try_direct_http", lambda *a, **k: None
        )
        monkeypatch.setattr(probe, "_try_fingerprint", lambda *a, **k: None)
        monkeypatch.setattr(probe, "_try_playwright", lambda *a, **k: None)
        monkeypatch.setattr(probe, "_try_cloak", lambda *a, **k: None)
        monkeypatch.setattr(
            probe,
            "_try_uc_residential",
            lambda *a, **k: launched.append(a) or None,
        )
        fake_cfg = SimpleNamespace(build_proxy_url=lambda tier, country=None: None)
        monkeypatch.setattr(probe, "get_proxy_config", lambda: fake_cfg)
        probe.run_probe("https://example.com/p/1", country="us")
        assert launched == [], "uc rung launched without residential creds"

        # counterfactual: with creds configured the rung IS launched
        fake_cfg.build_proxy_url = lambda tier, country=None: (
            "http://u:p@h:1" if tier == "residential" else None
        )
        probe.run_probe("https://example.com/p/1", country="us")
        assert len(launched) == 1


class TestTryUcResidential:
    def test_try_uc_returns_cloak_shaped_result(self, monkeypatch):
        # [wave-92→93.5] the sustain switch is gone; the CLEAN_HTML success
        # half now sustains (session-per-fetch), so the knobs are pinned to
        # the cheapest honest sequence (N=2, no delay) and the pin stays a
        # KEY-SHAPE pin. The PX_HTML half in this same method (and
        # test_try_uc_single_session's session pin) fail the initial gate,
        # so sustain never engages there; the session-per-fetch model is
        # wave-92's S5 surface.
        monkeypatch.setenv(probe.SUSTAIN_N_ENV, "2")
        monkeypatch.setenv(probe.SUSTAIN_DELAY_ENV, "0")
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        result = probe._try_uc_residential(
            "https://example.com/p/1", "residential", timeout=60
        )
        assert result is not None
        assert result["method"] == "uc_residential"
        assert result["proxy_tier"] == "residential"
        assert result["success"] is True
        assert result["needs_browser"] is True
        assert result["needs_stealth"] is True
        assert result["needs_uc"] is True
        assert result["blocked"] is False
        assert result["selector_results"] == "Skipped — selenium session"
        assert "needs_akamai_bypass" not in result or (
            result["needs_akamai_bypass"] is False
        )

        # PX-marker html: honest blocked, and NEVER a bypass request (D12 —
        # the bypass arm re-runs cloak at this tier, which already failed)
        _arm_uc_rung(monkeypatch, PX_HTML)
        blocked = probe._try_uc_residential(
            "https://example.com/p/1", "residential", timeout=10
        )
        assert blocked is not None
        assert blocked["success"] is False
        assert blocked["blocked"] is True
        assert blocked.get("needs_akamai_bypass") is False

    # [wave-93.5] test_try_uc_kill_switch_returns_none is dropped: the
    # SCRAPER_UC_TRANSPORT switch is deleted — the rung's unavailability is
    # now only tier/capacity/relay (pinned by test_try_uc_admission_gate and
    # the tier-guard test); dead-switch pin lives in
    # tests/test_wave935_bs_switch_removal.py.

    def test_try_uc_single_session(self, monkeypatch):
        """ONE uc_open_with_reconnect per SB session (W91-11); a blocked page
        gets exactly ONE best-effort captcha handle, exception swallowed."""
        _arm_uc_rung(monkeypatch, PX_HTML)
        hooks: list = []
        result = probe._try_uc_residential(
            "https://example.com/p/1",
            "residential",
            timeout=10,
            launch_hook=lambda ctx: hooks.append(ctx),
        )
        assert len(_FakeSB.instances) == 1, "exactly one SB session"
        sb = _FakeSB.instances[0]
        assert sb.opens == ["https://example.com/p/1"]
        assert sb.reconnect_time == 4
        assert sb.captcha_calls == 1, "exactly one best-effort captcha handle"
        assert result is not None and result["needs_akamai_bypass"] is False
        # orphan hygiene (F9): the pid is captured AFTER the reconnect and
        # handed to the launch hook via a .root_pid attribute
        assert hooks and hooks[0].root_pid == 424242

    def test_try_uc_admission_gate(self, monkeypatch):
        """The /probe walk has NO per-rung admission (F3) — the rung checks
        capacity itself and refuses to launch when over the line."""
        _arm_uc_rung(monkeypatch, CLEAN_HTML)
        monkeypatch.setattr(probe, "_cgroup_memory_ratio", lambda: 0.99)
        assert probe._try_uc_residential(
            "https://example.com/p/1", "residential", timeout=10
        ) is None
        assert _FakeSB.instances == []
        monkeypatch.setattr(probe, "_cgroup_memory_ratio", lambda: 0.10)
        monkeypatch.setattr(probe, "probe_slots_available", lambda: False)
        assert probe._try_uc_residential(
            "https://example.com/p/1", "residential", timeout=10
        ) is None
        assert _FakeSB.instances == []


# ── Surface F: /navigate minimal uc arm ────────────────────────────────────


def _navigate_body() -> str:
    src = _server_src()
    i = src.index('@app.post("/navigate")')
    return src[i:]


class TestNavigateUcArm:
    def test_navigate_accepts_uc_fetch_shape(self):
        """stealth/method_hint validation accepts "uc"; the fetch shape is
        enforced with 400s (no actions, residential tier only) — D7."""
        nav = _navigate_body()
        assert 'request.stealth not in ("auto", "cloak", "none", "uc")' in nav
        assert 'method not in ("playwright", "cloak", "uc")' in nav
        # fetch-shape 400s, explicit messages
        assert "uc transport is fetch-only" in nav
        i_actions = nav.index("if request.actions:")
        assert "400" in nav[i_actions:i_actions + 600]
        i_tier = nav.index('if request.proxy_tier != "residential":')
        assert "400" in nav[i_tier:i_tier + 600]

    def test_navigate_uc_uses_relay(self):
        """_navigate_uc_fetch (probe.py) gets its proxy via the relay port —
        never inline creds. [wave-93.5] the kill-switch guard source pin is
        deleted (the switch is gone); the relay-port guard STAYS."""
        with open(PROBE_PATH, encoding="utf-8") as fh:
            psrc = fh.read()
        i = psrc.index("def _navigate_uc_fetch")
        j = psrc.index("\ndef ", i + 10)
        fn = psrc[i:j]
        assert "get_relay_port" in fn
        assert "SCRAPER_UC_TRANSPORT" not in fn
        assert "uc relay unavailable" in fn
        assert "_try_uc_residential" in fn

    def test_navigate_uc_after_gates(self):
        """Critique F8: the uc arm routes AFTER the W4 memory gate and inside
        NAVIGATE_SEMAPHORE — same admission discipline as the browser arms."""
        nav = _navigate_body()
        i_gate = nav.index("NAVIGATE_MEMORY_GATE_RATIO > 0:")
        i_sem = nav.index("async with NAVIGATE_SEMAPHORE:")
        i_uc = nav.index('if method == "uc":', i_sem)
        assert i_gate < i_sem < i_uc, (
            "uc arm must sit after the W4 memory gate and the semaphore"
        )
        assert "_navigate_uc_fetch" in nav[i_uc:i_uc + 900]


# ── Runner env staging (D11): real-subprocess pattern (test_wave14) ────────


def _load_runner():
    """Load scraper_runner.py without the real package __init__ (fastapi)."""
    pkg_name = "browser_service"
    saved = sys.modules.get(pkg_name)
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [os.path.join(ROOT, "browser_service")]
    sys.modules[pkg_name] = pkg
    try:
        spec = importlib.util.spec_from_file_location(
            "browser_service.scraper_runner", RUNNER_PATH
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["browser_service.scraper_runner"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules[pkg_name] = saved
        else:
            sys.modules.pop(pkg_name, None)


@pytest.fixture()
def runner():
    mod = _load_runner()
    mod._ACTIVE_RUNS.clear()
    yield mod
    mod._ACTIVE_RUNS.clear()


ENV_PROBE = (
    "import os\n"
    "print('cdp=' + os.environ.get('BROWSER_CDP_ENDPOINT', '<absent>'))\n"
    "print('relay=' + os.environ.get('SCRAPER_UC_RELAY_PORT', '<absent>'))\n"
)


def _env_lines(result: dict) -> dict:
    return dict(
        ln.split("=", 1) for ln in result["stdout"].splitlines() if "=" in ln
    )


class TestRunnerUcStaging:
    def test_runner_pop_and_relay_port_for_uc(self, runner, monkeypatch, tmp_path):
        """STEALTH_BROWSER=uc: the CDP endpoint is popped AND the relay port
        is staged into the REAL subprocess env (D11); cloak unchanged; plain
        still sets the CDP endpoint."""
        script = tmp_path / "env_probe.py"
        script.write_text(ENV_PROBE)
        monkeypatch.setattr(runner, "_stage_uc_relay_port", lambda: 45678)

        result = runner._run_scraper_script_impl(
            str(script), timeout=60, max_retries=1,
            env_overrides={"STEALTH_BROWSER": "uc"},
        )
        assert result["returncode"] == 0, result["stderr"][:300]
        lines = _env_lines(result)
        assert lines["cdp"] == "<absent>", "uc drafts must not get the shared CDP"
        assert lines["relay"] == "45678"

        result = runner._run_scraper_script_impl(
            str(script), timeout=60, max_retries=1,
            env_overrides={"STEALTH_BROWSER": "cloak"},
        )
        lines = _env_lines(result)
        assert lines["cdp"] == "<absent>"
        assert lines["relay"] == "<absent>", "cloak staging unchanged by wave-91"

        result = runner._run_scraper_script_impl(str(script), timeout=60, max_retries=1)
        lines = _env_lines(result)
        assert lines["cdp"].startswith("http://127.0.0.1:")
        assert lines["relay"] == "<absent>"

    def test_runner_source_pins_uc_relay_staging(self):
        """Source locks: pop rule covers the shared self-launch flavor set
        ([wave-93.3 D5] constant, single-sourced runner-side; server.py's
        ensure-skip guard imports it); the port env name and the
        src.uc_relay loader-injection contract are present."""
        src = open(RUNNER_PATH, encoding="utf-8").read()
        assert "if _stealth in STEALTH_SELF_LAUNCH_FLAVORS:" in src
        assert 'STEALTH_SELF_LAUNCH_FLAVORS = ("cloak", "uc")' in src
        assert 'env["SCRAPER_UC_RELAY_PORT"]' in src
        assert "uc_relay.set_credential_loader" in src
        assert "uc_relay.get_relay_port" in src
        assert "residential_upstream_loader" in src


# ── Surface D: strategy semantics (django side, wave28 style) ──────────────


class TestUcStrategySemantics:
    """[wave-91 Surface D] constants.STEALTH_METHOD_PREFIXES widening +
    the graph's recipe/reverify uc arms (D6 precedence, legacy-alias lock).
    Plain dict fixtures into the real graph helpers — test_wave28 pattern."""

    def _derive_state(self, method="uc_residential", rendering="unknown", form="GET"):
        return {
            "url": "https://www.yeti.com/drayton-hatch-42l",
            "probe_result": {
                "connectivity": {"method_that_worked": method},
                "anti_bot": {"detected": False},
            },
            "navigation_analysis": {
                "rendering_verified": rendering,
                "search": {"form_method": form},
            },
        }

    def test_uc_method_derives_http_navigation_residential(self):
        """The uc rung derives http_navigation (D6: uc-ness travels via
        method_that_worked + recipe.stealth — never a new strategy name),
        keeps its residential tier, and stamps the uc recipe flavor."""
        from agents.graph import _derive_strategy

        analysis = _derive_strategy(self._derive_state())
        assert analysis["strategy"] == "http_navigation"
        assert analysis["proxy_tier"] == "residential"
        assert analysis["access_recipe"]["stealth"] == "uc"
        assert analysis["access_recipe"]["discovery_proxy_tier"] == "residential"
        assert analysis["access_recipe"]["needs_browser"] is True

    def test_uc_method_with_browser_rendering_still_navigation(self):
        """rendering=browser + GET + a uc method_that_worked: the stealth arm
        (now matching uc_*) keeps http_navigation — never bare playwright."""
        from agents.graph import _derive_strategy

        analysis = _derive_strategy(
            self._derive_state(rendering="browser", form="GET")
        )
        assert analysis["strategy"] == "http_navigation"

    def test_enforce_leaves_uc_navigation(self, tmp_path, monkeypatch):
        """_enforce_anti_bot_strategy must not rewrite a uc-proven
        http_navigation pick — it already IS the anti-bot strategy."""
        import agents.graph as graph

        monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
        analysis = {
            "strategy": "http_navigation",
            "scraping_mechanism": "http_navigation",
            "scraping_method": "http_navigation",
            "recommended_strategy": "http_navigation",
            "proxy_tier": "residential",
            "connectivity": {"method_that_worked": "uc_residential"},
            "anti_bot": {"detected": True},
        }
        out = graph._enforce_anti_bot_strategy(
            analysis, "yeti", "scraper_analysis.json"
        )
        assert out["strategy"] == "http_navigation"
        assert out["scraping_mechanism"] == "http_navigation"
        assert out["connectivity"]["method_that_worked"] == "uc_residential"

    def test_reverify_uc_rung_remeasures_itself(self):
        """A uc pick's transport evidence is the uc rung — the re-verify must
        re-measure uc_residential itself, not re-run the cloak rung the
        ladder already failed before uc ever launched."""
        from agents.graph import _reverify_probe_rung

        analysis = {"strategy": "http_navigation", "proxy_tier": "residential"}
        assert _reverify_probe_rung(analysis, "uc_residential") == "uc_residential"

    def test_legacy_uc_chrome_reverify_unchanged(self):
        """Regression lock: the LEGACY uc_chrome_* names still resolve to the
        cloak rung (they are cloak aliases server-side; the bare uc_ prefix
        must not swallow them)."""
        from agents.graph import _reverify_probe_rung

        analysis = {"strategy": "http_navigation", "proxy_tier": "residential"}
        assert (
            _reverify_probe_rung(analysis, "uc_chrome_residential")
            == "cloak_residential"
        )

    def test_prefix_widening_is_widening_only(self):
        """uc_ joins STEALTH_METHOD_PREFIXES — every NON-stealth method's
        startswith result must be identical to the old tuple's."""
        from agents import constants

        methods = [
            "direct_http",
            "direct_http_residential",
            "fingerprint_chrome_none",
            "fingerprint_safari184_residential",
            "playwright_none",
            "playwright_datacenter",
            "browser_none",
            "http_ok",
            "",
        ]
        old = ("uc_chrome", "cloak")
        for m in methods:
            assert m.startswith(old) == m.startswith(
                constants.STEALTH_METHOD_PREFIXES
            ), m
        # the widening itself: uc_residential is now stealth-proven, and the
        # kept uc_chrome entry still matches its legacy names
        assert "uc_residential".startswith(constants.STEALTH_METHOD_PREFIXES)
        assert "uc_chrome_residential".startswith(constants.STEALTH_METHOD_PREFIXES)

    def test_recipe_flavor_precedence_mixed_methods(self):
        """D6 precedence: uc wins ONLY from the PDP method AND the residential
        tier — PDP cloak + listing uc keeps the cloak expression."""
        from agents.graph import _derive_strategy

        uc_pdp = self._derive_state(method="uc_residential")
        uc_pdp["probe_result"]["listing_connectivity"] = {
            "method_that_worked": "cloak_residential"
        }
        out = _derive_strategy(uc_pdp)
        assert out["access_recipe"]["stealth"] == "uc"
        assert out["proxy_tier"] == "residential"

        cloak_pdp = self._derive_state(method="cloak_residential")
        cloak_pdp["probe_result"]["listing_connectivity"] = {
            "method_that_worked": "uc_residential"
        }
        out = _derive_strategy(cloak_pdp)
        assert out["access_recipe"]["stealth"] == "cloak"


# ── Surface E: runtime / selection / writer / template ─────────────────────

TEMPLATE_PATH = os.path.join(ROOT, "templates", "undetected_chromedriver_scraper.py")


class TestStealthEnvUcFlavor:
    """run_execution._stealth_browser_flavor + _stealth_env — the uc flavor
    stages UC mode (relay contract), everything else stays cloak."""

    def test_stealth_env_uc_flavor(self, monkeypatch):
        """Exact-dict (wave15 style). Fixture constraints (so the shape cannot
        flake): input_mode=url_list so the fingerprint exit reads the recipe's
        PDP tier and this fixture's recipe carries NO proxy_tier (the staged
        SCRAPER_PROXY_TIER comes from the measured uc rung's suffix), the
        recipe's discovery tier equals the PDP tier (same-tier omission),
        and SCRAPER_FINGERPRINT_TIER_EXIT is unset (an ambient pre-set value
        would defer staging — the kill-switch MUST at run_execution)."""
        from agents.nodes.run_execution import _stealth_env

        monkeypatch.delenv("SCRAPER_FINGERPRINT_TIER_EXIT", raising=False)
        state = {
            "input_mode": "url_list",
            "probe_result": {"method": "uc_residential"},
            "scraper_analysis": {
                "access_recipe": {
                    "stealth": "uc",
                    "discovery_proxy_tier": "residential",
                },
            },
        }
        assert _stealth_env(state) == {
            "STEALTH_BROWSER": "uc",
            "SCRAPER_PROXY_TIER": "residential",
        }

    def test_stealth_env_cloak_unchanged(self, monkeypatch):
        """Regression lock: a cloak-proven site stages cloak exactly as
        before the uc flavor existed (same fixture shape as the uc case)."""
        from agents.nodes.run_execution import _stealth_env

        monkeypatch.delenv("SCRAPER_FINGERPRINT_TIER_EXIT", raising=False)
        state = {
            "input_mode": "url_list",
            "probe_result": {"method": "cloak_residential"},
            "scraper_analysis": {
                "access_recipe": {
                    "stealth": "cloak",
                    "discovery_proxy_tier": "residential",
                },
            },
        }
        assert _stealth_env(state) == {
            "STEALTH_BROWSER": "cloak",
            "SCRAPER_PROXY_TIER": "residential",
        }

    def test_stealth_env_uc_resume_from_recipe(self):
        """RESUME HOLE (round-2 F-major-3): a resumed uc job with a sparse
        probe_result has NO measured method — the recipe pair
        (stealth=uc + proxy_tier=residential) must carry the flavor itself,
        else the job silently falls to cloak, stages no relay port, and the
        template's src.proxy self-relay re-opens the 407 death."""
        from agents.nodes.run_execution import (
            _stealth_browser_flavor,
            _stealth_env,
        )

        state = {
            "input_mode": "url_list",
            "probe_result": {},
            "scraper_analysis": {
                "access_recipe": {"stealth": "uc", "proxy_tier": "residential"},
            },
        }
        assert _stealth_browser_flavor(state) == "uc"
        env = _stealth_env(state)
        assert env["STEALTH_BROWSER"] == "uc"
        assert env["SCRAPER_PROXY_TIER"] == "residential"

    def test_flavor_prefers_pdp_method_over_recipe_mix(self):
        """D6: PDP cloak + a uc listing keeps cloak — the uc flavor never
        derives from the listing rung alone."""
        from agents.nodes.run_execution import _stealth_browser_flavor

        state = {
            "probe_result": {
                "method": "cloak_residential",
                "listing_connectivity": {"method_that_worked": "uc_residential"},
            },
            "scraper_analysis": {
                "access_recipe": {"stealth": "cloak", "proxy_tier": "residential"},
            },
        }
        assert _stealth_browser_flavor(state) == "cloak"


class TestTemplateSelectorUc:
    def _state(self, recipe_stealth="uc", method="uc_residential"):
        return {
            "probe_result": {
                "connectivity": {"method_that_worked": method},
            },
            "scraper_analysis": {
                "strategy": "http_navigation",
                "access_recipe": {
                    "stealth": recipe_stealth,
                    "proxy_tier": "residential",
                },
            },
        }

    def test_uc_recipe_selects_uc_template(self):
        from agents.template_selector import select_template_file

        assert (
            select_template_file(self._state())
            == "undetected_chromedriver_scraper.py"
        )

    def test_uc_measured_method_selects_uc_template(self):
        """Even without a uc recipe (a hand-built analysis), a measured uc
        rung routes to the UC template."""
        from agents.template_selector import select_template_file

        state = self._state(recipe_stealth="none")
        assert (
            select_template_file(state) == "undetected_chromedriver_scraper.py"
        )

    def test_cloak_recipe_keeps_http_navigation_template(self):
        from agents.template_selector import select_template_file

        assert select_template_file(
            self._state(recipe_stealth="cloak", method="cloak_residential")
        ) == "http_navigation_scraper.py"


class TestTemplateRelayKwargs:
    def test_template_relay_kwargs_arm(self):
        """Source locks on the UC template: the extension path is GONE (it is
        the 407-dialog poison generator — D10), the relay contract is in, and
        the untouched per-page-session / --no-proxy / SCRAPING_METHOD
        contracts survive."""
        src = open(TEMPLATE_PATH, encoding="utf-8").read()
        assert "SCRAPER_UC_RELAY_PORT" in src
        assert "--proxy-server=http://127.0.0.1:" in src
        assert "src.uc_relay" in src or "from src import uc_relay" in src
        assert "connect_ex" in src, "the staged port must be liveness-probed (F14)"
        assert "extension_zip" not in src
        assert "_make_proxy_auth_extension" not in src
        assert "zipfile" not in src
        assert "import tempfile" not in src
        # untouched contracts
        assert "--no-proxy" in src
        assert 'SCRAPING_METHOD = "seleniumbase_uc"' in src
        assert "with SB(**_make_sb_kwargs(no_proxy=no_proxy)) as sb:" in src

    def test_shell_tools_stages_uc(self):
        """The tester's run_scraper stages the SAME flavor execution does —
        the uc arm sits BEFORE the cloak arms (an anti-bot-flagged uc job
        stages uc, never cloak)."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "tools", "shell_tools.py"),
            encoding="utf-8",
        ).read()
        assert "_stealth_browser_flavor" in src
        assert '"STEALTH_BROWSER": "uc"' in src
        assert src.index('"STEALTH_BROWSER": "uc"') < src.index(
            '"STEALTH_BROWSER": "cloak"'
        )

    def test_transport_wall_tuple_includes_uc(self):
        """Critique F11: uc-proven jobs keep the TRANSPORT WALL hint when the
        tested draft's fetches were rejected — the tuple must match uc_*."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "subagents.py"),
            encoding="utf-8",
        ).read()
        assert '("playwright", "cloak", "uc_chrome", "browser", "stealth", "uc_")' in src


class TestWriterUcNote:
    """BLOCKER-1 (critique F1): the writer of a uc-flavored draft must get
    the uc contract, not the http_navigation cloak playbook."""

    def _state(self, recipe_stealth="uc", method="uc_residential"):
        return {
            "site_slug": "yeti",
            "url": "https://www.yeti.com/drayton-hatch-42l",
            "input_mode": "url_list",
            "probe_result": {
                "connectivity": {"method_that_worked": method},
                "anti_bot": {"detected": True},
            },
            "site_analysis": {},
            "scraper_analysis": {
                "strategy": "http_navigation",
                "proxy_tier": "residential",
                "method_that_worked": method,
                "access_recipe": {
                    "stealth": recipe_stealth,
                    "proxy_tier": "residential",
                    "discovery_proxy_tier": "residential",
                    "needs_browser": True,
                    "fingerprint_profile": None,
                    "evidence": f"pdp_method={method}; listing_method=not_probed",
                },
            },
            "navigation_analysis": {},
        }

    def test_writer_message_uc_note_not_cloak(self):
        """Anti-bot ARMED (the widening arms it from the uc rung alone) — the
        motivating path where the cloak note used to win and tell the writer
        the exact opposite of the UC template's contract."""
        from agents.subagents import build_code_writer_message
        from agents.tools.context import clear_tool_context, update_probe_result

        update_probe_result({"method": "uc_residential", "blocked": True})
        try:
            msgs = build_code_writer_message(self._state())
            text = "\n".join(str(getattr(m, "content", m)) for m in msgs)
        finally:
            clear_tool_context()
        assert "SCRAPER_UC_RELAY_PORT" in text, "the uc contract note is missing"
        assert "undetected_chromedriver_scraper.py" in text
        # the cloak playbook must NOT be handed to a uc draft
        assert 'stealth: "cloak"` in the /navigate payload' not in text
        assert "Do NOT import playwright or selenium" not in text
        # the uc note carries the D6 navigation pairing + per-page rule
        assert "fresh SeleniumBase SB() session" in text or "per-page" in text

    def test_template_hint_uc(self):
        """Mechanism hint mapping: uc-flavored → UC template;
        http_navigation WITHOUT uc keeps http_navigation_scraper (regression)."""
        from agents.subagents import build_code_writer_message

        msgs = build_code_writer_message(self._state())
        text = "\n".join(str(getattr(m, "content", m)) for m in msgs)
        assert "templates/undetected_chromedriver_scraper.py" in text

        plain = build_code_writer_message(
            self._state(recipe_stealth="cloak", method="cloak_residential")
        )
        plain_text = "\n".join(str(getattr(m, "content", m)) for m in plain)
        assert "templates/http_navigation_scraper.py" in plain_text

    def test_writer_message_cloak_regression(self):
        """A cloak-proven anti-bot http_navigation draft still gets the
        /navigate cloak playbook (the uc arm must not have swallowed it)."""
        from agents.subagents import build_code_writer_message
        from agents.tools.context import clear_tool_context, update_probe_result

        update_probe_result({"method": "cloak_residential", "blocked": True})
        try:
            msgs = build_code_writer_message(
                self._state(recipe_stealth="cloak", method="cloak_residential")
            )
            text = "\n".join(str(getattr(m, "content", m)) for m in msgs)
        finally:
            clear_tool_context()
        assert 'stealth: "cloak"` in the /navigate payload' in text
        assert "templates/http_navigation_scraper.py" in text


class TestDraftSafetyUcExemption:
    """The ladder gates take NO state — the uc exemption travels through the
    optional ``probe_method`` kwarg threaded from the graph call sites."""

    def _write_draft(self, tmp_path):
        path = tmp_path / "scraper_draft.py"
        path.write_text(
            "import requests\n\n\ndef fetch(url):\n"
            "    return requests.get(url)\n",
            encoding="utf-8",
        )
        return str(path)

    def test_plain_nav_draft_still_gated(self, tmp_path):
        from agents.draft_safety import ladder_preservation_violation

        assert (
            ladder_preservation_violation(
                self._write_draft(tmp_path), "list_page", "http_navigation"
            )
            is not None
        )

    def test_uc_probe_method_exempts(self, tmp_path):
        from agents.draft_safety import ladder_preservation_violation

        assert (
            ladder_preservation_violation(
                self._write_draft(tmp_path),
                "list_page",
                "http_navigation",
                probe_method="uc_residential",
            )
            is None
        )

    def test_uc_resume_marker_exempts(self, tmp_path):
        from agents.draft_safety import ladder_preservation_violation

        assert (
            ladder_preservation_violation(
                self._write_draft(tmp_path),
                "list_page",
                "http_navigation",
                probe_method="uc",
            )
            is None
        )

    def test_cloak_method_still_gated(self, tmp_path):
        from agents.draft_safety import ladder_preservation_violation

        assert (
            ladder_preservation_violation(
                self._write_draft(tmp_path),
                "list_page",
                "http_navigation",
                probe_method="cloak_residential",
            )
            is not None
        )

    def test_repair_ladder_violation_exempts_uc(self, tmp_path):
        from agents.draft_safety import repair_ladder_violation

        src = open(self._write_draft(tmp_path), encoding="utf-8").read()
        assert repair_ladder_violation(src, "http_navigation") is not None
        assert (
            repair_ladder_violation(
                src, "http_navigation", probe_method="uc_residential"
            )
            is None
        )

    def test_uc_probe_signal_from_state(self):
        from agents.draft_safety import uc_probe_signal

        assert (
            uc_probe_signal({"probe_result": {"method": "uc_residential"}})
            == "uc_residential"
        )
        assert uc_probe_signal({
            "scraper_analysis": {
                "access_recipe": {"stealth": "uc", "proxy_tier": "residential"}
            }
        }) == "uc"
        assert (
            uc_probe_signal({"probe_result": {"method": "cloak_residential"}})
            == ""
        )
        assert uc_probe_signal({}) == ""

    def test_all_four_gate_call_sites_thread_the_signal(self):
        """Source lock: EVERY ladder-gate call site carries the exemption —
        the plan named graph.py's two (repair + tester gate); grep shows four
        total. Missing one would let the testing routing or the execution
        refusal block a uc draft the writer note told NOT to wire the ladder."""
        rat = open(
            os.path.join(ROOT, "webapp", "agents", "nodes", "route_after_testing.py"),
            encoding="utf-8",
        ).read()
        rex = open(
            os.path.join(ROOT, "webapp", "agents", "nodes", "run_execution.py"),
            encoding="utf-8",
        ).read()
        g = open(
            os.path.join(ROOT, "webapp", "agents", "graph.py"), encoding="utf-8"
        ).read()
        assert rat.count("probe_method=uc_probe_signal(state)") == 1
        assert rex.count("probe_method=uc_probe_signal(state)") == 1
        assert g.count("probe_method=uc_probe_signal(state)") == 2


class TestUCBlockClassifier:
    """[wave-91 E2E-1 regression] The shared _classify_block false-positives on
    real content pages: BLOCK_PATTERNS generic substrings ("please enable
    javascript" noscript tags, "blocked" CSP/JS strings, "referenceerror")
    live in the first 5000 chars of a healthy 185KB PDP. yeti.com E2E run 1
    fetched the FULL page (bytes=185417, byte-identical to spike W91-12) and
    the borrowed classifier rejected it block=antibot. The uc rung classifies
    with PX-class challenge markers anywhere + generic markers on small pages
    only — the honest content-aware discrimination the spike validated."""

    def _classifier(self):
        probe = _load_probe()
        return probe._classify_uc_block

    @staticmethod
    def _content_page() -> str:
        head = (
            "<html dir=\"ltr\" lang=\"en\"><head><meta charset=\"utf-8\">"
            "<noscript>Please enable JavaScript to use this site.</noscript>"
            "<meta http-equiv=\"Content-Security-Policy\" "
            "content=\"default-src 'self'; report-uri /csp; child-src 'none' (blocked)\">"
            "<script>try{init()}catch(e){console.warn('ReferenceError shim')}</script>"
            "<title>Camino 20 Carryall | YETI</title></head><body>"
        )
        filler = ("<div class='product'>Camino 20 Tote</div><span class='price'>$200.00</span>") * 750
        return head + filler + "</body></html>"

    def test_real_content_page_not_blocked(self):
        page = self._content_page()
        assert len(page) > 55000
        assert "please enable javascript" in page.lower()
        assert "blocked" in page.lower()
        assert "referenceerror" in page.lower()
        assert self._classifier()(page) is None

    def test_px_challenge_blocked(self):
        page = ("<html><body><div id=\"px-captcha\">Press &amp; Hold to continue</div>" + "<p>challenge</p>" * 12 + "</body></html>")
        assert self._classifier()(page) == "captcha"

    def test_small_generic_interstitial_blocked(self):
        page = ("<html><body><h1>Access Denied</h1><p>You are unable to view this site.</p>" + "<p>err</p>" * 12 + "</body></html>")
        assert len(page) < 20000
        assert self._classifier()(page) == "antibot"

    def test_empty_is_empty(self):
        assert self._classifier()("") == "empty"
        assert self._classifier()("<html></html>") == "empty"

    def test_large_page_with_stray_captcha_string_is_content(self):
        # review-widget bundles mention "captcha" in JS on real PDPs; a LARGE
        # page with no challenge markers is content even so.
        filler = ("<script>var w='captcha-widget-config';</script>") * 1400
        page = "<html><head><title>Camino 20</title></head><body>" + filler + "<span>$200.00</span></body></html>"
        assert len(page) > 20000
        assert self._classifier()(page) is None

    def test_rung_uses_uc_classifier_not_shared(self):
        # the rung must classify with the uc classifier (pre-check AND final)
        src = open(os.path.join(ROOT, "browser_service", "probe.py"), encoding="utf-8").read()
        rung = src[src.index("def _try_uc_residential"):]
        assert "_classify_uc_block(html)" in rung
        assert "_classify_block(html)" not in rung
