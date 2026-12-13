"""[wave-93.5] browser_service switch removal — dead-switch + absence pins.

Every revert switch the browser_service surface owned (Table-3 kill switches
R1/R2 + the dormant W37 feature) is DELETED: the default behavior becomes the
ONLY behavior, and the safety story is "git revert", not an env flip.

Pin pattern per var (plan_B §4): set the OLD revert env value, assert the
behavior EQUALS today's default (the switch no longer flips anything), plus a
source absence pin so the read cannot silently come back. These were written
RED-first: each dead-switch test FAILS while the switch still exists, and each
absence pin FAILS while the read is still in the tree.

Default-behavior tests that must stay green live in the original wave files
(test_wave933_fast_health, test_browser_service_selfheal, test_wave96_
selfheal_window, test_wave933_d5_scraper_ensure_skip, test_wave92_sustained_
probe default-on classes, test_wave91 dispatch/tier-guard, test_wave933_
probe_async_service 202/poll/reap/429, test_probe_ladder_full_rungs,
test_w9_lazy_scraper_chrome TestEnsure, test_job65_execution_recycle,
test_wave33_tier_e TestBootLine) — this file only pins the REMOVAL.

Pure-python harnesses (fastapi absent in the django test image): probe.py /
browser_pool.py / recycle_policy.py / fast_health.py / selfheal.py load BY
PATH (test_wave91 idiom); server.py's guarded runner is grab-and-exec
(test_f1/D5 idiom). No real network anywhere.

Run (SERIALIZED — never two concurrent pytest runs):
    docker compose exec -T django bash -c 'cd /app && \\
        PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave935_bs_switch_removal.py -q'
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import textwrap
import types
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

BS_DIR = os.path.join(ROOT, "browser_service")
FAST_HEALTH_PATH = os.path.join(BS_DIR, "fast_health.py")
SELFHEAL_PATH = os.path.join(BS_DIR, "selfheal.py")
PROBE_PATH = os.path.join(BS_DIR, "probe.py")
POOL_PATH = os.path.join(BS_DIR, "browser_pool.py")
RECYCLE_PATH = os.path.join(BS_DIR, "recycle_policy.py")
RUNNER_PATH = os.path.join(BS_DIR, "scraper_runner.py")
SERVER_PATH = os.path.join(BS_DIR, "server.py")
DOCKERFILE_PATH = os.path.join(BS_DIR, "Dockerfile")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _load_by_path(module_name: str, path: str) -> types.ModuleType:
    """Load one browser_service module BY PATH (bypass __init__ → fastapi)."""
    pkg_name = "browser_service"
    saved_pkg = sys.modules.get(pkg_name)
    saved_mod = sys.modules.get(module_name)
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [BS_DIR]
    sys.modules[pkg_name] = pkg
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved_pkg is not None:
            sys.modules[pkg_name] = saved_pkg
        else:
            sys.modules.pop(pkg_name, None)
        if saved_mod is not None:
            sys.modules[module_name] = saved_mod
        else:
            sys.modules.pop(module_name, None)


def _grab(path: str, name: str, *, indented: bool = False) -> str:
    """Extract one def by name from source (f1/D5 grab-and-exec idiom)."""
    src = _read(path)
    pat = (
        rf"^    def {name}\(.*?(?=^    def |^    @|^[A-Za-z@#])"
        if indented
        else rf"^def {name}\(.*?(?=^def |^class |^@)"
    )
    m = re.search(pat, src, re.M | re.S)
    assert m, f"{name} not found in {path}"
    return textwrap.dedent(m.group(0))


# ── shared content (wave-92 single-shot fake harness, reduced) ─────────────

_FILLER = ("<p>Durable granite-gray fabric with a compression-molded shell, "
           "weatherproof zipper, and a lifetime warranty. </p>")


def _page_html(title: str) -> str:
    body = f"<h1>{title}</h1>" + _FILLER * 60
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body>{body}</body></html>"
    )


CLEAN_HTML = _page_html("Camino 20 Tote Bag | Example Outfitters")
URL = "https://example.com/p/camino-20"


class _ScriptedHttpx:
    """httpx.Client seam: same (status, html) on every fetch (last repeats)."""

    def __init__(self, calls: list) -> None:
        self._calls = calls

    def get(self, url, **_kw):
        self._calls.append(200)
        return SimpleNamespace(status_code=200, text=CLEAN_HTML)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _arm_direct_http(monkeypatch) -> list:
    calls: list = []

    def _factory(**_kw):
        return _ScriptedHttpx(calls)

    monkeypatch.setattr("httpx.Client", _factory)
    return calls


# ═══════════════════════════════════════════════════════════════════════════
# §2.1 BROWSER_SERVICE_FAST_HEALTH — the fast lane is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class TestFastHealthAlwaysOn:
    def test_dead_switch_env0_still_starts_the_lane(self, monkeypatch):
        fh = _load_by_path("browser_service.fast_health", FAST_HEALTH_PATH)
        monkeypatch.setenv("BROWSER_SERVICE_FAST_HEALTH", "0")
        monkeypatch.setenv("FAST_HEALTH_PORT", "0")  # ephemeral: no port clash
        handle = fh.start_fast_health(
            state_provider=lambda: {},
            heartbeat_reader=lambda: {"age_s": 0.0, "beat_count": 0},
        )
        assert handle is not None, (
            "wave-93.5 removed the switch: BROWSER_SERVICE_FAST_HEALTH=0 must "
            "NOT skip the lane — the default (always-on) is the only behavior"
        )
        thread, server = handle
        assert thread.is_alive() and server.server_address[1] > 0
        fh.stop_fast_health(handle)

    def test_switch_read_absent_from_source(self):
        src = _read(FAST_HEALTH_PATH)
        assert "BROWSER_SERVICE_FAST_HEALTH" not in src, (
            "the env read is deleted — the lane has no revert switch"
        )
        server_src = _read(SERVER_PATH)
        assert "BROWSER_SERVICE_FAST_HEALTH" not in server_src
        assert "fast health lane disabled" not in server_src, (
            "the disabled-log branch is deleted; the listening warning is "
            "unconditional"
        )
        start_fn = _grab(SERVER_PATH, "_start_fast_health_lane")
        assert "if handle is None:" not in start_fn, (
            "no disabled-log branch in the start fn (the _stop fn's "
            "None-tolerant guard is a different, KEPT site)"
        )


# ═══════════════════════════════════════════════════════════════════════════
# §2.2 BROWSER_SERVICE_SELFHEAL — the supervisor is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class TestSelfhealAlwaysOn:
    def test_dead_switch_env0_still_supervises(self, monkeypatch):
        sh = _load_by_path("browser_service.selfheal", SELFHEAL_PATH)
        monkeypatch.setenv("BROWSER_SERVICE_SELFHEAL", "0")

        def _no_execvp(cmd, argv):
            raise AssertionError(
                "execvp is deleted — env=0 must NOT exec the command directly"
            )

        monkeypatch.setattr(sh.os, "execvp", _no_execvp)
        rc = sh.supervise(
            [sys.executable, "-c", "raise SystemExit(0)"],
            probe=lambda url, timeout: (True, False, "ok"),
            sleep=lambda _s: None,
            canary=None,
        )
        assert rc == 0, "the child ran under supervision (not the exec shortcut)"

    def test_switch_read_absent_from_source(self):
        src = _read(SELFHEAL_PATH)
        assert "BROWSER_SERVICE_SELFHEAL" not in src, (
            "the supervisor has no revert switch — replacement safety is a "
            "git revert"
        )
        dockerfile = _read(DOCKERFILE_PATH)
        assert "BROWSER_SERVICE_SELFHEAL" not in dockerfile, (
            "the Dockerfile comment advertising the switch is deleted; the "
            "CMD (supervisor) is unchanged"
        )


# ═══════════════════════════════════════════════════════════════════════════
# §2.3 SELFHEAL_CANARY / SELFHEAL_CANARY_URL — canary ALWAYS-ON at the
# schema-deterministic DEFAULT_CANARY_URL
# ═══════════════════════════════════════════════════════════════════════════


class TestCanaryAlwaysOn:
    def test_dead_switch_env0_canary_still_built(self, monkeypatch):
        sh = _load_by_path("browser_service.selfheal_w935", SELFHEAL_PATH)
        monkeypatch.setenv("SELFHEAL_CANARY", "0")
        canary = sh._build_canary()
        assert isinstance(canary, sh.ProbeCanary), (
            "the SELFHEAL_CANARY=0 gate is deleted — layer 3 is always built"
        )

    def test_canary_url_override_is_dead(self):
        src = _read(SELFHEAL_PATH)
        assert "SELFHEAL_CANARY_URL" not in src, (
            "the URL override env is deleted — the canary pins "
            "DEFAULT_CANARY_URL (the /openapi.json internal target)"
        )
        supervise_src = _grab(SELFHEAL_PATH, "supervise")
        assert "canary_payload(DEFAULT_CANARY_URL" in supervise_src, (
            "supervise builds the payload from DEFAULT_CANARY_URL directly"
        )

    def test_canary_injection_seam_survives(self):
        # tests pass canary=None; the knob numerics stay (R3 keep)
        src = _read(SELFHEAL_PATH)
        assert "canary: ProbeCanary | None | object = _AUTO" in src
        assert "SELFHEAL_CANARY_FAILS" in src and "SELFHEAL_CANARY_TIMEOUT_S" in src


# ═══════════════════════════════════════════════════════════════════════════
# §2.4 SCRAPER_ENSURE_SKIP_STEALTH — the uc/cloak ensure-skip is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class _FakePool:
    def __init__(self):
        self.calls: list = []

    def ensure_scraper_chrome(self) -> bool:
        self.calls.append(1)
        return True


def _run_scrape_guard(monkeypatch, *, env_overrides=None, env_value=None):
    """Exec server.py's _run_scrape_guarded against fakes (D5 harness)."""
    pool = _FakePool()
    runner_calls: list = []

    runner_mod = types.ModuleType("fake_bs.scraper_runner")
    runner_mod.active_runs_snapshot = lambda: []
    runner_mod.STEALTH_SELF_LAUNCH_FLAVORS = ("cloak", "uc")

    def _run(rid, **kwargs):
        runner_calls.append({"rid": rid, **kwargs})
        return {"returncode": 0, "stdout": "ok", "product_count": 1}

    runner_mod.run_scraper_script = _run

    ns = {
        "__name__": "t_wave935_d5",
        "__package__": "fake_bs",
        "os": os,
        "time": __import__("time"),
        "threading": __import__("threading"),
        "logger": __import__("logging").getLogger("t_wave935_d5"),
        "SCRAPE_IN_FLIGHT": {"rid1": 4.0e9},
        "SCRAPE_PROTECTION_GRACE_S": 600.0,
        "_SCRAPER_LAST_BUSY": [0.0],
        "browser_pool": pool,
    }
    fake_pkg = types.ModuleType("fake_bs")
    fake_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "fake_bs", fake_pkg)
    monkeypatch.setitem(sys.modules, "fake_bs.scraper_runner", runner_mod)
    if env_value is not None:
        monkeypatch.setenv("SCRAPER_ENSURE_SKIP_STEALTH", env_value)
    else:
        monkeypatch.delenv("SCRAPER_ENSURE_SKIP_STEALTH", raising=False)
    exec(_grab(SERVER_PATH, "_run_scrape_guarded"), ns)  # noqa: S102 - test harness
    kwargs = {"rid": "rid1"}
    if env_overrides is not None:
        kwargs["env_overrides"] = env_overrides
    out = ns["_run_scrape_guarded"](**kwargs)
    return out, pool, runner_calls


class TestEnsureSkipAlwaysOn:
    def test_dead_switch_env0_self_launch_still_skips_ensure(self, monkeypatch):
        out, pool, runner_calls = _run_scrape_guard(
            monkeypatch,
            env_overrides={"STEALTH_BROWSER": "uc"},
            env_value="0",
        )
        assert pool.calls == [], (
            "SCRAPER_ENSURE_SKIP_STEALTH=0 must NOT restore the always-ensure "
            "behavior — the uc/cloak skip is unconditional (wave-93.5)"
        )
        assert len(runner_calls) == 1 and out["returncode"] == 0

    def test_switch_read_absent_from_source(self):
        src = _read(SERVER_PATH)
        assert "SCRAPER_ENSURE_SKIP_STEALTH" not in src, (
            "the call-time knob is deleted — self-launching drafts always skip "
            "the shared-Chrome ensure"
        )
        assert "_SCRAPER_ENSURE_SKIP_STEALTH_ENV" not in src


# ═══════════════════════════════════════════════════════════════════════════
# §2.5 SCRAPER_PROBE_SUSTAIN — sustain is ALWAYS-ON (single-shot fakes are
# exercised with sustain unconditionally on and still hold their shapes)
# ═══════════════════════════════════════════════════════════════════════════


class TestSustainAlwaysOn:
    def test_dead_switch_env0_still_sustains(self, monkeypatch):
        probe = _load_by_path("browser_service.probe_w935", PROBE_PATH)
        monkeypatch.setenv("SCRAPER_PROBE_SUSTAIN", "0")
        sleeps: list = []

        if hasattr(probe, "_sustain_sleep"):
            monkeypatch.setattr(probe, "_sustain_sleep", sleeps.append)
        calls = _arm_direct_http(monkeypatch)
        out = probe._try_direct_http(URL, timeout=30)
        assert out["success"] is True
        assert len(calls) >= 2, (
            "SCRAPER_PROBE_SUSTAIN=0 must NOT restore single-shot — sustain "
            "is the only behavior (default N=5)"
        )
        assert out.get("sustained_verify") is True
        assert out.get("sustained_fetches") == len(calls)
        assert len(sleeps) == len(calls) - 1, (
            "the sustain loop ran (a delay between each refetch), not the "
            "single-shot path"
        )

    def test_switch_helper_absent_from_source(self):
        src = _read(PROBE_PATH)
        assert "def sustained_probe_enabled" not in src
        assert "sustained_probe_enabled()" not in src, (
            "no rung gate may consult the deleted toggle"
        )
        assert 'SUSTAIN_ENV = "SCRAPER_PROBE_SUSTAIN"' not in src
        assert '"SCRAPER_PROBE_SUSTAIN"' not in src, (
            "the master-toggle literal is gone (the _N/_DELAY_S/_BUDGET_S "
            "knob names keep their longer literals)"
        )

    def test_sustain_knobs_survive(self):
        src = _read(PROBE_PATH)
        for token in (
            'SUSTAIN_N_ENV = "SCRAPER_PROBE_SUSTAIN_N"',
            'SUSTAIN_DELAY_ENV = "SCRAPER_PROBE_SUSTAIN_DELAY_S"',
            'SUSTAIN_BUDGET_ENV = "SCRAPER_PROBE_SUSTAIN_BUDGET_S"',
        ):
            assert token in src, f"R3 keep: {token}"


# ═══════════════════════════════════════════════════════════════════════════
# §2.6 SCRAPER_UC_TRANSPORT (bs side) — the uc rung is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class TestUcTransportAlwaysOn:
    def test_dead_switch_env0_uc_rung_still_last(self, monkeypatch):
        probe = _load_by_path("browser_service.probe_w935b", PROBE_PATH)
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
        names = [name for name, _tier in probe.active_escalation_steps()]
        assert names[-1] == "uc_residential", (
            "SCRAPER_UC_TRANSPORT=0 must NOT filter the rung — uc stays LAST "
            "(availability = residential tier + capacity + relay creds)"
        )
        uc_entries = [n for n in names if n.startswith("uc_")]
        assert uc_entries == ["uc_residential"]

    def test_switch_read_absent_from_probe_source(self):
        src = _read(PROBE_PATH)
        assert "uc_transport_enabled" not in src
        assert "UC_TRANSPORT_ENV" not in src
        assert "SCRAPER_UC_TRANSPORT" not in src, (
            "the disabled log/return in _uc_fetch_once and the disabled "
            "failure branch in _navigate_uc_fetch are deleted"
        )

    def test_switch_read_absent_from_runner_source(self):
        src = _read(RUNNER_PATH)
        assert "uc_transport_enabled" not in src, (
            "_stage_uc_relay_port's kill-switch decline arm is deleted"
        )
        assert "UC_TRANSPORT_ENV" not in src
        # the staging path keeps the LOUD declines that still exist (creds /
        # preflight) and keeps the relay port contract
        assert "get_relay_port" in src
        assert "_relay_upstream_preflight" in src

    def test_navigate_uc_fetch_still_relays(self):
        fn_src = _grab(PROBE_PATH, "_navigate_uc_fetch")
        assert "get_relay_port" in fn_src, "the relay port guard STAYS"
        assert "uc relay unavailable" in fn_src


# ═══════════════════════════════════════════════════════════════════════════
# §2.7 HEALTH_STRICT boot-line echo — log-only, bs side
# ═══════════════════════════════════════════════════════════════════════════


class TestHealthStrictEchoRemoved:
    def test_boot_line_has_no_health_strict_token(self):
        src = _read(SERVER_PATH)
        assert "HEALTH_STRICT" not in src, (
            "the boot line no longer echoes the django-side gate env — the "
            "gate itself lives in webapp (planner A, same commit)"
        )
        lifespan_src = re.search(
            r"async def lifespan\(.*?(?=\napp = )", src, re.S
        )
        assert lifespan_src, "lifespan not found"
        assert "health_strict" not in lifespan_src.group(0)
        # the identity stamp itself survives
        assert "[BROWSER-BOOT]" in lifespan_src.group(0)
        assert "RAILWAY_GIT_COMMIT_SHA" in lifespan_src.group(0)


# ═══════════════════════════════════════════════════════════════════════════
# §2.8 SCRAPER_PROBE_ASYNC_ACCEPT — the async accept lane is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class TestAsyncAcceptAlwaysOn:
    def test_dead_switch_env0_route_unchanged(self, monkeypatch):
        monkeypatch.setenv("SCRAPER_PROBE_ASYNC_ACCEPT", "0")
        src = _read(SERVER_PATH)
        route = re.search(
            r'@app\.post\("/probe-single/async"\)(.*?)(?=\n@app\.|\n@app )',
            src, re.S,
        )
        assert route, "the async submit route must exist"
        assert "501" not in route.group(1), (
            "env=0 must NOT re-enable the 501 async_unsupported arm — it is "
            "deleted; 202/429/poll is the only contract"
        )

    def test_switch_tokens_absent_from_source(self):
        src = _read(SERVER_PATH)
        assert "SCRAPER_PROBE_ASYNC_ACCEPT" not in src
        assert "_ASYNC_ACCEPT_ENV" not in src
        assert "_ASYNC_OFF_VOCAB" not in src
        assert "_probe_async_accept_enabled" not in src
        assert "async_unsupported" not in src, (
            "501 is never emitted after wave-93.5 (the worker latch dies with "
            "it, planner A)"
        )

    def test_async_lane_knobs_survive(self):
        src = _read(SERVER_PATH)
        for token in (
            '"SCRAPER_PROBE_ASYNC_MAX_PENDING"',
            "_probe_async_max_pending",
            "_PROBE_ASYNC_DEADLINE_SLACK_S",
            "_PROBE_ASYNC_POLL_AFTER_S",
            "PROBE_ASYNC_EXECUTOR",
        ):
            assert token in src, f"R3/R4 keep: {token}"


# ═══════════════════════════════════════════════════════════════════════════
# §2.9 SCRAPER_PROBE_FINGERPRINT_STEP — the rungs are ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class TestFingerprintStepAlwaysOn:
    def test_dead_switch_env0_rungs_still_spliced(self, monkeypatch):
        probe = _load_by_path("browser_service.probe_w935c", PROBE_PATH)
        monkeypatch.setenv("SCRAPER_PROBE_FINGERPRINT_STEP", "0")
        names = [name for name, _tier in probe.active_escalation_steps()]
        assert "fingerprint_chrome_none" in names, (
            "SCRAPER_PROBE_FINGERPRINT_STEP=0 must NOT strip the rungs — "
            "they shipped as default in wave-13 and stay unconditional"
        )
        i_direct = names.index("direct_http")
        i_fp = names.index("fingerprint_chrome_none")
        assert i_fp == i_direct + 1, "splice position: right after the tier's plain-HTTP step"

    def test_switch_helper_absent_from_source(self):
        src = _read(PROBE_PATH)
        assert "SCRAPER_PROBE_FINGERPRINT_STEP" not in src
        assert "FINGERPRINT_STEP_ENV" not in src
        assert "fingerprint_step_enabled" not in src


# ═══════════════════════════════════════════════════════════════════════════
# §2.10 SCRAPER_CHROME_LAZY — lazy is ALWAYS-ON
# ═══════════════════════════════════════════════════════════════════════════


class _FakeProc:
    pid = 4242

    def poll(self):
        return None  # alive


class TestLazyAlwaysOn:
    def _pool(self, monkeypatch, mod):
        monkeypatch.setattr(mod.BrowserPool, "_start_xvfb", lambda self, errors: None)
        monkeypatch.setattr(
            mod.BrowserPool, "_start_mcp_chrome", lambda self, errors: None
        )
        launches: list = []

        def _start_scraper(self, errors):
            launches.append(1)
            errors.append("should never launch at boot")

        monkeypatch.setattr(mod.BrowserPool, "_start_scraper_chrome", _start_scraper)
        return launches

    def test_dead_switch_env0_still_lazy(self, monkeypatch):
        monkeypatch.setenv("SCRAPER_CHROME_LAZY", "0")
        mod = _load_by_path("browser_service.browser_pool_w935", POOL_PATH)
        assert mod.SCRAPER_CHROME_LAZY is True, (
            "SCRAPER_CHROME_LAZY=0 must NOT restore eager start — lazy is the "
            "shipped W6/W9 behavior and unconditional"
        )
        launches = self._pool(monkeypatch, mod)
        bp = mod.BrowserPool()
        result = bp.startup()
        assert launches == [], "boot never starts the Scraper Chrome"
        assert result["errors"] == []
        assert bp.scraper_chrome_state() == "lazy_idle"

    def test_env_read_absent_from_source(self):
        src = _read(POOL_PATH)
        assert 'os.environ.get("SCRAPER_CHROME_LAZY"' not in src, (
            "the env read is replaced by the unconditional constant"
        )
        assert "SCRAPER_CHROME_LAZY = True" in src, (
            "name kept for health-state semantics"
        )

    def test_scraper_not_required_is_state_only(self):
        ns = {"os": os}
        exec(_grab(POOL_PATH, "scraper_chrome_state", indented=True), ns)  # noqa: S102
        exec(_grab(POOL_PATH, "scraper_not_required", indented=True), ns)  # noqa: S102
        fn = ns["scraper_not_required"]
        assert "SCRAPER_CHROME_LAZY" not in _grab(
            POOL_PATH, "scraper_not_required", indented=True
        ), "state-only semantics: no switch left in the predicate"
        lazy_idle = SimpleNamespace(
            _scraper_chrome_proc=None,
            _scraper_chrome_started=False,
            scraper_chrome_state=lambda: "lazy_idle",
        )
        started = SimpleNamespace(
            _scraper_chrome_proc=None,
            _scraper_chrome_started=True,
            scraper_chrome_state=lambda: "down",
        )
        assert fn(lazy_idle) is True
        assert fn(started) is False


# ═══════════════════════════════════════════════════════════════════════════
# §2.11 BROWSER_PROACTIVE_RECYCLE — the dormant W37 feature is REMOVED
# (OQ1: BROWSER_RECYCLE_RATIO/_SUSTAINED_S die with it). MCP_IDLE_RECYCLE
# is the prod-ENABLED opt-in and stays byte-identical (R4).
# ═══════════════════════════════════════════════════════════════════════════


class TestProactiveRecycleRemoved:
    def test_dead_switch_flag_env_has_no_module_effect(self, monkeypatch):
        monkeypatch.setenv("BROWSER_PROACTIVE_RECYCLE", "1")
        mod = _load_by_path("browser_service.recycle_policy_w935", RECYCLE_PATH)
        for name in (
            "BROWSER_PROACTIVE_RECYCLE",
            "BROWSER_RECYCLE_RATIO",
            "BROWSER_RECYCLE_SUSTAINED_S",
            "SustainedPressureTracker",
        ):
            assert not hasattr(mod, name), (
                f"env=1 must NOT re-arm the dormant feature — {name} is deleted"
            )

    def test_server_pressure_arm_absent(self):
        src = _read(SERVER_PATH)
        assert "_PRESSURE_TRACKER" not in src
        assert "SustainedPressureTracker" not in src
        assert "BROWSER_PROACTIVE_RECYCLE" not in src
        assert "BROWSER_RECYCLE_RATIO" not in src
        recycle_fn = _grab(SERVER_PATH, "_maybe_recycle_scraper_chrome")
        assert "observe(" not in recycle_fn, "no dwell tracker rides the recycle"

    def test_mcp_idle_recycle_untouched(self):
        # R4 KEEP pin: the prod-enabled opt-in survives byte-identically.
        src = _read(RECYCLE_PATH)
        assert 'MCP_IDLE_RECYCLE = _env_flag("MCP_IDLE_RECYCLE")' in src
        assert '_env_flag(name: str, default: str = "0")' in src, (
            "_env_flag stays — MCP_IDLE_RECYCLE is its only consumer now"
        )
        assert "def mcp_recycle_due(" in src
        assert '"MCP_IDLE_RECYCLE_COOLDOWN_S", "21600"' in src
        server_src = _read(SERVER_PATH)
        assert "MCP_IDLE_RECYCLE" in server_src and "mcp_recycle_due(" in server_src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
