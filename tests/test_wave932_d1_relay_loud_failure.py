"""[wave-93.2 D1] Scraper-lane relay death: LOUD staging declines, a live
relay preflight, and a loud draft-side failure.

Prod shape (yeti job 2698): the probe ladder's uc_residential rung SUSTAINED
in-process, but the generated-scraper subprocess lane died with
ERR_SSL_PROTOCOL_ERROR "through the proxy relay". Recon (see
scratch/wave932_guardian/state.md) verified BOTH lanes already share the
same creds source (browser_service.config.residential_upstream_loader) —
the real gaps are SILENT ones:

1. ``scraper_runner._stage_uc_relay_port`` returns None with NO log for
   every decline reason (import failure, kill switch, unconfigured creds),
   and it stamps a TCP-alive relay whose UPSTREAM is dead — the exact
   prod signature: src.uc_relay._handle closes the client socket with no
   response when the upstream CONNECT fails, which Chrome reports as
   ERR_SSL_PROTOCOL_ERROR on a TLS target. The template's
   ``_relay_port_alive`` TCP probe cannot see an upstream death.
2. ``templates/undetected_chromedriver_scraper._make_sb_kwargs`` silently
   falls through to a proxyless run when no relay can be established (a
   warning log, then a guaranteed-junk direct run with a clean exit).

Fix contract pinned here: staging declines are loud and preflighted; the
draft raises ``UcRelayUnavailable`` instead of serving a proxyless UC run;
``--no-proxy`` stays the deliberate direct opt-out.

seleniumbase is importable in the django image but the template is loaded
here with a stub anyway (no SB session is ever constructed — the raise
fires while building kwargs, before SB is called).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave932_d1_relay_loud_failure.py -q
"""
from __future__ import annotations

import importlib.util
import logging
import os
import socket
import sys
import threading
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER_PATH = os.path.join(ROOT, "browser_service", "scraper_runner.py")
TEMPLATE_PATH = os.path.join(ROOT, "templates", "undetected_chromedriver_scraper.py")

sys.path.insert(0, ROOT)

import src.uc_relay as uc_relay  # noqa: E402

# ── loaders ────────────────────────────────────────────────────────────────


@pytest.fixture()
def runner():
    """Load scraper_runner.py with the stub browser_service package LEFT
    INSTALLED for the duration of the test (the staging helper's
    ``from .config import ...`` resolves at CALL time, not import time)."""
    saved = {
        name: sys.modules.get(name)
        for name in (
            "browser_service",
            "browser_service.scraper_runner",
            "browser_service.config",
        )
    }
    pkg = types.ModuleType("browser_service")
    pkg.__path__ = [os.path.join(ROOT, "browser_service")]
    sys.modules["browser_service"] = pkg
    spec = importlib.util.spec_from_file_location(
        "browser_service.scraper_runner", RUNNER_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["browser_service.scraper_runner"] = mod
    spec.loader.exec_module(mod)
    yield mod
    for name, prev in saved.items():
        if prev is not None:
            sys.modules[name] = prev
        else:
            sys.modules.pop(name, None)


def _load_template():
    """Load the UC template the production path does: through
    ``agents.scaffold.build_scaffold`` (the raw template file carries bare
    ``{TOKEN}`` set-literals that only the node-assembler fills), with
    seleniumbase stubbed — no SB session is ever constructed here."""
    from agents.scaffold import build_scaffold

    saved_sb = sys.modules.get("seleniumbase")
    sb = types.ModuleType("seleniumbase")
    sb.SB = object
    sys.modules["seleniumbase"] = sb
    saved_mod = sys.modules.get("wave932_uc_template")
    try:
        code = open(TEMPLATE_PATH, encoding="utf-8").read()
        scaffolded = build_scaffold(
            code, "undetected_chromedriver_scraper.py",
            {
                "site_name": "Wave932 Relay Fixture",
                "url": "https://www.yeti.com/",
                "site_slug": "wave932-relay-fixture",
                "platform": "custom",
                "page_type": "product",
            },
        )
        staged = os.path.join(ROOT, "scratch", "wave932_guardian", "_d1_scaffold_mod.py")
        os.makedirs(os.path.dirname(staged), exist_ok=True)
        with open(staged, "w", encoding="utf-8") as fh:
            fh.write(scaffolded)
        spec = importlib.util.spec_from_file_location("wave932_uc_template", staged)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod.__name__] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved_sb is not None:
            sys.modules["seleniumbase"] = saved_sb
        else:
            sys.modules.pop("seleniumbase", None)
        if saved_mod is None:
            sys.modules.pop("wave932_uc_template", None)


@pytest.fixture(autouse=True)
def _relay_hygiene():
    """No test may leak the src.uc_relay process-global singletons."""
    uc_relay.stop_relay()
    uc_relay.set_credential_loader(None)
    yield
    uc_relay.stop_relay()
    uc_relay.set_credential_loader(None)


# ── fake relay listeners ───────────────────────────────────────────────────


class _FakeRelay:
    """Minimal local TCP stand-in for the uc relay listener.

    healthy        → answers every request `HTTP/1.1 200 Connection established`
    tunnel_failed  → answers `HTTP/1.1 503 ...` (upstream refused)
    dead           → accepts then closes without answering (the prod shape)
    """

    def __init__(self, mode: str):
        self.mode = mode
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> int:
        self.thread.start()
        return self.port

    def _serve(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        data += chunk
                    if self.mode == "healthy":
                        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    elif self.mode == "tunnel_failed":
                        conn.sendall(
                            b"HTTP/1.1 503 Tunnel failed\r\nContent-Length: 0\r\n\r\n"
                        )
                    # mode == "dead": no answer; close on context exit
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


@pytest.fixture()
def _transport_on(monkeypatch):
    monkeypatch.delenv("SCRAPER_UC_TRANSPORT", raising=False)


# ── runner staging: loud declines + preflight ──────────────────────────────


class TestRunnerStagingLoud:
    def test_stage_declines_loudly_on_kill_switch(
        self, runner, monkeypatch, caplog, _transport_on
    ):
        """SCRAPER_UC_TRANSPORT=0 → None AND the log names the kill switch
        (today: a silent None the operator cannot tell from a healthy skip)."""
        monkeypatch.setenv("SCRAPER_UC_TRANSPORT", "0")
        with caplog.at_level(logging.INFO, logger="browser_service.scraper_runner"):
            assert runner._stage_uc_relay_port() is None
        assert "SCRAPER_UC_TRANSPORT" in caplog.text, (
            "the kill-switch decline must be logged loudly"
        )

    def test_stage_declines_loudly_without_creds(
        self, runner, monkeypatch, caplog, tmp_path, _transport_on
    ):
        """No residential creds anywhere → None AND the log names creds."""
        from browser_service import config as bs_config

        for var in (
            "PROXY_RESIDENTIAL_USER", "PROXY_RESIDENTIAL_HOST",
            "PROXY_RESIDENTIAL_PASS", "PROXY_RESIDENTIAL_PORT",
            "PROXY_DATACENTER_USER", "PROXY_DATACENTER_HOST",
            "PROXY_DATACENTER_PASS", "PROXY_DATACENTER_PORT",
        ):
            monkeypatch.delenv(var, raising=False)
        empty = tmp_path / "proxy.json"
        empty.write_text('{"provider": "none"}', encoding="utf-8")
        monkeypatch.setattr(bs_config, "CONFIG_PATH", str(empty))
        saved_instance = bs_config.ProxyConfig._instance
        bs_config.ProxyConfig._instance = None
        try:
            with caplog.at_level(logging.INFO, logger="browser_service.scraper_runner"):
                assert runner._stage_uc_relay_port() is None
            assert "residential" in caplog.text.lower(), (
                "the unconfigured-creds decline must be logged loudly"
            )
        finally:
            bs_config.ProxyConfig._instance = saved_instance

    def test_stage_preflight_rejects_tunnel_failed_upstream(
        self, runner, monkeypatch, caplog, _transport_on
    ):
        """A relay that answers CONNECT with a failure status must NOT be
        stamped (today: the port is staged and Chrome eats the SSL error)."""
        fake = _FakeRelay("tunnel_failed")
        port = fake.start()
        try:
            monkeypatch.setattr(uc_relay, "get_relay_port", lambda: port)
            with caplog.at_level(logging.INFO, logger="browser_service.scraper_runner"):
                assert runner._stage_uc_relay_port() is None
            assert "preflight" in caplog.text.lower()
        finally:
            fake.stop()

    def test_stage_preflight_rejects_dead_upstream(
        self, runner, monkeypatch, caplog, _transport_on
    ):
        """The prod shape verbatim: TCP-alive relay, upstream dead (accepts
        then closes mid-handshake) → Chrome's ERR_SSL_PROTOCOL_ERROR today;
        a loud staging decline under the fix."""
        fake = _FakeRelay("dead")
        port = fake.start()
        try:
            monkeypatch.setattr(uc_relay, "get_relay_port", lambda: port)
            with caplog.at_level(logging.INFO, logger="browser_service.scraper_runner"):
                assert runner._stage_uc_relay_port() is None
            assert "preflight" in caplog.text.lower()
        finally:
            fake.stop()

    def test_stage_stamps_healthy_relay(self, runner, monkeypatch, _transport_on):
        """Happy path pinned: a relay whose upstream answers 200 is staged
        (wave-91 behavior, unchanged)."""
        fake = _FakeRelay("healthy")
        port = fake.start()
        try:
            monkeypatch.setattr(uc_relay, "get_relay_port", lambda: port)
            assert runner._stage_uc_relay_port() == port
        finally:
            fake.stop()

    def test_runner_source_pins_preflight_and_loader(self):
        """Source locks: the preflight exists, the creds loader stays the
        probe-rung family, and the staging still stamps the same env var."""
        src = open(RUNNER_PATH, encoding="utf-8").read()
        assert "_relay_upstream_preflight" in src
        assert "residential_upstream_loader" in src
        assert "uc_relay.set_credential_loader" in src
        assert 'env["SCRAPER_UC_RELAY_PORT"]' in src
        # [w93.4] updated for w93.3-d5 lockstep (71ed844): the literal
        # `if _stealth in ("cloak", "uc"):` became the shared constant
        # STEALTH_SELF_LAUNCH_FLAVORS — same flavors, single-sourced (the
        # runner-side comment at :719 pins the lockstep intent).
        assert "_stealth in STEALTH_SELF_LAUNCH_FLAVORS" in src


# ── template: loud no-relay failure ────────────────────────────────────────


class TestTemplateLoudNoRelay:
    def test_make_sb_kwargs_raises_when_no_relay(self, monkeypatch):
        """No staged port + self-relay unavailable → UcRelayUnavailable.
        Today: proxyless kwargs with only a warning — the silent junk run."""
        mod = _load_template()
        monkeypatch.delenv("SCRAPER_UC_RELAY_PORT", raising=False)
        monkeypatch.setattr(uc_relay, "get_relay_port", lambda: None)
        with pytest.raises(mod.UcRelayUnavailable) as excinfo:
            mod._make_sb_kwargs()
        assert "relay" in str(excinfo.value).lower()

    def test_make_sb_kwargs_raises_when_staged_port_dead(
        self, monkeypatch
    ):
        """A staged port that fails its liveness probe must not silently fall
        through to proxyless either — the self-relay is tried, and when it
        also cannot start the run fails loudly."""
        mod = _load_template()
        monkeypatch.setenv("SCRAPER_UC_RELAY_PORT", "1")  # closed port
        monkeypatch.setattr(uc_relay, "get_relay_port", lambda: None)
        with pytest.raises(mod.UcRelayUnavailable):
            mod._make_sb_kwargs()

    def test_no_proxy_stays_direct(self, monkeypatch):
        """Pinned: --no-proxy is the deliberate direct opt-out — no raise,
        no proxy wiring (pre-existing contract)."""
        mod = _load_template()
        monkeypatch.delenv("SCRAPER_UC_RELAY_PORT", raising=False)
        monkeypatch.setattr(uc_relay, "get_relay_port", lambda: None)
        kwargs = mod._make_sb_kwargs(no_proxy=True)
        assert "proxy" not in kwargs
        assert not kwargs.get("chromium_arg")

    def test_staged_live_port_wins(self, monkeypatch):
        """Pinned (wave-91 F14): a LIVE staged port is used as-is."""
        mod = _load_template()
        fake = _FakeRelay("healthy")
        port = fake.start()
        try:
            monkeypatch.setenv("SCRAPER_UC_RELAY_PORT", str(port))
            kwargs = mod._make_sb_kwargs()
            assert kwargs["proxy"] == f"127.0.0.1:{port}"
            assert any(
                arg.startswith("--proxy-server=http://127.0.0.1:")
                for arg in kwargs["chromium_arg"]
            )
        finally:
            fake.stop()

    def test_scrape_per_session_reraises_relay_unavailable(self, monkeypatch):
        """The per-item session helper must NOT dress a relay failure up as
        a session-error row (today: status_code 0 'Session error' row →
        crawl continues → 0 rows, exit 0 — the silent no-op)."""
        mod = _load_template()
        monkeypatch.delenv("SCRAPER_UC_RELAY_PORT", raising=False)
        monkeypatch.setattr(uc_relay, "get_relay_port", lambda: None)
        with pytest.raises(mod.UcRelayUnavailable):
            mod.scrape_product_per_session("https://example.com/p", "https://example.com/p", 1)

    def test_main_loop_reraises_relay_unavailable(self):
        """Source locks: the per-item loop and the session helper re-raise
        UcRelayUnavailable ahead of their generic except arms."""
        src = open(TEMPLATE_PATH, encoding="utf-8").read()
        assert src.count("except UcRelayUnavailable:") >= 2, (
            "both scrape_product_per_session and the main per-item loop must "
            "re-raise UcRelayUnavailable before their generic handlers"
        )
        assert "class UcRelayUnavailable(RuntimeError):" in src


class TestTemplateRelayUpstreamPreflight:
    """[E2E-derived] The local yeti run reproduced the prod SSL shape
    through the SELF-relay: creds present → relay starts → upstream dead →
    Chrome eats the SSL error page and the run 'succeeds' with junk. The
    draft must preflight the relay it is about to use — staged (a race can
    kill the upstream after the runner's staging check) or self-started —
    exactly once per process."""

    def test_dead_upstream_relay_raises(self, monkeypatch):
        """A staged port whose upstream answers 503 → UcRelayUnavailable,
        never proxy kwargs against a dead tunnel."""
        mod = _load_template()
        fake = _FakeRelay("tunnel_failed")
        port = fake.start()
        try:
            monkeypatch.setenv("SCRAPER_UC_RELAY_PORT", str(port))
            mod._PREFLIGHTED_PORTS.clear()
            with pytest.raises(mod.UcRelayUnavailable):
                mod._make_sb_kwargs()
        finally:
            fake.stop()

    def test_dead_accepted_upstream_relay_raises(self, monkeypatch):
        """The prod shape verbatim: accepts the CONNECT then closes
        mid-handshake → loud failure, not an SSL-error junk run."""
        mod = _load_template()
        fake = _FakeRelay("dead")
        port = fake.start()
        try:
            monkeypatch.setenv("SCRAPER_UC_RELAY_PORT", str(port))
            mod._PREFLIGHTED_PORTS.clear()
            with pytest.raises(mod.UcRelayUnavailable):
                mod._make_sb_kwargs()
        finally:
            fake.stop()

    def test_healthy_relay_preflights_once_then_wins(self, monkeypatch):
        """Happy path pinned + the memo: one preflight per process, then the
        staged port is used for every per-page session."""
        mod = _load_template()
        fake = _FakeRelay("healthy")
        port = fake.start()
        try:
            monkeypatch.setenv("SCRAPER_UC_RELAY_PORT", str(port))
            mod._PREFLIGHTED_PORTS.clear()
            calls = {"n": 0}
            real = mod._relay_upstream_preflight

            def counting(p):
                calls["n"] += 1
                return real(p)

            monkeypatch.setattr(mod, "_relay_upstream_preflight", counting)
            kwargs = mod._make_sb_kwargs()
            assert kwargs["proxy"] == f"127.0.0.1:{port}"
            kwargs2 = mod._make_sb_kwargs()
            assert kwargs2["proxy"] == f"127.0.0.1:{port}"
            assert calls["n"] == 1, "the preflight must run once per process"
        finally:
            fake.stop()

    def test_no_proxy_skips_the_preflight(self, monkeypatch):
        """--no-proxy never talks to a relay (deliberate direct mode)."""
        mod = _load_template()
        monkeypatch.delenv("SCRAPER_UC_RELAY_PORT", raising=False)
        monkeypatch.setattr(uc_relay, "get_relay_port", lambda: None)
        kwargs = mod._make_sb_kwargs(no_proxy=True)
        assert "proxy" not in kwargs
