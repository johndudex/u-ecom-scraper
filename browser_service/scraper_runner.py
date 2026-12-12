import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "/app")
DISPLAY = os.environ.get("DISPLAY", ":98")
BROWSER_SERVICE_URL = os.environ.get("BROWSER_SERVICE_URL", "http://127.0.0.1:8001")

# [wave-93.3 D5] The stealth flavors that SELF-LAUNCH their own browser and
# must NOT receive the shared Scraper Chrome's CDP endpoint. Single source of
# truth: server.py's _run_scrape_guarded ensure-skip guard imports THIS tuple
# (server → runner import direction ONLY — a runner-side `from .server import`
# would drag FastAPI into every subprocess-launching caller; see the wave-14
# note at the CDP staging below). Keep both sites in lockstep — drift pin:
# tests/test_wave933_d5_scraper_ensure_skip.py (TestLockstepDriftPin).
STEALTH_SELF_LAUNCH_FLAVORS = ("cloak", "uc")

# ── Active-run registry + cancellation [wave-14 job-133/317] ────────────────
# rid (the /tmp run-dir basename, e.g. "scrape_ab12...") → run metadata. The
# registry lets /cancel reach a run by rid or by the django job_id that was
# stamped into the /scrape payload, WITHOUT any lock: dict ops are GIL-atomic
# and the cancel path never touches PROBE_LOCK (which a wedged probe can hold
# for minutes — a cancel that waits on it is not a cancel).
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_RUNS_LOCK = threading.Lock()


def _register_run(rid: str, *, job_id: int = 0, scraper_name: str = "") -> None:
    if not rid:
        return
    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_RUNS[rid] = {
            "job_id": int(job_id or 0),
            "scraper_name": scraper_name,
            "pid": None,
            "cancel": False,
            "started": time.time(),
        }


def _unregister_run(rid: str) -> None:
    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_RUNS.pop(rid, None)


def _rids_for_job(job_id: int) -> list[str]:
    with _ACTIVE_RUNS_LOCK:
        return [
            rid for rid, meta in _ACTIVE_RUNS.items()
            if job_id and meta.get("job_id") == job_id
        ]


def request_cancel(rid: str = "", job_id: int = 0) -> dict[str, Any]:
    """Cancel matching in-flight run(s): set the flag (stops the retry loop)
    and SIGKILL the subprocess group (stops the current attempt). Returns a
    small report; never raises, never blocks on a lock the run itself holds.
    """
    rids = [rid] if rid else []
    if job_id:
        rids.extend(r for r in _rids_for_job(job_id) if r not in rids)
    killed: list[str] = []
    flagged: list[str] = []
    unknown: list[str] = []
    for r in rids:
        with _ACTIVE_RUNS_LOCK:
            meta = _ACTIVE_RUNS.get(r)
            if meta is None:
                unknown.append(r)
                continue
            meta["cancel"] = True
            pid = meta.get("pid")
        flagged.append(r)
        if pid:
            try:
                os.killpg(pid, signal.SIGKILL)
                killed.append(r)
            except (ProcessLookupError, PermissionError, OSError):
                # already gone / not a session leader — the flag still holds
                pass
    return {
        "requested": rids,
        "flagged": flagged,
        "killed": killed,
        "unknown": unknown,
    }


def _run_cancelled(rid: str) -> bool:
    with _ACTIVE_RUNS_LOCK:
        meta = _ACTIVE_RUNS.get(rid)
    return bool(meta and meta.get("cancel"))


def active_runs_snapshot() -> list[dict[str, Any]]:
    """Read-only view for /health (rid aliases + ages, never the full cmd).

    B1-4: also exposes the current attempt's ``pid`` — the orphan killer uses
    it to protect a live run's process tree without blanket-skipping the whole
    kill cycle for hours.
    """
    with _ACTIVE_RUNS_LOCK:
        now = time.time()
        return [
            {
                "rid": rid,
                "job_id": meta.get("job_id") or None,
                "scraper_name": meta.get("scraper_name") or "",
                "pid": meta.get("pid"),
                "age_s": round(now - (meta.get("started") or now), 1),
                "cancelling": bool(meta.get("cancel")),
            }
            for rid, meta in sorted(_ACTIVE_RUNS.items())
        ]


# ── [wave-33 C3] rc≠0 containment: killpg + one-shot chrome sweep ──────────
# The BFS-from-dead-parent orphan killer cannot reach the reparented cloak
# Chromium (its parent died; it hangs off init). On any non-zero scraper
# exit — especially returncode <= -9, where the group leader was SIGKILLed
# and the grandchildren escaped — we killpg the group AND sweep: only chrome
# processes BORN during this attempt, outside the protected set, die. Four
# safety layers: the cmdline pattern, the /proc-starttime anchor, the
# protected set (persistent ∪ registry-live ∪ sibling-run trees), and the
# anchored kill itself.


def _proc_children_local(pid: int) -> list[int]:
    try:
        with open(f"/proc/{pid}/task/{pid}/children", "r") as fh:
            return [int(p) for p in fh.read().split()]
    except (OSError, ValueError):
        return []


def _descendants(pid: int) -> set[int]:
    """BFS the /proc children tree of pid (root included when alive)."""
    seen: set[int] = set()
    frontier = [pid]
    while frontier and len(seen) < 4096:
        p = frontier.pop()
        if p in seen:
            continue
        seen.add(p)
        frontier.extend(_proc_children_local(p))
    return seen


def _proc_starttime_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat (ticks since boot), or None if gone.

    Raw tick values are comparable BETWEEN processes without knowing boot
    time or tick rate — enough to answer "was this process born during the
    failed attempt".
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read()
        # comm can contain spaces/parens — split after the LAST ')'
        return int(data.rpartition(b")")[2].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _pgrep_chrome_pids() -> list[int]:
    """PIDs whose cmdline matches chrome|chromium (pgrep -f; a /proc cmdline
    walk is the fallback where pgrep is absent)."""
    try:
        out = subprocess.run(
            ["pgrep", "-f", "chrome|chromium"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return [int(p) for p in out.stdout.split()]
    except (FileNotFoundError, subprocess.SubprocessError, ValueError):
        pass
    found: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "chrome" in cmd or "chromium" in cmd:
            found.append(int(entry))
    return found


def _persistent_chrome_pids() -> set[int]:
    """Root pids of the persistent Chromes (MCP + Scraper) via browser_pool.

    ImportError in a slim container propagates — the caller degrades.
    """
    from . import browser_pool

    h = browser_pool.health()
    return {h[k] for k in ("mcp_pid", "scraper_pid") if h.get(k)}


def _registry_live_pids() -> set[int]:
    """Trees protecting in-flight probe/navigate calls (server registry)."""
    from .server import _ephemeral_protected_pids

    return _ephemeral_protected_pids()


def _protected_pids_for_sweep() -> set[int]:
    """Everything the sweep must never kill: persistent Chrome trees ∪
    sibling live-run trees ∪ registry-live ephemeral trees. Each source is
    best-effort — a missing one degrades coverage, never raises."""
    protected: set[int] = set()
    try:
        for root in _persistent_chrome_pids():
            protected |= _descendants(root)
    except Exception:
        pass
    try:
        with _ACTIVE_RUNS_LOCK:
            pids = [m.get("pid") for m in _ACTIVE_RUNS.values() if m.get("pid")]
        for p in pids:
            protected |= _descendants(p)
    except Exception:
        pass
    try:
        protected |= _registry_live_pids()
    except Exception:
        pass
    return protected


def _chrome_sweep(born_at_or_after: int | None, protected: set[int]) -> list[int]:
    """One-shot chrome sweep for a failed attempt; returns the killed pids.

    Anchored on /proc starttime ticks: only processes born at/after the
    attempt's own birth tick and outside ``protected`` are SIGKILLed, so
    persistent Chromes, sibling runs and in-flight probes/navigates survive
    even when the pattern over-matches.
    """
    if born_at_or_after is None:
        return []
    killed: list[int] = []
    for pid in _pgrep_chrome_pids():
        if pid in protected:
            continue
        st = _proc_starttime_ticks(pid)
        if st is None or st < born_at_or_after:
            continue  # gone since the listing, or born before this run
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return killed


def _contain_failed_attempt(
    proc: subprocess.Popen, child_start_ticks: int | None
) -> list[int]:
    """rc≠0 containment: killpg the attempt's group (reaches same-group
    survivors of an already-dead leader) then one-shot sweep the ESCAPED
    chrome (reparented cloak — invisible to tree walks). Returns the swept
    pids for the log."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass  # group already gone
    try:
        killed = _chrome_sweep(child_start_ticks, _protected_pids_for_sweep())
    except Exception:
        logger.exception("C3 sweep errored — containment degraded")
        killed = []
    if killed:
        logger.warning(
            "C3 sweep: killed %d escaped chrome process(es) born during the "
            "failed attempt: %s",
            len(killed),
            killed,
        )
    return killed


# ── Chrome crash detection ──────────────────────────────────────────────
# When a scraper dies because Chrome became unresponsive/closed (common on
# long browser sessions — e.g. iterating 200+ specialties), the service can
# restart Chrome + retry. Code bugs (Python Traceback) are NOT retried
# (left to code_tester). [browser resilience: B-service]

# Real Chrome/CDP PROCESS death — the browser/tab closed or the endpoint died.
# Only these benefit from a Chrome restart + retry (a fresh browser recovers
# them). Per-page errors are deliberately EXCLUDED (see below).
_CHROME_CRASH_MARKERS = (
    "Target page, has been closed",
    "Target closed",
    "Browser has been closed",
    "Browser closed",
    "connect ECONNREFUSED",
    "playwright._impl._api_types.Error: Target",
    "Page.goto: Target closed",
    "Execution context was destroyed",
)
# Deliberately EXCLUDED — these are per-page/network errors, NOT Chrome crashes,
# so a Chrome restart + full-scrape retry cannot fix them (the same URL is still
# slow/down). Retrying just burns retries × the time limit and wedges the shared
# Chrome for the next caller:
#   "net::ERR_CONNECTION_"      — one URL failed to load (site slow/down/blocked)
#   "Navigation failed because" — single-page navigation failure
#   "CDP"                       — far too broad (matches any CDP log line)

_PYTHON_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\)")


def _is_chrome_death(stderr: str) -> bool:
    """True if stderr indicates a Chrome/CDP crash (retryable), not a code bug."""
    if not stderr:
        return False
    return any(marker in stderr for marker in _CHROME_CRASH_MARKERS)


def _is_cdp_connect_failure(stderr: str) -> bool:
    """F2: a connect_over_cdp failure naming the local CDP endpoint.

    Prod jobs 325/328/334 died at browser connect (1-3s after an orphan-kill
    cycle) with `pw.chromium.connect_over_cdp(http://127.0.0.1:9223)` →
    ECONNREFUSED. Because a Python Traceback is always attached, the old
    classifier called it a code bug and refused the available retry — even
    though a Chrome restart is exactly the remedy. The CDP-endpoint naming is
    unambiguous (never a site-outage string), so this relaxation cannot
    misfire on genuine code bugs that merely raise ConnectionError.
    """
    if not stderr:
        return False
    if "connect_over_cdp" not in stderr:
        return False
    return any(
        marker in stderr
        for marker in ("ECONNREFUSED", "Target closed", "Connection refused", "9223")
    )


# [wave-93.4 B3] UC/seleniumbase driver death: the driver is PRIVATE to the
# subprocess (not the shared CDP Chrome), so F2's connect_over_cdp/9223
# anchors never match. The wire-protocol/loopback anchors below are as
# unambiguous as F2's — a site-side ConnectionError names a public host.
# These are the driver/loopback arms of route_after_testing's
# _TRANSPORT_DEATH_RE MINUS the relay arms (relay staging declines are
# pre-launch returns, not subprocess deaths — already loud via wave-93.2 D1).
# A bare InvalidSessionIdException is also NOT matched (a
# driver-quit-then-use is a draft bug, not a transport death).
_DRIVER_DEATH_RE = re.compile(
    r"maxretryerror[^\n]{0,160}/session/"
    r"|(?:127\.0\.0\.1|localhost|\[::1\])[^\n]{0,160}(?:connection\s?refused|econnrefused|connectionrefusederror|max retries exceeded)"
    r"|(?:connection\s?refused|connectionrefusederror|econnrefused)[^\n]{0,160}(?:127\.0\.0\.1|localhost)"
    r"|(?:chromedriver|geckodriver|msedgedriver)[^\n]{0,120}(?:refused|died|not reachable|has exited|unexpectedly exited)"
    r"|webdriverexception[^\n]{0,160}(?:not reachable|cannot connect|devtoolsactiveport|refused|disconnected|tab crashed)"
    r"|devtoolsactiveport file doesn'?t exist"
    r"|chrome not reachable"
    r"|(?:cannot connect to the (?:chromedriver|driver))",
    re.IGNORECASE,
)


def _is_driver_connect_failure(stderr: str) -> bool:
    """[wave-93.4 B3] a PRIVATE-driver connect/death failure (UC/seleniumbase
    subprocess lane). Same medicine as F2/F3: retry despite the traceback —
    a fresh driver is exactly the remedy."""
    if not stderr:
        return False
    return bool(_DRIVER_DEATH_RE.search(stderr))


def _has_traceback(stderr: str) -> bool:
    """True if stderr contains a Python Traceback (code bug — don't retry)."""
    return bool(_PYTHON_TRACEBACK_RE.search(stderr or ""))


# F3 [job-140]: Playwright's TargetClosedError. playwright ≥1.4x renamed the
# crash surface: the exception is `TargetClosedError` and its message is
# "Target page, context or browser has been closed" — which matches NO legacy
# marker above ("Target page, has been closed" and "Browser has been closed"
# both differ, and the lowercase "browser" variant loses the case-sensitive
# match). It ALSO always rides a Python traceback (the draft failed to catch
# it), so the `_has_traceback` veto suppressed the retry every time. Prod
# job-140: discovery found 23 URLs, Chrome died mid-run, and the run was
# recorded failed with ZERO retries — a fresh browser was exactly the remedy.
# Same rationale as _is_cdp_connect_failure: these strings are unambiguous
# browser-death messages, never site outages or logic bugs. (Matched
# case-insensitively so the lowercase "browser" variant can't slip through;
# the third text is the legacy "Browser has been closed" marker made
# traceback-proof — it was chrome death before, just never retried when a
# traceback rode along.)
_TARGET_CLOSED_TEXTS = (
    "targetclosederror",
    "target page, context or browser has been closed",
    "browser has been closed",
)


def _is_target_closed(stderr: str) -> bool:
    """F3 [job-140]: a Playwright TargetClosedError — retried DESPITE traceback.

    TargetClosedError always arrives inside a traceback (it is an exception the
    draft didn't catch), so it can never pass the ``_has_traceback`` veto. The
    exception name + canonical message identify a dead browser/tab, which a
    Chrome restart + retry is the documented remedy for.
    """
    if not stderr:
        return False
    low = stderr.lower()
    return any(text in low for text in _TARGET_CLOSED_TEXTS)


# M2: restart cooldown — concurrent /scrapes share the one scraper Chrome with
# no mutual exclusion; two failures in quick succession would restart it twice,
# killing the other scrape's session mid-run. One restart per window is enough.
_RESTART_COOLDOWN_S = 30.0
_last_restart_ts: float = 0.0


def _restart_scraper_chrome() -> None:
    """Restart the scraper Chrome instance to free resources for the script."""
    global _last_restart_ts
    now = time.monotonic()
    if now - _last_restart_ts < _RESTART_COOLDOWN_S:
        logger.info(
            "Scraper Chrome restarted within %.0fs — skipping duplicate restart",
            _RESTART_COOLDOWN_S,
        )
        return
    try:
        resp = httpx.post(
            f"{BROWSER_SERVICE_URL}/restart-cdp",
            json={"label": "scraper"},
            timeout=30,
        )
        if resp.status_code == 200:
            _last_restart_ts = now
            logger.info("Restarted scraper Chrome before scraper run")
            time.sleep(2)
        else:
            logger.warning("Failed to restart scraper Chrome: %s", resp.text[:200])
    except Exception as exc:
        logger.warning("Could not restart scraper Chrome: %s", exc)


def _delete_discovery_checkpoint(scraper_dir: str) -> None:
    """Delete ``discovered_urls_checkpoint.json`` after a successful run (H3).

    Without this, a checkpoint written during one run (e.g. code_tester's
    capped sample) persists and the next invocation loads it, skipping Phase 1
    and silently extracting only the checkpointed URLs (locumtenens 38-of-3771
    bug). The scraper writes the checkpoint to SCRIPT_DIR (=
    os.path.dirname(scraper_path)) and this container runs the scraper with
    cwd=scraper_dir, so both resolve here. Silent no-op when absent.
    [discovery-coverage-gate §4]

    IMPORTANT: only call after a SUCCESSFUL run. The Chrome-crash retry path
    (returncode != 0) reloads the checkpoint to resume mid-run — deleting it
    before a retry would discard discovered URLs and redo work.
    """
    if not scraper_dir:
        return
    path = os.path.join(scraper_dir, "discovered_urls_checkpoint.json")
    try:
        if os.path.isfile(path):
            os.remove(path)
            logger.info("scraper_runner: removed discovery checkpoint %s", path)
    except OSError as exc:
        logger.warning(
            "scraper_runner: could not remove checkpoint %s: %s", path, exc
        )


def _post_run(result: Any, scraper_path: str, elapsed: float) -> dict[str, Any]:
    """Find output file, read its CONTENT, build result dict. Shared by success + failure paths.

    Stateless /scrape: returns the output CONTENT (not a filesystem path) so the
    caller never needs access to browser_service's /tmp staging dir. The chown
    block that lived here (root→uid1000 for the old shared volume) is gone — no
    shared volume means no uid mismatch to fix.
    """
    scraper_dir = os.path.dirname(scraper_path) or PROJECT_ROOT
    output_file = _find_output_file(scraper_dir)
    product_count = _count_products(output_file) if output_file else 0

    # H3: after a SUCCESSFUL run, delete the discovery checkpoint so the next
    # invocation starts fresh. Guarded on returncode == 0 because the Chrome-crash
    # retry path (the ONLY legitimate mid-run checkpoint consumer) hits this hook
    # with returncode != 0 between attempts — it must NOT lose its checkpoint.
    # [discovery-coverage-gate §4]
    if result.returncode == 0:
        _delete_discovery_checkpoint(scraper_dir)

    output_content = ""
    output_name = ""
    if output_file:
        logger.info(
            "Post-run: output=%s, items=%d (partial=%s)",
            os.path.basename(output_file), product_count,
            result.returncode != 0,
        )
        try:
            with open(output_file, "r", encoding="utf-8", errors="replace") as f:
                output_content = f.read()
            output_name = os.path.basename(output_file)
        except OSError as exc:
            logger.warning("Post-run: could not read output %s: %s", output_file, exc)

    return {
        "returncode": result.returncode,
        "stdout": (result.stdout or "")[:50000],  # cap to avoid bloating the response
        "stderr": (result.stderr or "")[:50000],
        "output_content": output_content,   # full output JSON text (caller persists it)
        "output_name": output_name,         # e.g. "output_2026-...json"
        "product_count": product_count,
        "duration": elapsed,
    }


# [wave-93.2 D1] Neutral CONNECT target for the staged-relay preflight: one
# tiny tunnel handshake through the relay proves the upstream is reachable
# and the injected auth is accepted. Never a scrape target.
_RELAY_PREFLIGHT_TARGET = ("www.example.com", 80)
_RELAY_PREFLIGHT_TIMEOUT = 5.0


def _relay_upstream_preflight(port: int) -> bool:
    """[wave-93.2 D1] CONNECT through the staged relay to a neutral target.

    A TCP-alive relay with a DEAD upstream (expired residential session,
    unusable creds) is exactly the prod yeti shape: the draft's Chrome
    CONNECTs, the relay cannot reach the upstream and closes the socket
    mid-handshake, and Chrome reports ERR_SSL_PROTOCOL_ERROR on the TLS
    target — a junk run that LOOKS like a site problem. One CONNECT here
    converts that into a loud staging decline before the draft ever
    launches. Proxy values are never logged.
    """
    host, target_port = _RELAY_PREFLIGHT_TARGET
    req = (
        f"CONNECT {host}:{target_port} HTTP/1.1\r\n"
        f"Host: {host}:{target_port}\r\n\r\n"
    ).encode("latin1")
    try:
        with socket.create_connection(
            ("127.0.0.1", port), timeout=_RELAY_PREFLIGHT_TIMEOUT
        ) as sock:
            sock.settimeout(_RELAY_PREFLIGHT_TIMEOUT)
            sock.sendall(req)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buf += chunk
    except OSError as exc:
        logger.error(
            "uc relay preflight FAILED (port %d): %s: %s — declining to "
            "stage a relay whose upstream is unreachable",
            port, type(exc).__name__, str(exc)[:120],
        )
        return False
    first_line = buf.split(b"\r\n", 1)[0].decode("latin1", "replace").strip()
    toks = first_line.split()
    code = toks[1] if len(toks) >= 2 else ""
    if code != "200":
        logger.error(
            "uc relay preflight FAILED (port %d): upstream answered %r — "
            "declining to stage (residential creds/upstream unusable)",
            port, first_line[:60],
        )
        return False
    return True


def _stage_uc_relay_port() -> int | None:
    """[wave-91 D2/D3/D11; wave-93.2 D1] Port of the in-process uc relay,
    for stamping SCRAPER_UC_RELAY_PORT into a uc draft's env.

    Creds come from browser_service/config.py's residential loader — the
    SAME loader family the probe's uc rung injects (probe.py sets it at
    module import), so a guard-pass implies relay-creds; PROXY_CONFIG_PATH
    honored. Starting the relay here means every uc draft inherits a live
    port. [wave-93.2 D1] Every decline is LOUD (the reason is logged —
    never a silent None), and a staged port must pass an upstream
    preflight: a TCP-alive relay whose residential upstream is dead
    produced prod's ERR_SSL_PROTOCOL_ERROR scraper-lane death. Returns None
    when the transport is off / unconfigured / unhealthy — the template
    then fails loudly rather than silently scraping proxyless. Proxy values
    are never logged.
    """
    try:
        import src.uc_relay as uc_relay

        from .config import residential_upstream_loader
    except Exception as exc:
        logger.error(
            "uc relay staging unavailable: import failed %s: %s",
            type(exc).__name__, str(exc)[:120],
        )
        return None
    # SAME creds source as probe.py's uc rung (it injects this loader family
    # at module import) — wave-93.2 recon verified the two paths identical.
    uc_relay.set_credential_loader(residential_upstream_loader)
    if not uc_relay.uc_transport_enabled():
        logger.warning(
            "uc relay staging declined: %s=0 (kill switch) — the uc draft "
            "will fail loudly unless it runs with --no-proxy",
            uc_relay.UC_TRANSPORT_ENV,
        )
        return None
    port = uc_relay.get_relay_port()
    if not port:
        logger.warning(
            "uc relay staging declined: no usable relay (residential creds "
            "unconfigured in browser_service config/env, or relay bind "
            "failure) — the uc draft will fail loudly unless --no-proxy"
        )
        return None
    if not _relay_upstream_preflight(port):
        return None
    logger.info(
        "uc relay staged on 127.0.0.1:%d (preflight OK; creds source = "
        "browser_service.config residential tier, same as the probe rung)",
        port,
    )
    return port


def run_scraper_script(
    scraper_path: str,
    args: list[str] | None = None,
    timeout: int = 3600,
    env_overrides: dict[str, str] | None = None,
    max_retries: int = 3,
    rid: str = "",
    job_id: int = 0,
) -> dict[str, Any]:
    """Run a scraper script with Chrome-crash retry support.

    On Chrome/CDP death (not a code bug), restarts Chrome + retries with
    exponential backoff (10s → 20s → 40s). The scraper's own checkpoint/resume
    (B-core, if the template implements it) ensures retries don't redo work.

    ``rid`` [wave-14] registers the run in ``_ACTIVE_RUNS`` so ``/cancel`` can
    reach it (by rid, or by the django ``job_id``) — the flag breaks the retry
    loop between attempts and the endpoint kills the current process group.
    Registration wraps the impl so EVERY return path (success, code bug,
    crash-exhausted, timeout, exception) unregisters.
    """
    _register_run(rid, job_id=job_id, scraper_name=os.path.basename(scraper_path))
    try:
        return _run_scraper_script_impl(
            scraper_path, args, timeout, env_overrides, max_retries, rid,
        )
    finally:
        _unregister_run(rid)


def _run_scraper_script_impl(
    scraper_path: str,
    args: list[str] | None = None,
    timeout: int = 3600,
    env_overrides: dict[str, str] | None = None,
    max_retries: int = 3,
    rid: str = "",
) -> dict[str, Any]:
    cmd = ["python3", scraper_path]
    if args:
        cmd.extend(args)
    if "--xvfb" not in cmd:
        try:
            with open(scraper_path, "r", errors="ignore") as _f:
                _src = _f.read()
            if "--xvfb" in _src:
                cmd.append("--xvfb")
        except OSError:
            cmd.append("--xvfb")

    env = {
        **os.environ,
        "DISPLAY": DISPLAY,
        "PROJECT_ROOT": PROJECT_ROOT,
        "PYTHONUNBUFFERED": "1",
    }
    # [wave-14 job-317] Safe-path + explicit import path. Python auto-prepends
    # the SCRIPT'S DIRECTORY to sys.path, so a stray ``bisect.py`` (job-317's
    # RCA scratch file) sitting in /tmp next to nothing in particular — or any
    # leftover in a staged run dir — shadowed stdlib for every later scraper
    # and the failure looked like a phantom ModuleAttributeError. With
    # PYTHONSAFEPATH=1 the auto-prepend is gone; PYTHONPATH re-adds EXACTLY
    # what drafts legitimately need: /app (``src.http_fetch`` imports) and the
    # run dir (staged sibling modules). Inherited PYTHONPATH entries ride along.
    env["PYTHONSAFEPATH"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (
            PROJECT_ROOT,
            os.path.dirname(scraper_path) or PROJECT_ROOT,
            os.environ.get("PYTHONPATH", ""),
        ) if p
    )
    if env_overrides:
        env.update(env_overrides)
    _stealth = (env.get("STEALTH_BROWSER", "") or "").strip().lower()
    # [wave-93.3 D5] shared constant — server.py's ensure-skip guard imports
    # this same STEALTH_SELF_LAUNCH_FLAVORS (lockstep by construction)
    if _stealth in STEALTH_SELF_LAUNCH_FLAVORS:
        # [wave-38/91] cloak AND uc drafts self-launch their own browser —
        # handing either the shared Scraper Chrome's CDP endpoint is wrong
        # (a uc draft would ignore it at best, and the pop keeps the relay
        # transport the only proxy story inside the subprocess).
        env.pop("BROWSER_CDP_ENDPOINT", None)
        if _stealth == "uc":
            port = _stage_uc_relay_port()
            if port:
                env["SCRAPER_UC_RELAY_PORT"] = str(port)
    else:
        # [wave-38 T6] compose's SCRAPER_CDP_PORT env var is the deploy-time
        # source of truth (browser_pool reads the same var) — not a hard-coded
        # 9223 (ECONNREFUSED wherever they differ). Read DIRECTLY: a relative
        # browser_pool import here would execute the package __init__, which
        # does `from .server import app` — dragging FastAPI onto the
        # subprocess-launch path (wave-14's stub-package loader exists to
        # dodge exactly that).
        env["BROWSER_CDP_ENDPOINT"] = (
            f"http://127.0.0.1:{os.environ.get('SCRAPER_CDP_PORT', '9223')}"
        )

    start = time.time()
    backoff = 10  # seconds, doubles each retry (capped at 60)
    last_result_dict: dict[str, Any] = {}

    for attempt in range(1, max_retries + 1):
        # [wave-14] A cancel that arrives between attempts must not relaunch.
        if rid and _run_cancelled(rid):
            logger.warning("Scraper run cancelled before attempt %d (rid=%s)", attempt, rid)
            return {
                "returncode": -1,
                "stdout": last_result_dict.get("stdout", ""),
                "stderr": f"Cancelled before attempt {attempt}",
                "output_file": "",
                "product_count": 0,
                "duration": round(time.time() - start, 2),
                "cancelled": True,
            }
        attempt_start = time.time()
        logger.info("Scraper run attempt %d/%d: %s %s", attempt, max_retries,
                     os.path.basename(scraper_path), " ".join(args or []))
        try:
            # M1: Popen + communicate (NOT subprocess.run) with
            # start_new_session=True so a timeout can SIGKILL the whole
            # process group. subprocess.run reaps the child inside its own
            # TimeoutExpired handling, leaving grandchildren (node drivers,
            # selenium browsers) running — the documented orphan/wedge hazard.
            # pgid == pid for a session leader, and the pgid stays valid while
            # any member lives, so killpg(proc.pid) is safe post-timeout.
            # Note: Playwright-detached Chromium (cloak mode) escapes the
            # group by design — F1's in-flight counter + the orphan killer
            # cover that residual.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=os.path.dirname(scraper_path) or PROJECT_ROOT,
                env=env,
                start_new_session=True,
            )
            # [wave-14] publish the pid so /cancel can killpg the CURRENT
            # attempt; if a cancel landed during the spawn window, apply it
            # here instead of racing the whole run.
            with _ACTIVE_RUNS_LOCK:
                if rid in _ACTIVE_RUNS:
                    _ACTIVE_RUNS[rid]["pid"] = proc.pid
                    _spawn_cancelled = _ACTIVE_RUNS[rid].get("cancel", False)
                else:
                    _spawn_cancelled = False
            # [wave-33 C3] sweep anchor = this attempt's own birth tick —
            # everything it spawns (incl. the escaped cloak browser) is born
            # at/after this; everything else predates it.
            _child_ticks = _proc_starttime_ticks(proc.pid)
            if _spawn_cancelled:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            try:
                stdout_s, stderr_s = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except Exception:
                        pass
                stdout_s, stderr_s = proc.communicate()  # reap
                # [wave-33 C3] the cloak browser escapes the killpg — one-shot
                # sweep before handing the Chrome back to the next caller.
                try:
                    _chrome_sweep(_child_ticks, _protected_pids_for_sweep())
                except Exception:
                    logger.exception("C3 sweep errored after timeout — containment degraded")
                result = subprocess.CompletedProcess(
                    cmd, proc.returncode, stdout_s, stderr_s
                )
                raise subprocess.TimeoutExpired(cmd, timeout, stderr=stderr_s)
            result = subprocess.CompletedProcess(
                cmd, proc.returncode, stdout_s, stderr_s
            )
            elapsed = round(time.time() - attempt_start, 2)
            logger.info(
                "Scraper exited code %d in %ds (attempt %d/%d)",
                result.returncode, elapsed, attempt, max_retries,
            )

            # Success.
            if result.returncode == 0:
                return _post_run(result, scraper_path, round(time.time() - start, 2))

            # [wave-33 C3] rc≠0 containment BEFORE the retry decision: the
            # group may hold survivors and the cloak browser escapes it
            # entirely — killpg + one-shot sweep (especially returncode <= -9:
            # the group leader was SIGKILLed; the grandchildren reparented to
            # init where no tree walk can reach them).
            _contain_failed_attempt(proc, _child_ticks)

            # Non-zero exit — classify: Chrome crash (retryable) vs code bug.
            stderr = result.stderr or ""
            chrome_crash = (
                (_is_chrome_death(stderr) and not _has_traceback(stderr))
                or _is_cdp_connect_failure(stderr)  # F2: retry despite traceback
                or _is_target_closed(stderr)  # F3 [job-140]: retry despite traceback
                or _is_driver_connect_failure(stderr)  # W93.4: retry despite traceback
            )

            if chrome_crash:
                logger.warning(
                    "Scraper: Chrome crash detected (attempt %d/%d). stderr: %s",
                    attempt, max_retries, stderr[:500],
                )
                if attempt < max_retries:
                    logger.info(
                        "Scraper: restarting Chrome + retrying in %ds (attempt %d/%d)...",
                        backoff, attempt + 1, max_retries,
                    )
                    _restart_scraper_chrome()
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    last_result_dict = _post_run(result, scraper_path, elapsed)
                    continue
                else:
                    logger.warning(
                        "Scraper: Chrome crashes exhausted after %d attempts — returning partial result",
                        max_retries,
                    )
            else:
                # Code bug (Traceback) — don't retry, return immediately.
                logger.info(
                    "Scraper: code error (not Chrome crash) — not retrying. stderr: %s",
                    stderr[:500],
                )

            return _post_run(result, scraper_path, round(time.time() - start, 2))

        except subprocess.TimeoutExpired:
            # A timeout means the scraper is SLOW or HUNG — NOT a Chrome crash.
            # Retrying the SAME work in the SAME time budget finishes neither
            # (locumtenens' slow form-POST discovery retried 3×180s here for
            # zero benefit, and the intervening Chrome restarts wedged the shared
            # Scraper Chrome so run_execution hung on it). So: do NOT retry.
            # Restart Chrome once so a wedged browser doesn't hang the NEXT
            # caller, then return the timeout to the caller (code_tester/probe
            # treat it as inconclusive; run_execution applies its own budget).
            logger.error(
                "Scraper timed out after %ds — slow/hung work, not a Chrome crash; "
                "NOT retrying (same work would time out again). Restarting Chrome "
                "to clear any wedge for the next caller.",
                timeout,
            )
            _restart_scraper_chrome()
            # [wave-63] Salvage: the templates flush partial output every
            # FLUSH_EVERY items — read the freshest file floored to THIS
            # attempt before the workdir is torn down, instead of the
            # unconditional hard-zero (job 662 lost everything at the wall).
            _partial = _harvest_partial_output(
                os.path.dirname(scraper_path), attempt_start
            )
            if _partial:
                logger.warning(
                    "Scraper: salvaged partial output on timeout (%d raw rows) — "
                    "caller records FAILED with rows, never COMPLETED",
                    _partial["product_count"],
                )
                return {
                    "returncode": -1,
                    "stdout": "",
                    "stderr": f"Timed out after {timeout}s [budget_wall_timeout]",
                    "timed_out": True,
                    "duration": round(time.time() - start, 2),
                    **_partial,
                }
            return {
                "returncode": -1,
                "stdout": "",
                "stderr": f"Timed out after {timeout}s [budget_wall_timeout]",
                "output_file": "",
                "product_count": 0,
                "duration": round(time.time() - start, 2),
            }

        except Exception as exc:
            logger.exception("Scraper execution failed (attempt %d/%d)", attempt, max_retries)
            return {
                "returncode": -1,
                "stdout": "",
                "stderr": str(exc),
                "output_file": "",
                "product_count": 0,
                "duration": round(time.time() - start, 2),
            }

    # Exhausted retries with partial output from last attempt.
    if last_result_dict:
        last_result_dict["duration"] = round(time.time() - start, 2)
        logger.info(
            "Scraper: returning partial result from last attempt (%d items)",
            last_result_dict.get("product_count", 0),
        )
        return last_result_dict
    return {
        "returncode": -1,
        "stdout": "",
        "stderr": f"Exhausted all {max_retries} retries",
        "output_file": "",
        "product_count": 0,
        "duration": round(time.time() - start, 2),
    }


def _find_output_file(site_folder: str, mtime_floor: float | None = None) -> str:
    if not site_folder or not os.path.isdir(site_folder):
        return ""
    try:
        candidates = sorted(
            [
                os.path.join(site_folder, f)
                for f in os.listdir(site_folder)
                if f.startswith("output_") and f.endswith(".json")
            ]
        )
        # [wave-63] F8 parity with run_execution._find_newest_output: only
        # files written at/after the floor are eligible (a mid-flush
        # ``.json.tmp`` sidecar never matches the suffix filter).
        if mtime_floor is not None:
            candidates = [
                c for c in candidates if os.path.getmtime(c) >= mtime_floor
            ]
        return candidates[-1] if candidates else ""
    except Exception:
        return ""


def _harvest_partial_output(
    workdir: str, mtime_floor: float
) -> dict[str, Any] | None:
    """[wave-63] Timeout/crash salvage: read the freshest output the run
    flushed (templates flush partial output every FLUSH_EVERY items).

    Floored to the ATTEMPT start (not the outer start) so a prior retry's
    file is never credited. Returns ``None`` when nothing fresh exists — the
    caller keeps its hard-zero shape. Never raises.
    """
    try:
        path = _find_output_file(workdir, mtime_floor=mtime_floor)
        if not path:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
        if not content.strip():
            return None
        return {
            "output_file": path,
            "output_name": os.path.basename(path),
            "output_content": content,
            "product_count": _count_products(path),
        }
    except Exception:
        return None


def _count_products(output_path: str) -> int:
    """Count extracted items in an output file.

    The output list key varies by content type — ``products`` for shopping,
    ``jobs`` for job_posting, ``articles``, ``threads``, etc. (see
    ``src/content_types.py`` output_key). Hardcoding ``"products"`` silently
    reports 0 for every non-product job, so the pipeline marks a successful
    600-job extraction as failed. Instead, count the primary item list: the
    largest top-level list in the output JSON (the standard schema has exactly
    one — site/metadata are dicts). Generic across all content types.
    """
    if not output_path or not os.path.isfile(output_path):
        return 0
    try:
        with open(output_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return max(
                (len(v) for v in data.values() if isinstance(v, list)),
                default=0,
            )
        return 0
    except Exception:
        return 0
