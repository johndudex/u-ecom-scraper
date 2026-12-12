"""Shared HTTP client for browser_service /scrape calls (W8).

Every webapp-side /scrape caller used to do a bare ``httpx.post`` +
``raise_for_status()`` (or no status check at all) — a browser-service 429
backpressure response or a 502 under memory pressure then surfaced as an
empty ``output_content``, a "successful" re-run with zero products, or an
opaque ``HTTPStatusError``. This helper gives all five call sites one
bounded-retry policy:

- **Transient (retry):** 429 / 502 / 503 / 504 and transport errors
  (timeout / connect / remote-protocol) — exactly what browser_service emits
  while saturated or restarting Chrome. Retry-After is honored from the
  response header first, then the JSON body.
- **Fatal (never retry):** 404 ("source invalid" — a distinct signal both
  existing consumers already special-case) and every other status (a 400 is
  a bad payload; retrying manufactures load and lies about the cause).
- **Budget:** ``total_budget_s`` (default ``timeout + 240``) short-circuits
  the remaining attempts. Attempt counts alone allow ~33 minutes inside one
  tool call (3 × 660s + backoff) — long enough to trip the celery/LLM
  timeout layers this helper is meant to protect. QW-5 (job-312): the final
  attempt is exempt from the short-circuit and gets at least
  ``FINAL_ATTEMPT_MIN_S`` even past the nominal budget, so worst case is
  budget + one bounded attempt — a retry with a real window instead of a
  guaranteed-loss sliver that reads as a scrape defect.

Never raises: failures come back as ``ScrapeResult(ok=False)`` with a
``transient``/``throttled`` classification the caller can surface honestly.
"""

from __future__ import annotations

import logging
import os
import time
import urllib.parse
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

# [wave-14] browser_service base URL for the /cancel helper. django settings
# first (the webapp runs inside Django), env fallback for bare-process tests.
try:  # pragma: no cover - trivial config resolution
    from django.conf import settings as _dj_settings

    BROWSER_SERVICE_URL = getattr(
        _dj_settings, "BROWSER_SERVICE_URL", ""
    ) or os.environ.get("BROWSER_SERVICE_URL", "http://browser_service:8001")
except Exception:  # pragma: no cover - django not configured
    BROWSER_SERVICE_URL = os.environ.get(
        "BROWSER_SERVICE_URL", "http://browser_service:8001"
    )

# Retry only what backpressure/instability looks like — NOT a scrape bug.
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
HTTP_NOT_FOUND = 404
HTTP_THROTTLED = 429

# Transport failures worth another attempt (connection refused mid-restart,
# read timeouts on a wedged executor). Anything else from httpx is fatal.
TRANSIENT_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.RemoteProtocolError,
)

# Headroom beyond the scrape's own server-side timeout before the retry
# budget closes (default for total_budget_s).
DEFAULT_BUDGET_SLACK_S = 240.0
# Don't start an attempt we can't hope to finish.
MIN_ATTEMPT_BUDGET_S = 5.0
DEFAULT_RETRY_AFTER_S = 5.0
MAX_RETRY_AFTER_S = 60.0
# QW-5 (job-312): floor for the final attempt's per-attempt timeout. A retry
# sliced to a sliver of the caller's timeout always fails and misreads as a
# scrape defect (false strategy cascade); the last attempt gets a real window
# even past the nominal budget (bounded overshoot: budget + one attempt).
FINAL_ATTEMPT_MIN_S = 300.0


@dataclass
class ScrapeResult:
    """Outcome of one ``post_scrape_with_retry`` call."""

    ok: bool = False            # HTTP 200 + parseable JSON body
    status: int | None = None   # final HTTP status (None = no response at all)
    data: dict = field(default_factory=dict)
    error: str | None = None    # human-readable reason when not ok
    transient: bool = False     # last failure was the retryable class
    throttled: bool = False     # a 429 was observed (backpressure signal)
    attempts: int = 0
    # [wave-16 B3] The server's OWN diagnosis, surfaced verbatim from its
    # classified 502/503 body (error_class ∈ {chrome_crash, memory_pressure,
    # resource, ...}) so a gateway outage RCA is one log line, not an
    # archaeology dig. Empty when the body carried nothing (or no body).
    server_error_class: str = ""
    body_error: str = ""

    @property
    def error_class(self) -> str:
        """job-311 F-C spirit: refuse != breakage. Deterministic buckets."""
        if self.ok:
            return "ok"
        if self.status == HTTP_NOT_FOUND:
            return "not_found"
        if self.throttled:
            return "throttled"
        return "transient" if self.transient else "fatal"

    @property
    def unavailable(self) -> bool:
        """[wave-16 B3] browser_service itself said it cannot serve.

        True when its classified error body named an infra class, or when it
        was unreachable outright after every attempt (status None). This — not
        a site-side failure — is what should park a job, never strategy-switch
        it: the strategy was never given a fair window.
        """
        if not self.ok and self.status is None:
            return True
        return self.server_error_class in _SERVER_INFRA_CLASSES


# error_class values browser_service stamps on its classified 502/503 bodies —
# all meaning "the gateway/infrastructure failed", never "the site won".
_SERVER_INFRA_CLASSES = frozenset({"chrome_crash", "memory_pressure", "resource"})


def _retry_after_seconds(resp: httpx.Response | None) -> float:
    """Retry-After: response header first, then the JSON body, else default."""
    if resp is None:
        return DEFAULT_RETRY_AFTER_S
    raw = resp.headers.get("Retry-After")
    if not raw:
        try:
            raw = (resp.json() or {}).get("retry_after")
        except ValueError:
            raw = None
    try:
        return min(max(float(raw), 1.0), MAX_RETRY_AFTER_S)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER_S


def throttle_retry_after(exc: BaseException) -> float | None:
    """[wave-33 C1a] browser-service said HTTP 429 — backpressure, not a
    site verdict.

    Returns the capped Retry-After seconds when *exc* is a 429 raised from a
    browser-service call, else None. Callers PARK on this: a caller that
    treats a 429 as a failed rung escalates its ladder into a saturated
    service and multiplies launches instead of reducing them (the C1-gate
    ordering constraint — tolerance ships before the gate).
    """
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            if exc.response.status_code == HTTP_THROTTLED:
                return _retry_after_seconds(exc.response)
        except AttributeError:  # pragma: no cover - malformed fake in tests
            pass
    return None


def _sleep_for_retry(resp: httpx.Response | None, deadline: float) -> bool:
    """Sleep toward the next attempt, capped by the budget. False = out of budget."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(_retry_after_seconds(resp), remaining))
    return True


def _attempt_timeout(
    timeout: float, deadline: float, attempt: int, max_attempts: int
) -> float:
    """Per-attempt httpx timeout for this attempt (QW-5, job-312).

    Attempt 1 keeps the FULL timeout — healthy single-attempt runs pay
    nothing. Middle attempts get what's left of the budget (floored at
    ``MIN_ATTEMPT_BUDGET_S``) so they can't overrun it. The final attempt is
    floored at ``FINAL_ATTEMPT_MIN_S`` (capped by the caller's timeout) even
    past the nominal budget — a real chance instead of a guaranteed loss.
    Never exceeds the caller's ``timeout``.
    """
    if attempt <= 1:
        return timeout
    remaining = deadline - time.monotonic()
    if attempt >= max_attempts:
        return max(min(timeout, remaining), min(FINAL_ATTEMPT_MIN_S, timeout))
    return min(timeout, max(remaining, MIN_ATTEMPT_BUDGET_S))


def bounded_scrape_attempts(
    timeout: float, total_budget_s: float | None = None, payload_cap: int = 3
) -> int:
    """[wave-33 C3] /scrape payload attempts bound.

    Chrome-crash retries stay load-bearing (F2/F3 recovery), but total
    attempts are bounded by the caller's remaining budget:
    ``min(payload_cap, max(2, floor(slack / timeout)))`` where
    ``slack = budget − timeout`` (default budget ``timeout +
    DEFAULT_BUDGET_SLACK_S``). The floor of 2 guarantees one crash
    recovery; an explicit payload cap below it (short probes) is honored.
    """
    budget = (
        total_budget_s if total_budget_s is not None else timeout + DEFAULT_BUDGET_SLACK_S
    )
    try:
        slack = max(0.0, float(budget) - float(timeout))
        fits = int(slack // float(timeout)) if timeout > 0 else 0
    except (TypeError, ValueError):
        fits = 0
    return min(int(payload_cap), max(2, fits))


def _summarize_failure(result: ScrapeResult) -> str:
    if result.throttled:
        return (
            f"browser_service throttled the scrape (HTTP 429) after "
            f"{result.attempts} attempt(s) — backpressure, re-run may succeed"
        )
    if result.status is None:
        return f"browser_service unreachable after {result.attempts} attempt(s)"
    base = (
        f"browser_service returned HTTP {result.status} after "
        f"{result.attempts} attempt(s)"
    )
    # B3: append the server's own classification so the artifact says WHY
    # (chrome_crash / memory_pressure / resource) instead of a bare status.
    if result.server_error_class:
        base += f" error_class={result.server_error_class}"
    if result.body_error:
        base += f": {result.body_error[:160]}"
    return base


def post_scrape_with_retry(
    url: str,
    payload: dict,
    *,
    timeout: float,
    total_budget_s: float | None = None,
    max_attempts: int = 3,
) -> ScrapeResult:
    """POST ``payload`` to a browser_service /scrape endpoint with bounded retries.

    ``timeout`` is the per-attempt httpx timeout (callers keep their existing
    "scrape timeout + transport cushion" value); ``total_budget_s`` (default
    ``timeout + DEFAULT_BUDGET_SLACK_S``) bounds the whole call.
    """
    budget = (
        total_budget_s
        if total_budget_s is not None
        else timeout + DEFAULT_BUDGET_SLACK_S
    )
    deadline = time.monotonic() + budget
    result = ScrapeResult()

    for attempt in range(1, max_attempts + 1):
        is_final = attempt == max_attempts
        # Short-circuit: attempt-counts alone can hold a worker for ~33 min.
        # The final attempt is exempt (QW-5) — it gets a real window bounded
        # by FINAL_ATTEMPT_MIN_S instead of a guaranteed-loss sliver.
        if (
            not is_final
            and attempt > 1
            and deadline - time.monotonic() < MIN_ATTEMPT_BUDGET_S
        ):
            result.attempts = attempt - 1
            break
        result.attempts = attempt
        attempt_timeout = _attempt_timeout(timeout, deadline, attempt, max_attempts)
        if attempt_timeout < timeout:
            logger.info(
                "browser_http: %s attempt %d/%d timeout sliced %.0fs -> %.0fs "
                "(retry budget)",
                url, attempt, max_attempts, timeout, attempt_timeout,
            )
        try:
            resp = httpx.post(url, json=payload, timeout=attempt_timeout)
        except TRANSIENT_EXCEPTIONS as exc:
            result.status = None
            result.transient = True
            logger.warning(
                "browser_http: %s transient (%s), attempt %d/%d",
                url, exc, attempt, max_attempts,
            )
            if attempt < max_attempts and _sleep_for_retry(None, deadline):
                continue
            break
        except httpx.HTTPError as exc:
            # Non-transient transport problem (bad URL, invalid request).
            result.error = f"browser_service unreachable: {exc}"
            return result

        result.status = resp.status_code
        if resp.status_code == httpx.codes.OK:
            try:
                result.data = resp.json()
            except ValueError:
                result.error = "browser_service returned a non-JSON 200 body"
                return result
            result.ok = True
            result.transient = False
            result.error = None
            return result
        if resp.status_code == HTTP_NOT_FOUND:
            # "Source invalid" — a distinct signal callers special-case.
            result.error = "Scraper rejected by browser_service (source invalid)"
            return result
        if resp.status_code in RETRYABLE_STATUS_CODES:
            result.transient = True
            if resp.status_code == HTTP_THROTTLED:
                result.throttled = True
            # B3: capture the server's own diagnosis from its classified body
            # (present on every 502/503 browser_service emits since B2). The
            # LAST one wins — it describes the state that exhausted the ladder.
            try:
                _body = resp.json() or {}
            except ValueError:
                _body = {}
            if _body.get("error_class"):
                result.server_error_class = str(_body["error_class"])[:60]
            if _body.get("error"):
                result.body_error = str(_body["error"])[:300]
            if attempt < max_attempts and _sleep_for_retry(resp, deadline):
                continue
            break
        # Any other status is fatal — don't manufacture more load.
        result.error = f"browser_service returned HTTP {resp.status_code}"
        return result

    if not result.ok and not result.error:
        result.error = _summarize_failure(result)
    return result


# [wave-37 W37-NEW-A] Infra signatures that mean the failure belongs to the
# browser-service fleet, not the draft. Marker texts are the exact strings the
# fleet emits: BROWSER_SERVICE_UNAVAILABLE (shell_tools run_scraper outage
# banner), navigate_throttled (discovery_coverage.stop_reason under gateway
# 429 backpressure), "memory gate tripped" (server.py W4 admission refusal),
# Errno 11 (fork EAGAIN under memory pressure — the prod 502 root cause).
_INFRA_MARKERS = (
    "BROWSER_SERVICE_UNAVAILABLE",
    "navigate_throttled",
    "memory gate tripped",
    "Errno 11",
    # [wave-93.4 B2] Residual-leak patch: these are the CLIENT's own
    # emissions (_summarize_failure :225-235 / throttle :217-222) — the draft
    # cannot produce them (they name browser_service), and requests' site-side
    # phrasing is "502 Server Error: …", never "browser_service returned
    # HTTP 502". A report whose only failure signals are these is a gateway
    # outage: park (wave-37 medicine), never a strategy switch.
    "browser_service returned HTTP 502",
    "browser_service returned HTTP 503",
    "browser_service returned HTTP 504",
    "browser_service throttled the scrape",
)
# The crash channel additionally carries the site-flavored throttle phrasing
# the /scrape retry ladder surfaces ("HTTP 429", "Too Many Requests").
_INFRA_CRASH_MARKERS = _INFRA_MARKERS + ("HTTP 429", "Too Many Requests")


def report_extracted_items(report: dict) -> int:
    """Items the tester actually extracted — mirrors route_after_testing's
    canonical ``_extracted_item_count`` ladder (the report carries counts
    top-level AND nested under ``results``; ``successful_extractions`` is the
    code-tester's primary key). Shared with graph.py's PASS sanitizer
    [wave-37 W37-NEW-B] so both verdict gates read the same contract."""
    results = report.get("results") if isinstance(report, dict) else None
    for key in ("successful_extractions", "extracted_items", "item_count"):
        v = report.get(key)
        if v is None and isinstance(results, dict):
            v = results.get(key)
        if isinstance(v, (int, float)) and v:
            return int(v)
    sp = report.get("sample_products") or []
    if sp:
        return len(sp)
    so = report.get("sample_output") or {}
    if isinstance(so, dict):
        for v in so.values():
            if isinstance(v, list):
                return len(v)
    return 0


def report_is_infra_blocked(report: dict) -> str | None:
    """Return a reason string when EVERY failure signal in a test report is
    browser-service infrastructure (429 backpressure, unavailable gateway,
    memory gate), else None.

    [wave-37 W37-NEW-A] Prod 671/672: the outage text landed INSIDE a written
    test report (born at shell_tools when run_scraper's /scrape 429'd), which
    the cascade read as a normal NEEDS_FIXES/CRASH report and burned 4 retest
    arms on. A report that ALSO carries a real draft defect, or that extracted
    real items, is NOT infra — the cascade must keep judging those.
    """
    if not isinstance(report, dict):
        return None
    if report_extracted_items(report) > 0:
        return None
    # Issue messages are draft-defect text — only the narrow infra set excuses
    # them. The crash channel and the discovery stop_reason additionally carry
    # the site-throttle phrasing the /scrape retry ladder surfaces, so they are
    # excused by the wider marker set too.
    issue_signals: list[str] = []
    for issue in report.get("issues") or []:
        if isinstance(issue, dict):
            issue_signals.append(str(issue.get("message") or ""))
    crash = str(report.get("crash_error") or "")
    cov = report.get("discovery_coverage")
    stop_reason = str(cov.get("stop_reason") or "") if isinstance(cov, dict) else ""
    # One non-infra issue ⇒ mixed report: real defect wins, cascade judges it.
    real = [s for s in issue_signals if s and not any(m in s for m in _INFRA_MARKERS)]
    if real:
        return None
    for s in (crash, stop_reason):
        if s and any(m in s for m in _INFRA_CRASH_MARKERS):
            return s[:200]
    for s in issue_signals:
        if s and any(m in s for m in _INFRA_MARKERS):
            return s[:200]
    return None


def cancel_scrape(job_id: int, rid: str = "") -> dict:
    """[wave-14] Ask browser_service to cancel in-flight /scrape run(s).

    Fire-and-forget: the cancel endpoint is lock-free and answers in
    microseconds, but this client still uses a SHORT timeout and never raises —
    a caller that is cancelling is usually also giving up, and a cancel that
    hangs its caller just relocates the hang. Returns the browser_service
    report (``flagged``/``killed``/``unknown``) or ``{"requested": False,
    "error": ...}`` when unreachable.
    """
    try:
        resp = httpx.post(
            f"{BROWSER_SERVICE_URL}/cancel",
            json={"rid": rid or "", "job_id": int(job_id or 0)},
            timeout=10.0,
        )
        if resp.status_code == 200:
            return resp.json() or {}
        return {"requested": False, "error": f"HTTP {resp.status_code}"}
    except Exception as exc:
        logger.warning("cancel_scrape(job=%s): browser_service unreachable: %s", job_id, exc)
        return {"requested": False, "error": str(exc)[:200]}


# ── [wave-16 B3] dependency health: probe, bounded pre-flight, park ────────
# A browser_service outage used to be indistinguishable from a site failure:
# the cascade strategy-switched (or the executor burned its ladder) against an
# infrastructure that could not serve ANY strategy. Now callers can ask "is
# the gateway healthy", wait briefly for it, and PARK the job when it is not —
# a beat task resumes parked jobs once /health recovers.

HEALTH_TIMEOUT_S = 6.0
PREFLIGHT_MAX_WAIT_S = float(os.environ.get("BROWSER_SERVICE_PREFLIGHT_WAIT_S", "120"))
PREFLIGHT_POLL_S = 10.0
# [wave-16 B3] Beat-resumer batch (oldest parked first) per tick — small by
# design: the scrape worker pool is 3 slots, so a stampede only queues anyway.
BROWSER_RESUME_BATCH = int(os.environ.get("BROWSER_RESUME_BATCH", "3"))
# [wave-33 T33-2] Absent/unset = the safe default (accept degraded). Setting
# it restores the wave-16 literal-"ok" semantics everywhere
# browser_service_healthy() is used — resolved at import; the browser-service
# boot line logs the resolved value for deploy-day visibility.
HEALTH_STRICT = os.environ.get("HEALTH_STRICT", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)


def _health_poll_failure(reason: str) -> bool:
    """Log ONE line per failed /health poll, then read as "no".

    RCA 2026-10-27 (prod 10/26 park storm): a failed poll used to vanish —
    bare ``except`` → ``False`` — so the pre-flight's 120s of failures left
    zero evidence on the worker side while browser_service's own logs looked
    healthy. Reason strings carry status codes and exception class names
    only, never a response body.
    """
    logger.warning("browser_service /health poll failed: %s", reason[:200])
    return False


# ── [wave-93.3 D2] fast health lane URL ─────────────────────────────────────
# browser_service serves a read-only /health mirror on a fast lane (port
# 8004, browser_service/fast_health.py) so dashboard polls and celery
# pre-flights stop queueing behind the main event loop on 8001. The URL is
# DERIVED — no new required env anywhere: swap the port on the RESOLVED
# BROWSER_SERVICE_URL. An explicit settings/env BROWSER_SERVICE_HEALTH_URL
# wins (ops rollback: point it back at the legacy 8001 /health verbatim).
FAST_HEALTH_PORT = 8004


def _swap_url_port(url: str, port: int) -> str:
    """Return ``url`` with its netloc port replaced (appended when absent).

    urllib.parse-based so real hostnames parse; scheme/path/query survive.
    """
    parts = urllib.parse.urlsplit(url)
    userinfo, sep, hostport = parts.netloc.rpartition("@")
    if hostport.startswith("["):
        host = hostport[: hostport.find("]") + 1]  # IPv6 literal, drop :port
    else:
        host = hostport.split(":", 1)[0]
    netloc = f"{userinfo}{sep}{host}:{port}"
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc))


def _health_url() -> str:
    """Fast-lane /health URL: explicit override, else derived (port swap)."""
    override = ""
    try:
        override = (
            getattr(_dj_settings, "BROWSER_SERVICE_HEALTH_URL", "") or ""
        ).strip()
    except Exception:  # pragma: no cover - django not configured
        override = os.environ.get("BROWSER_SERVICE_HEALTH_URL", "")
    if override:
        return override
    return _swap_url_port(f"{BROWSER_SERVICE_URL}/health", FAST_HEALTH_PORT)


def browser_service_healthy() -> bool:
    """[wave-33 T33-2] True when browser_service answers 200 AND is browsable.

    ``ok`` is always healthy. ``degraded`` (200) is accepted ONLY when the
    body carries ``browsable: true`` — launch capability, not Chrome
    aliveness: a service whose pools are poisoned or whose recent launches
    all failed must NOT receive testers (they would die in ~1ms launch
    errors — park-into-failure, worse than parking). Anything else — 503
    (dead / degraded_persistent), a transport error, a non-JSON body, a body
    without a browsable verdict — reads as "no": a maybe is a no.

    Set HEALTH_STRICT=1 to restore the wave-16 literal-"ok" gate (the
    pre-wave-33 behavior) without a code change.

    [wave-93.3 D2] The GET targets the FAST lane (``_health_url``).
    Deploy-window fallback: a ``ConnectError`` there means the fast
    listener is ABSENT (old browser_service image mid-deploy) — ONE legacy
    GET of ``{BROWSER_SERVICE_URL}/health`` decides instead; refused on
    both is a definitive no. A timeout NEVER falls back: the legacy lane
    shares the same event loop, so polling it again cannot rescue a wedge.
    """
    try:
        try:
            resp = httpx.get(_health_url(), timeout=HEALTH_TIMEOUT_S)
        except httpx.ConnectError:
            # [wave-93.3 D2] deploy-window fallback — listener absent, not
            # wedged. The legacy URL is exactly the pre-D2 expression, so
            # the fallback call is byte-identical to today's primary.
            resp = httpx.get(
                f"{BROWSER_SERVICE_URL}/health", timeout=HEALTH_TIMEOUT_S
            )
        if resp.status_code != 200:
            return _health_poll_failure(f"http={resp.status_code}")
        try:
            body = resp.json() or {}
        except ValueError:
            return _health_poll_failure("non-json body")
        status = body.get("status")
        if status == "ok":
            return True
        if HEALTH_STRICT:
            return _health_poll_failure(f"status={status} (strict)")
        if status == "degraded" and body.get("browsable") is True:
            return True
        return _health_poll_failure(
            f"status={status} browsable={body.get('browsable')}"
        )
    except Exception as exc:  # transport — the reason class IS the evidence
        return _health_poll_failure(f"{type(exc).__name__}: {exc}")


def browser_service_strict_ok() -> bool:
    """Literal-"ok" gate — the conservative consumers keep wave-16 semantics.

    The beat park-RESUMER uses this: resuming parked jobs into a merely
    browsable gateway re-runs full scrapes against a service that may still
    be sick; a few extra parked minutes cost idle slots, a resumed-into-death
    run burns the site's quota. Deliberately unchanged by T33-2.

    [wave-93.3 D2] Fast lane + the same refused-only legacy fallback as
    ``browser_service_healthy`` — the resumer may resume a job moments
    after a deploy, so it needs the same deploy-window tolerance.
    """
    try:
        try:
            resp = httpx.get(_health_url(), timeout=HEALTH_TIMEOUT_S)
        except httpx.ConnectError:
            resp = httpx.get(
                f"{BROWSER_SERVICE_URL}/health", timeout=HEALTH_TIMEOUT_S
            )
        if resp.status_code != 200:
            return _health_poll_failure(f"http={resp.status_code} (strict)")
        try:
            body = resp.json() or {}
        except ValueError:
            return _health_poll_failure("non-json body (strict)")
        if body.get("status") == "ok":
            return True
        return _health_poll_failure(f"status={body.get('status')} (strict)")
    except Exception as exc:
        return _health_poll_failure(f"{type(exc).__name__}: {exc}")


# [wave-33 E1] tester-skip counter — WEBAPP-side by design: the skips happen
# HERE (pre-flight park before an expensive phase), so a counter inside
# browser-service would silently read zero. Lifetime count in RAW Redis via
# ``scraper.redis_store`` — visible from every worker AND the django
# container that renders the /health gauge. [wave-68-bonus fix] This rode
# Django's per-process LocMem cache from wave-33 to now (no CACHES setting
# exists), so the writer (worker child) and the reader (django container)
# never shared memory and the gauge read 0 forever — the "Redis in prod"
# claim in this comment was false the day it shipped.
TESTER_SKIP_CACHE_KEY = "wave33:browser_tester_skips"


def record_browser_tester_skip(reason: str = "") -> int:
    """Count one tester skip. Never raises; returns the new total (0 on any
    backend failure — telemetry must not break the park path)."""
    try:
        from scraper.redis_store import get_shared

        return get_shared().incr(TESTER_SKIP_CACHE_KEY)
    except Exception:
        return 0


def browser_tester_skips_total() -> int:
    try:
        from scraper.redis_store import get_shared

        return int(get_shared().get(TESTER_SKIP_CACHE_KEY) or 0)
    except Exception:
        return 0


def wait_for_browser_service(
    max_wait_s: float | None = None, poll_s: float = PREFLIGHT_POLL_S
) -> bool:
    """Bounded pre-flight: poll /health until healthy or the window closes.

    Used before the expensive phases (code_tester runs, execution). A short
    transient blip self-heals inside the window and the phase proceeds
    untouched; a real outage returns False so the caller can park the job
    instead of feeding a dead gateway a full run.
    """
    deadline = time.monotonic() + max(0.0, float(
        PREFLIGHT_MAX_WAIT_S if max_wait_s is None else max_wait_s
    ))
    while True:
        if browser_service_healthy():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


def park_job_for_browser_service(job_id: int, reason: str) -> bool:
    """Park a job on STATUS_BROWSER_UNAVAILABLE with the outage detail.

    Mirrors the captcha/akamai park (check_accessibility) but NON-terminal:
    completed_at is left unset and the beat resumer re-dispatches the row
    (check_tracker's skip flags make that re-run resume from the right phase)
    once browser_service /health recovers. Never raises — a park that fails
    falls back to the job's normal failure handling.
    """
    try:
        from django.db.models import Value
        from django.db.models.functions import Coalesce
        from scraper.models import _TERMINAL_JOB_STATUSES, ScrapeJob

        # [wave-37 W37-3b] Stamp the park-episode start; the beat resumer adds
        # the finished episode to parked_seconds when it flips the row. A row
        # parked while ALREADY parked keeps its original episode start.
        # [wave-93.1 R-N1 follow-up] NEVER re-park a TERMINAL row: a pk-only
        # update flipped finalized rows into a park status (the feeder into
        # the W93.1-5 latch — park, promote pending, stale completed_at
        # forever). Terminal rows keep their honest final state.
        updated = (
            ScrapeJob.objects.filter(pk=job_id)
            .exclude(status__in=_TERMINAL_JOB_STATUSES)
            .update(
                status=ScrapeJob.STATUS_BROWSER_UNAVAILABLE,
                error_message=str(reason)[:2000],
                last_parked_at=Coalesce("last_parked_at", Value(float(time.time()))),
            )
        )
        if updated:
            logger.warning(
                "park_job_for_browser_service: job %s parked (browser_service "
                "unavailable): %s", job_id, str(reason)[:200],
            )
        return bool(updated)
    except Exception as exc:
        logger.error(
            "park_job_for_browser_service(job=%s) failed: %s", job_id, exc
        )
        return False
