"""[wave-91 Surface A] src/uc_relay.py — local residential-proxy auth relay.

THE discriminating local proof for the uc transport (plan §Honest PX-class
test statement): a fake upstream that DEMANDS Proxy-Authorization 407s a
direct client but 200s a client that arrives through the relay with NO
credentials — i.e. Chrome-side never sees a 407 (W91-08/09/10: a 407 reaching
Chrome raises a native auth dialog that deadlocks UC's reconnect).

Lifecycle locks: the relay serves while the main thread blocks (W91-11 v3
bug — a run_until_complete loop that stops when the caller returns never
accepts), and stop() cancels live handler tasks instead of hanging (W91-13).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_uc_relay.py -q
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.uc_relay as uc_relay  # noqa: E402


# ── fake upstream: a local proxy that enforces Proxy-Authorization ─────────


class FakeUpstream:
    """Threaded TCP server that behaves like an auth-enforcing upstream proxy:
    CONNECT/GET without ``Proxy-Authorization`` → 407; with it → 200 and the
    tunnel echoes client bytes (so "bytes flow" is provable without a real
    site or browser)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.seen_auth: list = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(5)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            head_text = head.decode("latin1")
            request_line = head_text.split("\r\n", 1)[0]
            auth = None
            for line in head_text.split("\r\n")[1:]:
                if line.lower().startswith("proxy-authorization:"):
                    auth = line.split(":", 1)[1].strip()
            self.seen_auth.append(auth)
            if auth is None:
                conn.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
                return
            parts = request_line.split()
            if parts and parts[0].upper() == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                try:  # tunnel echo: EVERY chunk the relay pipe forwards comes
                    # back tagged — incl. buffered leftover request bytes.
                    conn.settimeout(1.0)
                    while True:
                        data = conn.recv(4096)
                        if not data:
                            break
                        conn.sendall(b"TUNNEL:" + data)
                except (OSError, socket.timeout):
                    pass
            else:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\nPROXIED-BODY-OK"
                )
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture()
def upstream():
    up = FakeUpstream().start()
    yield up
    up.stop()


@pytest.fixture(autouse=True)
def _relay_reset(monkeypatch):
    """Isolate the process-level singleton + kill switch for every test."""
    monkeypatch.delenv(uc_relay.UC_TRANSPORT_ENV, raising=False)
    uc_relay.stop_relay()
    uc_relay.set_credential_loader(None)
    yield
    uc_relay.stop_relay()


def _raw_connect(port: int):
    """CONNECT straight to ``port`` with NO auth (the discriminating half)."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = sock.recv(4096)
        if not chunk:
            break
        resp += chunk
    return sock, resp


def _creds(loader_target):
    return lambda: ("127.0.0.1", loader_target, "unit-user", "unit-pass")


class TestRelayInjectsAuth:
    def test_direct_client_gets_407(self, upstream):
        """The upstream REALLY enforces — a credential-less client is 407'd."""
        sock, resp = _raw_connect(upstream.port)
        sock.close()
        status = resp.split(b"\r\n", 1)[0]
        assert b"407" in status, f"expected 407, got {status!r}"

    def test_relay_injects_auth_on_connect(self, upstream):
        """Through the relay the SAME credential-less client tunnels fine —
        the relay injected Proxy-Authorization toward the upstream."""
        uc_relay.set_credential_loader(_creds(upstream.port))
        port = uc_relay.get_relay_port()
        assert port, "relay must start when a credential loader is injected"
        sock, resp = _raw_connect(port)
        status = resp.split(b"\r\n", 1)[0]
        assert b"200 Connection established" in status, f"got {status!r}"
        sock.sendall(b"ping")
        echoed = b""  # leftover piped request bytes may echo first — read on
        sock.settimeout(3)
        while b"TUNNEL:ping" not in echoed:
            chunk = sock.recv(4096)
            if not chunk:
                break
            echoed += chunk
        sock.close()
        # bytes flowed BOTH ways through the injected-auth tunnel (leftover
        # piped request bytes and the post-connect ping may arrive coalesced)
        assert b"TUNNEL:" in echoed and b"ping" in echoed, (
            f"tunnel dead: {echoed[:200]!r}"
        )
        assert upstream.seen_auth and upstream.seen_auth[-1], (
            "upstream must have received injected Proxy-Authorization"
        )

    def test_relay_forwards_absolute_form_get(self, upstream):
        """Plain-GET path: absolute-form target forwarded, auth injected,
        client sent none."""
        uc_relay.set_credential_loader(_creds(upstream.port))
        port = uc_relay.get_relay_port()
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(
            b"GET http://example.com/path HTTP/1.1\r\nHost: example.com\r\n\r\n"
        )
        resp = b""
        while b"PROXIED-BODY-OK" not in resp and len(resp) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
        sock.close()
        assert b"PROXIED-BODY-OK" in resp, f"GET path dead: {resp[:200]!r}"
        assert upstream.seen_auth and upstream.seen_auth[-1]


class TestRelayLifecycle:
    def test_serves_while_main_thread_blocks(self, upstream):
        """W91-11 v3 regression lock: the relay's loop must RUN while the
        caller's main thread is blocked (SeleniumBase). A run_until_complete
        loop that stops when the caller returns never accepts."""
        uc_relay.set_credential_loader(_creds(upstream.port))
        port = uc_relay.get_relay_port()
        assert port
        result: dict = {}

        def _client():
            try:
                sock, resp = _raw_connect(port)
                result["ok"] = b"200 Connection established" in resp
                sock.close()
            except Exception as exc:  # surfaced, not swallowed
                result["error"] = f"{type(exc).__name__}: {exc}"

        th = threading.Thread(target=_client, daemon=True)
        th.start()
        time.sleep(1.5)  # main thread BLOCKS; the relay must still serve
        th.join(timeout=5)
        assert "error" not in result, f"relay client failed: {result.get('error')}"
        assert result.get("ok"), "relay did not serve while main thread blocked"

    def test_get_relay_port_none_without_creds(self):
        uc_relay.set_credential_loader(lambda: None)
        assert uc_relay.get_relay() is None
        assert uc_relay.get_relay_port() is None

    def test_kill_switch_disables_relay(self, monkeypatch, upstream):
        """SCRAPER_UC_TRANSPORT=0 → no relay, nothing binds (D8)."""
        uc_relay.set_credential_loader(_creds(upstream.port))
        monkeypatch.setenv(uc_relay.UC_TRANSPORT_ENV, "0")
        assert uc_relay.get_relay() is None
        assert uc_relay.get_relay_port() is None

    def test_singleton_and_shutdown(self, upstream):
        """Two get_relay() calls → one relay, one port; stop() then restart
        clean; and stop() must NOT hang while a tunnel is live (W91-13)."""
        uc_relay.set_credential_loader(_creds(upstream.port))
        r1 = uc_relay.get_relay()
        r2 = uc_relay.get_relay()
        assert r1 is not None and r1 is r2 and r1.port == r2.port

        # hold a live tunnel open across stop()
        sock, resp = _raw_connect(r1.port)
        assert b"200 Connection established" in resp.split(b"\r\n", 1)[0]
        t0 = time.monotonic()
        uc_relay.stop_relay()
        elapsed = time.monotonic() - t0
        sock.close()
        assert elapsed < 8, f"stop() took {elapsed:.1f}s with a live tunnel"

        # restart clean: a NEW relay on a working port
        r3 = uc_relay.get_relay()
        assert r3 is not None and r3 is not r1
        sock, resp = _raw_connect(r3.port)
        assert b"200 Connection established" in resp.split(b"\r\n", 1)[0]
        sock.close()

    def test_resolve_rejects_incomplete_credentials(self):
        """A loader returning a partial tier must resolve to None — never a
        half-configured relay (D3: guard-pass must imply relay-creds)."""
        assert uc_relay.resolve_residential_upstream(None) is None
        assert uc_relay.resolve_residential_upstream(lambda: None) is None
        assert uc_relay.resolve_residential_upstream(
            lambda: ("", 22225, "user", "pw")
        ) is None
        assert uc_relay.resolve_residential_upstream(
            lambda: ("host", 0, "user", "pw")
        ) is None
        resolved = uc_relay.resolve_residential_upstream(
            lambda: ("host", "22225", "user", "pw")
        )
        assert resolved == ("host", 22225, "user", "pw")
        # loader exceptions are a resolve failure, not a crash
        def _boom():
            raise RuntimeError("no")

        assert uc_relay.resolve_residential_upstream(_boom) is None

    def test_kill_switch_shape_default_is_on(self):
        """D8: canonical probe.py:85 env shape — unset (default) is ON."""
        assert uc_relay.uc_transport_enabled() is True
