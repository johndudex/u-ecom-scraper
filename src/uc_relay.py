"""Local residential-proxy auth relay for the wave-91 uc transport.

Chrome 158 cannot authenticate a proxy by any in-browser mechanism (extension
auth is dead and inline ``user:pass`` never authenticates — W91-08/09/10; a
407 that reaches Chrome raises a NATIVE auth dialog that deadlocks UC's
reconnect). So the uc transport never lets Chrome see a 407: Chrome points at
THIS relay on 127.0.0.1 with no credentials, and the relay injects
``Proxy-Authorization`` toward the residential upstream. Proven end-to-end by
scratch/wave91_guardian/spike_v4_per_session.py (W91-12 PASS).

Contract notes:
- stdlib only (asyncio/threading/base64/deque) — imported by BOTH browser_
  service and draft subprocesses (PYTHONPATH=/app), so it must not drag any
  service dependency.
- The asyncio loop runs on a daemon thread via ``run_forever`` so it serves
  while the caller's main thread blocks inside SeleniumBase (the W91-11 v3
  bug: a ``run_until_complete`` loop stops when the caller returns and never
  accepts).
- Credentials arrive via an INJECTED loader (plan D3) — never hardcoded, never
  logged. browser_service passes a loader built on browser_service/config.py
  ``get_proxy_config()`` (the same loader family as the probe tier guard);
  the template-side fallback passes a ``src.proxy``-based one.
- ONE kill switch guards the whole transport: ``SCRAPER_UC_TRANSPORT`` (D8),
  read at call time, canonical probe.py env shape (exactly "0" = off).
- ``stop()`` cancels live handler tasks — a polite wait hangs forever while
  tunnels are open (W91-13).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import threading
from collections import deque

logger = logging.getLogger(__name__)

UC_TRANSPORT_ENV = "SCRAPER_UC_TRANSPORT"


def uc_transport_enabled() -> bool:
    """True unless ``SCRAPER_UC_TRANSPORT`` is exactly "0" (kill switch, D8)."""
    return os.environ.get(UC_TRANSPORT_ENV, "1").strip().lower() != "0"


def resolve_residential_upstream(
    loader,
) -> tuple[str, int, str, str] | None:
    """Resolve ``(host, port, username, password)`` via the injected loader.

    Returns None when the loader is unset, yields nothing, raises, or yields
    an incomplete tier — a HALF-configured relay must never start (D3:
    guard-pass must imply relay-creds). Proxy values are never logged.
    """
    if loader is None:
        return None
    try:
        creds = loader()
    except Exception as exc:
        logger.info(
            "uc relay credential loader failed: %s: %s",
            type(exc).__name__,
            str(exc)[:120],
        )
        return None
    if not creds:
        return None
    try:
        host, port, username, password = creds
        port_int = int(port)
    except (TypeError, ValueError):
        return None
    if not host or not username or port_int <= 0:
        return None
    return (str(host), port_int, str(username), str(password or ""))


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


class ResidentialAuthRelay:
    """Local forward proxy (127.0.0.1, ephemeral port) that injects
    ``Proxy-Authorization`` toward one residential upstream.

    CONNECT → tunnel (auth injected on the upstream CONNECT only); absolute-
    form GET → forwarded with injected auth. The CLIENT-facing side never
    requires credentials, so Chrome never sees a 407. Errors land in a capped
    ring (``relay.errors``) instead of the log — no proxy values ever there.
    """

    def __init__(self, up_host: str, up_port: int, username: str, password: str):
        self.up_host = up_host
        self.up_port = int(up_port)
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._auth_value = f"Basic {token}"
        self.loop = asyncio.new_event_loop()
        self.server = None
        self.port: int | None = None
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._tasks: set = set()
        self.errors: deque = deque(maxlen=20)  # capped error ring

    def note_error(self, exc: Exception) -> None:
        self.errors.append(f"{type(exc).__name__}: {exc}")

    async def _start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    def start(self) -> int:
        """Start the loop thread + listener; returns the bound local port."""
        self._thread.start()
        fut = asyncio.run_coroutine_threadsafe(self._start(), self.loop)
        fut.result(timeout=10)
        return int(self.port)

    def stop(self) -> None:
        """Stop accepting, CANCEL live handler tasks, stop the loop.

        Bounded by construction (W91-13: a polite shutdown hangs forever
        while tunnels are live): handler tasks are cancelled, every await in
        the shutdown coroutine is timeout-wrapped, and the whole submission
        itself is bounded — stop() always returns.
        """

        async def _shutdown():
            if self.server is not None:
                self.server.close()
                try:
                    await asyncio.wait_for(self.server.wait_closed(), timeout=2)
                except Exception:
                    pass
            for task in list(self._tasks):
                task.cancel()
            if self._tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*list(self._tasks), return_exceptions=True),
                        timeout=2,
                    )
                except Exception:
                    pass

        try:
            fut = asyncio.run_coroutine_threadsafe(_shutdown(), self.loop)
            fut.result(timeout=5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _handle(self, c_reader: asyncio.StreamReader, c_writer):
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            req_line = await asyncio.wait_for(c_reader.readline(), 20)
            parts = req_line.decode("latin1").strip().split()
            if len(parts) < 3:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                await self._tunnel(c_reader, c_writer, host, int(port or 443))
            elif target.startswith("http://"):
                await self._forward_http(c_reader, c_writer, req_line, target)
        except Exception as e:
            self.note_error(e)
        finally:
            if task is not None:
                self._tasks.discard(task)
            try:
                c_writer.close()
            except Exception:
                pass

    async def _tunnel(self, c_reader: asyncio.StreamReader, c_writer, host, port):
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(self.up_host, self.up_port), 20
        )
        up_writer.write(
            (
                f"CONNECT {host}:{port} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Proxy-Authorization: {self._auth_value}\r\n"
                f"Proxy-Connection: keep-alive\r\n\r\n"
            ).encode("latin1")
        )
        await up_writer.drain()
        status = await asyncio.wait_for(up_reader.readline(), 25)
        toks = status.decode("latin1").split()
        code = toks[1] if len(toks) >= 2 else "502"
        while True:
            line = await up_reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
        if code == "200":
            c_writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await c_writer.drain()
            await asyncio.gather(
                _pipe(c_reader, up_writer), _pipe(up_reader, c_writer)
            )
        else:
            self.note_error(Exception(f"upstream CONNECT status {code} for {host}"))
            c_writer.write(
                f"HTTP/1.1 {code} Tunnel failed\r\nContent-Length: 0\r\n\r\n".encode()
            )
            await c_writer.drain()
            up_writer.close()

    async def _forward_http(self, c_reader, c_writer, req_line, target):
        headers = []
        while True:
            line = await asyncio.wait_for(c_reader.readline(), 20)
            if not line or line in (b"\r\n", b"\n"):
                break
            low = line.lower()
            if low.startswith(b"proxy-authorization:") or low.startswith(
                b"proxy-connection:"
            ):
                continue
            headers.append(line)
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(self.up_host, self.up_port), 20
        )
        up_writer.write(req_line)
        for h in headers:
            up_writer.write(h)
        up_writer.write(
            (
                f"Proxy-Authorization: {self._auth_value}\r\n"
                f"Proxy-Connection: close\r\n\r\n"
            ).encode("latin1")
        )
        await up_writer.drain()
        await asyncio.gather(_pipe(c_reader, up_writer), _pipe(up_reader, c_writer))


# ── process-level singleton (lazy; D2) ──────────────────────────────────────

_relay: ResidentialAuthRelay | None = None
_cred_loader = None  # injected via set_credential_loader (D3)


def set_credential_loader(loader) -> None:
    """Inject the credential loader used by :func:`get_relay`.

    browser_service injects a ``browser_service.config.get_proxy_config()``-
    based loader (same loader family as the probe tier guard); the template's
    fallback self-start injects a ``src.proxy``-based one. Last writer wins
    within a process — each process kind injects exactly one kind.
    """
    global _cred_loader
    _cred_loader = loader


def get_relay() -> ResidentialAuthRelay | None:
    """The started process-level relay, or None (kill switch / no creds /
    bind failure). Idempotent: the first successful start is reused."""
    global _relay
    if _relay is not None:
        return _relay
    if not uc_transport_enabled():
        return None
    creds = resolve_residential_upstream(_cred_loader)
    if creds is None:
        return None
    relay = ResidentialAuthRelay(*creds)
    try:
        relay.start()
    except Exception as exc:
        logger.warning(
            "uc relay failed to start: %s: %s", type(exc).__name__, str(exc)[:150]
        )
        try:
            relay.stop()
        except Exception:
            pass
        return None
    logger.info("uc relay listening on 127.0.0.1:%d (auth injected upstream)", relay.port)
    _relay = relay
    return relay


def get_relay_port() -> int | None:
    relay = get_relay()
    return relay.port if relay is not None else None


def stop_relay() -> None:
    """Stop the singleton (if any) and reset it so a later get_relay()
    starts fresh (test + teardown seam)."""
    global _relay
    relay, _relay = _relay, None
    if relay is not None:
        relay.stop()
