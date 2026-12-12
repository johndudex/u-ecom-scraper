"""[wave-93.3 D5] uc/cloak drafts must skip the Scraper Chrome ensure.

RCA (memory, wave-93.3): STEALTH_BROWSER=uc|cloak drafts SELF-LAUNCH their own
browser (scraper_runner pops BROWSER_CDP_ENDPOINT for exactly those flavors),
so ``_run_scrape_guarded``'s unconditional ``browser_pool.ensure_scraper_chrome()``
is pure waste for them — and worse, after every uc run it re-promoted a
~250-400MB idle Scraper-Chrome floor that nothing on the box needed.

The guard: when the run's env_overrides name a self-launching flavor AND the
call-time env knob ``SCRAPER_ENSURE_SKIP_STEALTH`` is enabled (default), skip
the ensure; anything else (plain / non-stealth overrides / kill switch) keeps
the legacy always-ensure behavior byte-identically.

Pure-python: the guarded runner is executed from source (fastapi import
stubbed) — grab-and-exec harness copied from tests/test_f1_orphan_killer.py.

Run from repo root (SERIALIZED — never two concurrent pytest runs):
    flock /tmp/wave933_pytest.lock -c 'docker compose exec -T -w /app/webapp \
        django python -m pytest ../tests/test_wave933_d5_scraper_ensure_skip.py -q'
"""
from __future__ import annotations

import ast
import os
import pathlib
import re
import sys
import time
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PATH = os.path.join(ROOT, "browser_service", "server.py")
RUNNER_PATH = os.path.join(ROOT, "browser_service", "scraper_runner.py")

ENSURE_SKIP_ENV = "SCRAPER_ENSURE_SKIP_STEALTH"

# The exact failure dict _run_scrape_guarded returns when the ensure fails —
# D5 must return it byte-identically on the legacy path only.
FAILURE_DICT = {
    "returncode": -1,
    "stderr": "Scraper Chrome failed to launch (lazy start) — see browser_service logs",
    "stdout": "",
    "output_content": "",
    "output_name": "",
    "product_count": 0,
    "duration": 0,
}


def _server_src() -> str:
    return pathlib.Path(SERVER_PATH).read_text(encoding="utf-8")


def _runner_src() -> str:
    return pathlib.Path(RUNNER_PATH).read_text(encoding="utf-8")


def _grab_guard_src() -> str:
    """Extract ``def _run_scrape_guarded`` from server.py source (f1 pattern)."""
    src = _server_src()
    m = re.search(r"^(def _run_scrape_guarded\(.*?)(?=^def |^@|^async def |\Z)", src, re.M | re.S)
    assert m, "_run_scrape_guarded not found in server.py"
    return m.group(1)


class _FakePool:
    """browser_pool double: records ensure_scraper_chrome calls."""

    def __init__(self, ensure_ok: bool = True):
        self.calls: list[float] = []
        self.ensure_ok = ensure_ok

    def ensure_scraper_chrome(self) -> bool:
        self.calls.append(time.monotonic())
        return self.ensure_ok


def _fake_runner_mod(runner_calls: list):
    """Stand-in for browser_service.scraper_runner (f1 stub-package shape).

    Carries ``active_runs_snapshot`` too so this harness stays compatible with
    test_f1_orphan_killer's ns whichever order pytest runs the files in, and
    ``STEALTH_SELF_LAUNCH_FLAVORS`` because the D5 guard imports it alongside
    run_scraper_script (same in-function relative import).
    """
    mod = types.ModuleType("fake_bs.scraper_runner")
    mod.active_runs_snapshot = lambda: []
    mod.STEALTH_SELF_LAUNCH_FLAVORS = ("cloak", "uc")

    def _run(rid, **kwargs):
        runner_calls.append({"rid": rid, **kwargs})
        return {"returncode": 0, "stdout": "ok", "product_count": 1}

    mod.run_scraper_script = _run
    return mod


def _build_ns(monkeypatch, pool: _FakePool, runner_calls: list) -> dict:
    """Exec the grabbed guard into a namespace with only the names it uses.

    The relative ``from .scraper_runner import ...`` inside the body resolves
    through sys.modules["fake_bs.scraper_runner"] — monkeypatch.setitem (NOT
    setdefault: f1's setdefault fake lacks run_scraper_script, so order
    dependence is real) so teardown restores whatever was there before.
    """
    ns = {
        "__name__": "t_wave933_d5",
        "__package__": "fake_bs",
        "os": os,
        "time": time,
        "threading": __import__("threading"),
        "logger": __import__("logging").getLogger("t_wave933_d5"),
        "SCRAPE_IN_FLIGHT": {},
        "SCRAPE_PROTECTION_GRACE_S": 600.0,
        "_SCRAPER_LAST_BUSY": [time.monotonic()],
        "browser_pool": pool,
    }
    fake_pkg = types.ModuleType("fake_bs")
    fake_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "fake_bs", fake_pkg)
    monkeypatch.setitem(sys.modules, "fake_bs.scraper_runner", _fake_runner_mod(runner_calls))
    exec(_grab_guard_src(), ns)
    return ns


def _run_guard(monkeypatch, *, env_overrides=None, ensure_ok=True, env_knob=None):
    """Build a fresh ns and invoke the guard once; return (result, pool, calls)."""
    pool = _FakePool(ensure_ok=ensure_ok)
    runner_calls: list = []
    ns = _build_ns(monkeypatch, pool, runner_calls)
    ns["SCRAPE_IN_FLIGHT"]["rid1"] = time.monotonic() + 3600
    if env_knob is not None:
        monkeypatch.setenv(ENSURE_SKIP_ENV, env_knob)
    else:
        monkeypatch.delenv(ENSURE_SKIP_ENV, raising=False)
    kwargs = {"rid": "rid1"}
    if env_overrides is not None:
        kwargs["env_overrides"] = env_overrides
    out = ns["_run_scrape_guarded"](**kwargs)
    return out, pool, runner_calls, ns


# ── 1+2. self-launching flavors skip the ensure ─────────────────────────────


class TestSelfLaunchSkipsEnsure:
    @pytest.mark.parametrize("flavor", ["uc", "cloak"])
    def test_self_launch_flavor_never_touches_the_ensure(self, monkeypatch, flavor):
        out, pool, runner_calls, ns = _run_guard(
            monkeypatch, env_overrides={"STEALTH_BROWSER": flavor}
        )
        assert pool.calls == [], (
            "uc/cloak drafts self-launch their own Chrome — the shared "
            "Scraper Chrome ensure is pure waste (wave-93.3 D5 RCA)"
        )
        assert len(runner_calls) == 1, "the runner must still execute"
        assert out["returncode"] == 0
        # finally-block contract intact: the rid is released
        assert "rid1" not in ns["SCRAPE_IN_FLIGHT"]


# ── 3+4. legacy paths keep exactly one ensure ───────────────────────────────


class TestLegacyPathsKeepEnsure:
    def test_plain_run_no_env_overrides_ensures_once(self, monkeypatch):
        out, pool, runner_calls, _ns = _run_guard(monkeypatch, env_overrides=None)
        assert len(pool.calls) == 1, "plain runs keep the lazy-launch ensure"
        assert len(runner_calls) == 1
        assert out["returncode"] == 0

    def test_non_stealth_overrides_ensure_once(self, monkeypatch):
        out, pool, runner_calls, _ns = _run_guard(
            monkeypatch, env_overrides={"FOO": "bar"}
        )
        assert len(pool.calls) == 1
        assert len(runner_calls) == 1
        assert out["returncode"] == 0


# ── 5. kill switch restores legacy ──────────────────────────────────────────


class TestKillSwitch:
    @pytest.mark.parametrize("off_value", ["0", "false", "no", "off", "FALSE", " Off "])
    def test_off_vocabulary_restores_always_ensure(self, monkeypatch, off_value):
        _out, pool, runner_calls, _ns = _run_guard(
            monkeypatch, env_overrides={"STEALTH_BROWSER": "uc"}, env_knob=off_value
        )
        assert len(pool.calls) == 1, (
            f"SCRAPER_ENSURE_SKIP_STEALTH={off_value!r} must restore the "
            "legacy always-ensure behavior"
        )
        assert len(runner_calls) == 1

    def test_on_vocabulary_and_unset_keep_the_skip(self, monkeypatch):
        for knob in (None, "1", "true", "yes", ""):
            _out, pool, _runner_calls, _ns = _run_guard(
                monkeypatch, env_overrides={"STEALTH_BROWSER": "uc"}, env_knob=knob
            )
            assert pool.calls == [], f"knob={knob!r} must keep the ensure skip"


# ── 6. ensure-failure short-circuit stays legacy-only ───────────────────────


class TestEnsureFailureShortCircuit:
    def test_plain_run_ensure_failure_returns_failure_dict(self, monkeypatch):
        out, _pool, runner_calls, _ns = _run_guard(
            monkeypatch, env_overrides=None, ensure_ok=False
        )
        assert out == FAILURE_DICT, "legacy failure dict must stay byte-identical"
        assert runner_calls == [], "a failed ensure must never reach the runner"

    def test_uc_run_ensure_failure_still_executes_the_runner(self, monkeypatch):
        out, pool, runner_calls, _ns = _run_guard(
            monkeypatch,
            env_overrides={"STEALTH_BROWSER": "uc"},
            ensure_ok=False,
        )
        assert pool.calls == [], "uc never ensures"
        assert len(runner_calls) == 1, (
            "a self-launching draft must not be blocked by the shared "
            "Chrome's failed lazy start — it brings its own browser"
        )
        assert out["returncode"] == 0


# ── 7. STEALTH_BROWSER value normalization matches the runner's ─────────────


class TestFlavorNormalization:
    @pytest.mark.parametrize("raw", [" UC ", "Cloak", "\tuc\n", "CLOAK"])
    def test_whitespace_and_case_normalized_like_the_runner(self, monkeypatch, raw):
        _out, pool, runner_calls, _ns = _run_guard(
            monkeypatch, env_overrides={"STEALTH_BROWSER": raw}
        )
        assert pool.calls == [], f"{raw!r} must normalize onto the skip set"
        assert len(runner_calls) == 1


# ── 8. lockstep drift pin (server guard ↔ runner staging) ───────────────────


class TestLockstepDriftPin:
    def test_flavor_tuple_single_source_of_truth(self):
        """The self-launch flavor set is declared ONCE, in scraper_runner.py
        (the fastapi-free module), and BOTH sites read that one name.

        Direction note: server.py imports scraper_runner (server.py:55), so
        the constant lives runner-side — a runner-side ``from .server import``
        would drag FastAPI into every subprocess-launching caller (wave-14's
        stub-package loaders exist to dodge exactly that).
        """
        runner_src = _runner_src()
        m = re.search(
            r"^STEALTH_SELF_LAUNCH_FLAVORS\s*=\s*(\([^)]*\))", runner_src, re.M
        )
        assert m, "STEALTH_SELF_LAUNCH_FLAVORS must be defined in scraper_runner.py"
        flavors = ast.literal_eval(m.group(1))
        assert flavors == ("cloak", "uc")

        server_src = _server_src()
        guard = _grab_guard_src()
        # the guard reads the SHARED name — no re-declared literal on the
        # server side (drift impossible by construction)
        assert "in STEALTH_SELF_LAUNCH_FLAVORS" in guard, (
            "the ensure-skip guard must test membership in the shared constant"
        )
        assert (
            re.search(r"from \.scraper_runner import.*STEALTH_SELF_LAUNCH_FLAVORS", guard)
        ), "the guard imports the shared tuple alongside run_scraper_script"
        assert 'STEALTH_SELF_LAUNCH_FLAVORS = (' not in server_src, (
            "server.py must not re-declare the flavor tuple (single source of truth)"
        )
        # and no stale 2-tuple literal anywhere in server.py
        assert '("cloak", "uc")' not in server_src
        assert "('cloak', 'uc')" not in server_src

    def test_runner_staging_site_uses_the_shared_name(self):
        """scraper_runner :677-678 must reference the shared constant, not a
        local literal — this is the lockstep half of the drift pin."""
        runner_src = _runner_src()
        assert "if _stealth in STEALTH_SELF_LAUNCH_FLAVORS:" in runner_src
        assert 'if _stealth in ("cloak", "uc"):' not in runner_src, (
            "stale literal at the staging site — drift back to a second tuple"
        )


# ── 9. deque hardening source pin ───────────────────────────────────────────


class TestDequeMaxlenSourcePin:
    def test_nav_deques_are_bounded(self):
        """600s window needs 6.83 outcomes/s sustained to overflow 4096 —
        eviction then only drops entries that are already expired. The
        unbounded deques were a slow leak (one tuple per /navigate forever)."""
        src = _server_src()
        assert "_NAV_OUTCOMES: deque = deque(maxlen=4096)" in src
        assert "_NAV_RESOURCE_FAILURES: deque = deque(maxlen=4096)" in src

    def test_env_knob_constant_declared(self):
        """The kill switch has a single documented name at module level; the
        guard body inlines the read (f1 exec-harness self-containment), so the
        pin also asserts the inline literal can't drift from the constant."""
        src = _server_src()
        m = re.search(
            r'^_SCRAPER_ENSURE_SKIP_STEALTH_ENV\s*=\s*["\']([^"\']+)["\']', src, re.M
        )
        assert m, "_SCRAPER_ENSURE_SKIP_STEALTH_ENV must be declared in server.py"
        assert m.group(1) == ENSURE_SKIP_ENV
        guard = _grab_guard_src()
        assert f'os.environ.get("{ENSURE_SKIP_ENV}"' in guard or (
            f"os.environ.get('{ENSURE_SKIP_ENV}'" in guard
        ), "the guard reads the knob at CALL time, inline (no helper)"

    def test_unconditional_ensure_gone_for_self_launch_flavors(self):
        """Behavioral shape pin (belt for the exec tests): the guard contains
        both arms — the skip log line AND the legacy ensure — and the
        finally busy-stamp + registry pop stay unconditional."""
        guard = _grab_guard_src()
        assert "draft self-launches" in guard
        assert "ensure_scraper_chrome()" in guard, (
            "the legacy arm must keep the ensure call text (test_w9 source pin)"
        )
        assert guard.count("ensure_scraper_chrome()") == 1
        # finally contract: busy-stamp + pop run regardless of the arm taken
        assert guard.count("_SCRAPER_LAST_BUSY[0] = time.monotonic()") == 2
        assert "SCRAPE_IN_FLIGHT.pop(rid, None)" in guard


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
