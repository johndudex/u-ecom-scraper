"""Page probe tool — delegates to browser_service.

Provides ``probe_page`` — a single tool that sends an HTTP POST to the
browser_service ``/probe`` endpoint.  The service handles the full
escalation chain (HTTP -> Playwright -> UC Chrome) internally, so this
module is now a thin HTTP client with result formatting.

The probe cache remembers which escalation method worked for a domain
(e.g., ``playwright_datacenter``) so subsequent probes can skip straight
to that method instead of re-running the full chain. The cache does NOT
store page data — every probe fetches fresh content.
"""

import logging
import os
import time
from datetime import timedelta
from urllib.parse import urlparse

import httpx
from langchain_core.tools import tool

from src.uc_relay import uc_transport_enabled

from .browser_http import throttle_retry_after

logger = logging.getLogger(__name__)

BROWSER_SERVICE_URL = os.environ.get(
    "BROWSER_SERVICE_URL", "http://browser_service:8001"
)
PROBE_TIMEOUT = int(os.environ.get("PROBE_TIMEOUT", "180"))
CACHE_EXPIRY_HOURS = 4

# The ladder: cheapest → strongest, HTTP-flavoured families first. T3.2 added
# the fingerprint_* (curl_cffi TLS-impersonation, HTTP-flavoured — sub-5s, no
# browser launch) and cloak_* (stealth browser) rungs to browser_service's
# /probe-single, but THIS list — the only thing deciding which rungs a job's
# accessibility gate actually sends — was never extended (prod 2026-09-02:
# funko.com returned a real 200 page in 2.1s on fingerprint_chrome_none while
# its job died captcha_blocked, because the gate had declared every method
# blocked without ever sending a fingerprint or cloak rung). The uc_chrome_*
# rungs are gone: they are deprecated aliases for cloak_* server-side, and the
# honest name is now sent directly. All HTTP rungs precede all browser rungs —
# a site passable without a browser must not pay for 30-90s browser launches
# before a single cheap rung is tried. [wave-91] uc_residential joins LAST
# (politeness: a PX-class SeleniumBase UC launch only after every cheaper
# identity failed). It is NOT a restore of the removed uc_chrome_* rungs: new
# name, new auth mechanism (the src/uc_relay.py local auth relay — every
# in-browser auth path is dead on Chrome 158), new position. Server-side the
# rung is tier-guarded (residential creds) and kill-switched via
# SCRAPER_UC_TRANSPORT; the django-side _walk filter below keeps a
# kill-switched rollback ladder-identical.
ESCALATION_STEPS = [
    # HTTP-flavoured (curl_cffi fingerprint = browser TLS, no JS)
    ("direct_http", "none"),
    ("fingerprint_chrome_none", "none"),
    ("fingerprint_safari184_none", "none"),
    ("direct_http_datacenter", "datacenter"),
    ("fingerprint_chrome_datacenter", "datacenter"),
    ("fingerprint_safari184_datacenter", "datacenter"),
    ("direct_http_residential", "residential"),
    ("fingerprint_chrome_residential", "residential"),
    ("fingerprint_safari184_residential", "residential"),
    # Browser-flavoured: vanilla playwright, then stealth cloak, per tier
    ("playwright_none", "none"),
    ("cloak_none", "none"),
    ("playwright_datacenter", "datacenter"),
    ("cloak_datacenter", "datacenter"),
    ("playwright_residential", "residential"),
    ("cloak_residential", "residential"),
    ("uc_residential", "residential"),
]

HTTP_METHODS = {"direct_http", "direct_http_datacenter", "direct_http_residential"}
# T3.2 naming reconcile: browser_service's probe ladder now also emits
# ``fingerprint_{chrome|safari184}_{tier}`` (curl_cffi TLS-impersonation,
# HTTP-flavoured — NOT a browser step) and ``cloak_{tier}`` stealth-browser
# steps. Classify by prefix so the http/browser split (which drives the
# "find a second working method of the OTHER type" pass) stays correct.
_HTTP_METHOD_PREFIXES = ("direct_http", "fingerprint_")


def _is_http_method(name: str) -> bool:
    """[wave-19 T0.3] Prefix-derived HTTP classification.

    ``HTTP_METHODS`` above predates the fingerprint_* rungs, so consulting it
    mislabeled a fingerprint win as a browser win (needs_browser=True →
    force-upgrades discovery to the S4 browser rung). HTTP-flavoured = any
    direct_http* or fingerprint_* rung; everything else is a browser step.
    """
    name = str(name or "").strip()
    return bool(name) and name.startswith(_HTTP_METHOD_PREFIXES)


def fingerprint_profile(method_name: str) -> str:
    """[wave-19 T0.4] The curl_cffi impersonation profile a fingerprint rung
    used, parsed from the rung name (``fingerprint_chrome_none`` →
    ``"chrome"``). Empty string for non-fingerprint methods — Tier-2's
    fingerprint reroute keys on this, and the probe rung is the only place
    the profile is ever recorded.
    """
    parts = str(method_name or "").strip().split("_")
    if len(parts) >= 3 and parts[0] == "fingerprint":
        return parts[1]
    return ""


BROWSER_METHODS = {
    "playwright_none",
    "playwright_datacenter",
    "playwright_residential",
    "uc_chrome_none",
    "uc_chrome_datacenter",
    "uc_chrome_residential",
    "cloak_none",
    "cloak_datacenter",
    "cloak_residential",
    # [wave-91] the new uc rung. The legacy uc_chrome_* entries stay — old
    # ProbeCache rows must keep classifying as browser steps until they age
    # out of the 4h TTL.
    "uc_residential",
}


def _get_domain(url: str) -> str:
    try:
        parsed = urlparse(url)
        return parsed.hostname or url
    except Exception:
        return url


def _get_cached_method(domain: str) -> dict | None:
    try:
        from django.utils import timezone
        from scraper.models import ProbeCache

        entry = ProbeCache.objects.filter(domain=domain).first()
        if not entry:
            return None
        if timezone.now() > entry.cached_at + timedelta(hours=CACHE_EXPIRY_HOURS):
            entry.delete()
            return None
        if entry.captcha_detected:
            logger.info(
                "probe_page: cache HIT but captcha_detected=True for %s, ignoring",
                domain,
            )
            return None
        if not entry.method:
            logger.info(
                "probe_page: cache HIT but method is empty for %s — "
                "ignoring (all-fail/akamai-only row)",
                domain,
            )
            return None
        entry.save(update_fields=["last_used_at"])
        logger.info(
            "probe_page: cache HIT for %s (method=%s, akamai=%s, cached %s)",
            domain,
            entry.method,
            entry.needs_akamai_bypass,
            entry.cached_at.isoformat(),
        )
        return {
            "method": entry.method,
            "needs_akamai_bypass": entry.needs_akamai_bypass,
        }
    except Exception as e:
        logger.debug("probe_page: cache check failed: %s", e)
        return None


def _save_probe_cache(domain: str, data: dict):
    if not data.get("success"):
        return
    try:
        from scraper.models import ProbeCache

        ProbeCache.objects.update_or_create(
            domain=domain,
            defaults={
                "method": data.get("method", "unknown"),
                "needs_akamai_bypass": data.get("needs_akamai_bypass", False),
            },
        )
        logger.info("probe_page: cached method for %s: %s", domain, data.get("method"))
    except Exception as e:
        logger.debug("probe_page: cache save failed: %s", e)


def _get_browser_service_url() -> str:
    try:
        from django.conf import settings

        url = getattr(settings, "BROWSER_SERVICE_URL", "")
        if url:
            return url
    except Exception:
        pass
    return BROWSER_SERVICE_URL


def _format_probe_result(data: dict) -> str:
    from src.page_analysis import (
        format_probe_result,
    )

    url = data.get("_request_url", "")
    method = data.get("method", "unknown")
    proxy_tier = data.get("proxy_tier", "none")
    status_code = data.get("status_code", 0)
    title = data.get("title", "")
    body_length = data.get("body_length", 0)
    needs_browser = data.get("needs_browser", True)
    blocked = data.get("blocked", False)
    jsonld = data.get("jsonld", [])
    meta = data.get("meta", {})
    selector_results_raw = data.get("selector_results", {})

    if isinstance(selector_results_raw, dict):
        lines = []
        for sel_name, sel_data in selector_results_raw.items():
            if isinstance(sel_data, dict):
                if sel_data.get("found"):
                    lines.append(
                        f'  {sel_name}: "{sel_data.get("text", "")}" '
                        f"[count: {sel_data.get('count', 0)}]"
                    )
                else:
                    lines.append(f"  {sel_name}: NOT FOUND")
            else:
                lines.append(f"  {sel_name}: {sel_data}")
        selector_results = "\n".join(lines) if lines else str(selector_results_raw)
    else:
        selector_results = str(selector_results_raw)

    return format_probe_result(
        url=url,
        method=method,
        proxy_tier=proxy_tier,
        status_code=status_code,
        title=title,
        body_length=body_length,
        js_needed=needs_browser,
        blocked=blocked,
        jsonld_blocks=jsonld,
        meta_tags=meta,
        selector_results=selector_results,
        error=data.get("error", ""),
    )


def _verify_captcha_free(data: dict) -> dict:
    """Use an LLM to check whether a probe's page content is a captcha page.

    Only called on successful probe results (HTTP 200 with body content).
    Returns a dict with captcha detection results.
    """
    if not data.get("success"):
        return {
            "captcha_detected": False,
            "captcha_type": "",
            "confidence": 0.0,
            "reasoning": "",
        }

    title = data.get("title", "")
    body_length = data.get("body_length", 0)

    if body_length < 500:
        return {
            "captcha_detected": False,
            "captcha_type": "",
            "confidence": 0.0,
            "reasoning": "Page too short for captcha check",
        }

    body_text = data.get("body_text", "")
    if body_text:
        body_text = body_text[:1500]

    if not body_text:
        selector_results = data.get("selector_results", {})
        if isinstance(selector_results, dict):
            for sel_name, sel_data in selector_results.items():
                if isinstance(sel_data, dict) and sel_data.get("found"):
                    body_text += f"{sel_data.get('text', '')} "
    if not body_text.strip():
        body_text = title

    try:
        from langchain_core.messages import HumanMessage

        from ..llm import get_small_llm

        llm = get_small_llm(temperature=0.0)

        prompt = (
            "You are a captcha/bot-detection page classifier for an ecommerce scraper. "
            "Analyze the page content below and determine if this is a REAL ecommerce "
            "product page or a CAPTCHA / bot-detection / verification challenge page.\n\n"
            "Respond with ONLY a JSON object (no markdown, no backticks):\n"
            '{"captcha_detected": true/false, "captcha_type": "slider|turnstile|recaptcha|akamai_challenge|cloudflare_challenge|manual_verification|none", '
            '"confidence": 0.0-1.0, "reasoning": "brief explanation"}\n\n'
            f"URL: {data.get('_request_url', '')}\n"
            f"Page title: {title}\n"
            f"Body length: {body_length} chars\n"
            f"Body text: {body_text[:1500]}\n"
            f"Blocked flag: {data.get('blocked', False)}"
        )

        response = llm.invoke([HumanMessage(content=prompt)])
        text = response.content.strip()

        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

        import json as _json

        result = _json.loads(text)
        logger.info(
            "probe_page: LLM captcha check — detected=%s, type=%s, confidence=%.1f",
            result.get("captcha_detected"),
            result.get("captcha_type"),
            result.get("confidence", 0),
        )
        return result

    except Exception as exc:
        logger.warning("probe_page: LLM captcha check failed: %s", exc)
        return {
            "captcha_detected": False,
            "captcha_type": "",
            "confidence": 0.0,
            "reasoning": f"LLM check failed: {exc}",
        }


def _classify_method(step_name: str) -> str:
    """Classify an escalation step as 'http' or 'browser'."""
    if "akamai" in step_name:
        return "browser"
    if step_name in HTTP_METHODS or str(step_name).startswith(_HTTP_METHOD_PREFIXES):
        return "http"
    return "browser"


# [wave-93] the uc rung's /probe-single payload wall. The uc rung pays a full
# SeleniumBase launch PER sustain fetch (~19s measured), so at the HTTP rungs'
# 90s wall the wave-92 sustain loop enters and then dies MID-LOOP around
# fetch 3-4 with sustained_fail_reason="budget" — producing NO evidence and
# silently disabling uc_residential for exactly the PX-class sites that need
# it. Read at CALL time (Railway env flip, no redeploy); consumed by BOTH
# _try_single_step (the ladder walk) and probe_single_rung (the reverify
# floor). ``SCRAPER_PROBE_UC_STEP_TIMEOUT_S=90`` restores today's walls
# exactly on both surfaces.
UC_STEP_TIMEOUT_ENV = "SCRAPER_PROBE_UC_STEP_TIMEOUT_S"
_UC_STEP_TIMEOUT_DEFAULT_S = 300


def _uc_step_timeout_s() -> int:
    """The uc rung's payload timeout in seconds (default 300, the server's
    ``ProbeRequest.timeout`` ceiling). Tolerant read: unset/empty/malformed/
    non-positive values fall back to the default — only an explicit positive
    integer (e.g. ``90``) changes it."""
    try:
        val = int(os.environ.get(UC_STEP_TIMEOUT_ENV, "") or _UC_STEP_TIMEOUT_DEFAULT_S)
    except (TypeError, ValueError):
        return _UC_STEP_TIMEOUT_DEFAULT_S
    return val if val > 0 else _UC_STEP_TIMEOUT_DEFAULT_S


def probe_single_rung(
    url: str, method: str, job_id: int = 0, timeout_s: int = 90
) -> dict:
    """[wave-67 S1] Bounded single-rung transport re-verification.

    ONE ``/probe-single`` call with ONE named rung (e.g.
    ``fingerprint_chrome_residential``) — the cheap pre-window check that a
    strategy pick's presupposed transport still works. NEVER raises: a
    transport error comes back as ``{"success": False, "transport_error":
    ...}`` so the caller can tell "the site blocked us" (a block signature)
    from "the probe itself failed" (advisory — keep the pick).

    [wave-93] uc rungs (``uc_`` and NOT the deprecated ``uc_chrome_`` aliases
    — the same gate as the reverify mapping) get a FLOOR from
    ``SCRAPER_PROBE_UC_STEP_TIMEOUT_S`` (default 300): the only production
    caller (graph.py's reverify) passes NO ``timeout_s``, so a cap idea was a
    no-op — the floor fires INSIDE on the method name. The raised floor
    carries a +40 client margin (server deadline = payload + 30);
    ``SCRAPER_PROBE_UC_STEP_TIMEOUT_S=90`` restores today's walls exactly.
    Non-uc rungs are byte-identical (``min(timeout_s, 120)`` / ``+10``).
    """
    service_url = _get_browser_service_url()
    try:
        from src.geo import detect_country as _detect_country

        country = _detect_country(url)
    except Exception:
        country = ""
    try:
        _name = str(method or "")
        if _name.startswith("uc_") and not _name.startswith("uc_chrome_"):
            floored_timeout = max(int(timeout_s), _uc_step_timeout_s())
            payload_timeout = min(floored_timeout, 300)
            client_timeout = int(floored_timeout) + (
                40 if floored_timeout > int(timeout_s) else 10
            )
        else:
            payload_timeout = min(int(timeout_s), 120)
            client_timeout = int(timeout_s) + 10
        resp = httpx.post(
            f"{service_url}/probe-single",
            json={
                "url": url,
                "method": method,
                "timeout": payload_timeout,
                "country": country,
            },
            timeout=client_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        data["_request_url"] = url
        data["method"] = method
        return data
    except Exception as exc:
        logger.warning(
            "probe_single_rung: %s probe of %s failed: %s", method, url[:80], exc
        )
        return {
            "success": False,
            "transport_error": str(exc)[:500],
            "method": method,
            "_request_url": url,
        }


def _ladder_restart_enabled() -> bool:
    """[wave-71 W3] Cached-rung ladder restart — DEFAULT-ON.

    The idiom asymmetry with the route_after_testing leniency gates (which
    are default-OFF allow-sets) is deliberate: this recovers measurements
    the ProbeCache SUPPRESSED (a failed cached rung used to leave the
    skipped cheap prefix unmeasured → ALL-FAIL for a site a 2-second HTTP
    GET would pass), it does not relax any gate.
    """
    import os

    return str(os.environ.get("SCRAPER_PROBE_LADDER_RESTART", "1")).strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


# ── [wave-96 B3] infra fail-fast in the ladder ────────────────────────────
# The Dec-2026 wedge: browser_service wedged and every /probe-single POST
# answered 504 (executor deadline) or transport-refused — but the ladder kept
# walking all 16 rungs × 2 passes ≈ 50 min per job into a dead service. At
# INFRA_ABORT_N consecutive infra-class rung failures the walk aborts early
# (4 × ~120-190s client deadlines ≈ 8-13 min vs the ~50 min full burn) with
# the honest outage verdict (wave-96 B4). ``SCRAPER_PROBE_INFRA_ABORT_N=0``
# disables the abort (legacy full walk). Read at call time so the kill switch
# flips without a redeploy.
INFRA_ABORT_ENV = "SCRAPER_PROBE_INFRA_ABORT_N"
INFRA_ABORT_DEFAULT = 4


class _InfraAbort(Exception):
    """Internal: raised at INFRA_ABORT_N consecutive infra-class rung
    failures; the ladder wrapper (_walk) catches it and jumps to the all-fail
    tail with the outage-shaped census (wave-96 B4). Never escapes
    run_probe_with_captcha_check."""


def _infra_abort_n() -> int:
    """Consecutive-infra-abort threshold: env ``SCRAPER_PROBE_INFRA_ABORT_N``
    (default 4; 0 = disabled = legacy walk). Tolerant read at call time:
    unset/empty/malformed → default, negative → 0 (same off-shape)."""
    raw = (os.environ.get(INFRA_ABORT_ENV) or "").strip()
    if not raw:
        return INFRA_ABORT_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return INFRA_ABORT_DEFAULT
    return value if value >= 0 else 0


def _is_infra_exception(exc: BaseException) -> bool:
    """[wave-96 B3] The 504-shaped class: the SERVICE failed, not the site.

    Infra-class = ``httpx.HTTPStatusError`` with response status >= 500 (the
    /probe-single executor-deadline 504) or a transport-level failure
    (ConnectError / ReadTimeout / PoolTimeout / generic timeout). A 4xx from
    a real edge (e.g. a relayed 403) and everything else is site-class —
    site-class outcomes reset the consecutive-infra streak instead."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = getattr(exc, "response", None)
        try:
            return int(response.status_code) >= 500
        except (AttributeError, TypeError, ValueError):
            return False
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _rung_exc_status(exc: BaseException) -> str:
    """[wave-93.3 D3] The status-or-class token for a rung exception.

    The status code IS the diagnosis (wave-55 H1) — so for an HTTP-status
    failure the code comes back as a string ("504"); for transport failures
    (no code exists) the CLASS name ("connect_error"/"read_timeout"/
    "timeout") and for anything else "unknown". Single-sourced: the SessionLog
    row builder (_rung_exc_lines) and the listing probe's additive attempts
    "status" key both read this.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        response = getattr(exc, "response", None)
        try:
            return str(int(response.status_code))
        except (AttributeError, TypeError, ValueError):
            return "unknown"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    return "unknown"


def _rung_exc_lines(
    step_label: str,
    exc: BaseException,
    post_url: str,
    target_url: str,
    header: str | None = None,
) -> str:
    """[wave-93.3 D3] A failed rung's SessionLog row — status at the FRONT,
    full URLs, cut in prose:

        {header} http={status_or_class}
        service: {post_url}
        target: {target_url}
        detail: {str(exc)[:400]}

    Pure (no I/O). The caller's log wrapper owns the row prefix: ``[PROBE] ``
    via _log_probe_step, ``[LISTING-PROBE] `` via the listing probe's _log —
    so position 0 keeps whichever token the watchdog (tasks.py startswith
    exclusion) and consumers pin, multi-line rows included. The httpx
    exception string is demoted to the detail tail: the 400-char cut lands
    in prose there, never mid-URL or mid-status. ``header`` overrides the
    default ``{step_label} ERROR`` first-line label (the Akamai-bypass
    failure row passes "… Akamai bypass failed"); the status is still
    appended here so it stays single-sourced. Output goes to SessionLog rows
    ONLY — never into rung_outcomes or the returned error field (the census
    stays ``{step} error``/``{step} http={sc}`` prose-free).
    """
    status_or_class = _rung_exc_status(exc)
    if header is None:
        header = f"{step_label} ERROR"
    return (
        f"{header} http={status_or_class}\n"
        f"service: {post_url}\n"
        f"target: {target_url}\n"
        f"detail: {str(exc)[:400]}"
    )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-93.3 D1] async rung submit+poll + bounded gateway retry (worker side)
# ═══════════════════════════════════════════════════════════════════════════
# The Dec-2026 gateway cut: an idle browser_service gateway killed any single
# HTTP request that outlived ~60s — every 90s/300s probe rung's POST died
# with a 504 BEFORE the probe finished, and the ladder read the cut as a rung
# failure. Two worker-side repairs, both behind call-time envs (flip without
# a redeploy; both default-OFF = byte-identical legacy):
#
# - bounded gateway retry (``SCRAPER_PROBE_GW_RETRY_N``): a sync POST cut by
#   502/504 (pre-payload) is retried N times INSIDE the same client deadline
#   — the rung verdict still lands when the probe is shorter than the wall;
#   uc (300s payload) is excluded (its cut is expected, a retry cannot save
#   it) and ``httpx.TimeoutException`` is NEVER retried (a client-deadline
#   cut is a real measurement of the wall);
# - async lane (``SCRAPER_PROBE_ASYNC``): eligible rungs (payload timeout
#   >= ``SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S``, default 55) submit
#   ``POST /probe-single/async`` (committed 202 + poll_id) and poll
#   ``GET /probe-single/poll/{id}`` — short requests, nothing long-lived for
#   the gateway to cut. Terminal poll responses REPLAY the original status
#   code (B1), so ``raise_for_status() + json()`` — and therefore the
#   downstream infra/site classification — is byte-identical to the sync
#   path. Submit 404/501 latches the process to the legacy sync path
#   (nothing was launched server-side on those statuses — safe); 429
#   re-raises AS-IS so the outer 429-park precedence wins unchanged;
#   transport/timeout on the submit NEVER re-POSTs (double-launch guard —
#   the server TTL reaper cleans orphans).
#
# All rung-side census/infra accounting stays in _try_single_step's untouched
# outer code: these helpers raise exactly like the inline
# post/raise_for_status/json they replaced and append NOTHING to
# methods_tried/rung_outcomes — one census line, one methods_tried entry,
# ONE infra bump per rung regardless of retries or polls (R13 #15).

PROBE_ASYNC_ENV = "SCRAPER_PROBE_ASYNC"
_ASYNC_ON_VOCAB = {"1", "true", "yes", "on"}
PROBE_ASYNC_MIN_TIMEOUT_ENV = "SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S"
_ASYNC_MIN_TIMEOUT_DEFAULT_S = 55.0
PROBE_ASYNC_POLL_INTERVAL_ENV = "SCRAPER_PROBE_ASYNC_POLL_INTERVAL_S"
_ASYNC_POLL_INTERVAL_DEFAULT_S = 3.0
PROBE_ASYNC_POLL_TOLERANCE_ENV = "SCRAPER_PROBE_ASYNC_POLL_TOLERANCE"
_ASYNC_POLL_TOLERANCE_DEFAULT = 3
PROBE_GW_RETRY_ENV = "SCRAPER_PROBE_GW_RETRY_N"
_GW_RETRY_DEFAULT = 0
PROBE_GW_RETRY_BACKOFF_ENV = "SCRAPER_PROBE_GW_RETRY_BACKOFF_S"
_GW_RETRY_BACKOFF_DEFAULT_S = 15.0
PROBE_GW_RETRY_MAX_PAYLOAD_ENV = "SCRAPER_PROBE_GW_RETRY_MAX_PAYLOAD_S"
_GW_RETRY_MAX_PAYLOAD_DEFAULT_S = 120.0

# [D1] process-global latch: once the service answers an async submit with
# 404/501 (route absent / async accept off), every later rung in THIS
# process goes straight to the legacy sync POST (per-process until a worker
# restart — harmless; the runbook flip-order hazard is exactly this).
_ASYNC_UNAVAILABLE = False


def _probe_async_enabled() -> bool:
    """``SCRAPER_PROBE_ASYNC`` on-vocabulary read at call time (default
    off = byte-identical legacy walk)."""
    raw = (os.environ.get(PROBE_ASYNC_ENV) or "").strip().lower()
    return raw in _ASYNC_ON_VOCAB


def _async_min_timeout() -> float:
    """The async floor: rungs whose payload timeout reaches it submit to the
    async lane (default 55 — at defaults BOTH uc (300) and every 90s rung
    are eligible when the lane is on). Tolerant read at call time:
    unset/empty/malformed/non-positive → default."""
    raw = (os.environ.get(PROBE_ASYNC_MIN_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _ASYNC_MIN_TIMEOUT_DEFAULT_S
    try:
        val = float(raw)
    except ValueError:
        return _ASYNC_MIN_TIMEOUT_DEFAULT_S
    return val if val > 0 else _ASYNC_MIN_TIMEOUT_DEFAULT_S


def _async_poll_interval_s() -> float:
    """Fallback poll interval when the server sends no ``poll_after_s``
    (default 3). Tolerant read at call time; clamped to [1, 10] AT USE in
    the poll loop."""
    raw = (os.environ.get(PROBE_ASYNC_POLL_INTERVAL_ENV) or "").strip()
    if not raw:
        return _ASYNC_POLL_INTERVAL_DEFAULT_S
    try:
        val = float(raw)
    except ValueError:
        return _ASYNC_POLL_INTERVAL_DEFAULT_S
    return val if val > 0 else _ASYNC_POLL_INTERVAL_DEFAULT_S


def _async_poll_tolerance() -> int:
    """Consecutive poll transport errors tolerated before the last one
    raises (default 3). Tolerant read at call time; negative → default."""
    raw = (os.environ.get(PROBE_ASYNC_POLL_TOLERANCE_ENV) or "").strip()
    if not raw:
        return _ASYNC_POLL_TOLERANCE_DEFAULT
    try:
        val = int(raw)
    except ValueError:
        return _ASYNC_POLL_TOLERANCE_DEFAULT
    return val if val >= 0 else _ASYNC_POLL_TOLERANCE_DEFAULT


def _gw_retry_n() -> int:
    """Gateway-cut retry count for the sync rung POST (default 0 = off =
    byte-identical legacy single POST). Tolerant read at call time;
    unset/empty/malformed/non-positive → 0."""
    raw = (os.environ.get(PROBE_GW_RETRY_ENV) or "").strip()
    if not raw:
        return _GW_RETRY_DEFAULT
    try:
        val = int(raw)
    except ValueError:
        return _GW_RETRY_DEFAULT
    return val if val > 0 else 0


def _gw_retry_backoff_s() -> float:
    """Sleep between gateway retries (default 15). Tolerant read at call
    time; capped by the remaining client deadline AT USE."""
    raw = (os.environ.get(PROBE_GW_RETRY_BACKOFF_ENV) or "").strip()
    if not raw:
        return _GW_RETRY_BACKOFF_DEFAULT_S
    try:
        val = float(raw)
    except ValueError:
        return _GW_RETRY_BACKOFF_DEFAULT_S
    return val if val >= 0 else _GW_RETRY_BACKOFF_DEFAULT_S


def _gw_retry_max_payload_s() -> float:
    """Payload-timeout ceiling for retry qualification (default 120 — the
    uc rung's 300s payload is excluded). Tolerant read at call time."""
    raw = (os.environ.get(PROBE_GW_RETRY_MAX_PAYLOAD_ENV) or "").strip()
    if not raw:
        return _GW_RETRY_MAX_PAYLOAD_DEFAULT_S
    try:
        val = float(raw)
    except ValueError:
        return _GW_RETRY_MAX_PAYLOAD_DEFAULT_S
    return val if val > 0 else _GW_RETRY_MAX_PAYLOAD_DEFAULT_S


def _probe_json_or(resp, default):
    """``resp.json()`` or ``default`` — poll/submit bodies are advisory
    except where pinned; a malformed body must not mask the status."""
    try:
        return resp.json()
    except Exception:
        return default


def _probe_poll_wait_s(hint) -> float:
    """The next poll wait: the server's ``poll_after_s`` when it sent one,
    else the env default — clamped to [1, 10] at use."""
    wait = _async_poll_interval_s()
    if hint is not None:
        try:
            h = float(hint)
            if h > 0:
                wait = h
        except (TypeError, ValueError):
            pass
    return min(10.0, max(1.0, wait))


def _probe_rung_sync_retrying(
    probe_payload: dict,
    payload_timeout: float,
    client_timeout: float,
    service_url: str,
    step_name: str,
    log=None,
) -> dict:
    """The legacy sync rung POST with a bounded gateway-cut retry.

    EXACTLY the inline ``httpx.post(url, json=, timeout=)/raise_for_status()
    /json()`` the rung block used before wave-93.3 — same url, same payload,
    same client timeout on the first attempt (with ``GW_RETRY_N=0`` there is
    EXACTLY ONE ``httpx.post`` and zero behavioral difference) — plus up to
    ``SCRAPER_PROBE_GW_RETRY_N`` retries when the SERVICE's gateway cut the
    request pre-payload:

    - ``HTTPStatusError`` with status in (502, 504) AND
      ``payload_timeout <= SCRAPER_PROBE_GW_RETRY_MAX_PAYLOAD_S`` (default
      120 — uc's 300s payload is excluded: its gateway cut is the expected
      shape, a retry cannot save it);
    - pre-response ``TransportError`` (``exc.response is None`` — connect
      refused / reset before any bytes; a mid-body ReadError WITH a response
      object does not retry);
    - NEVER ``httpx.TimeoutException`` — re-raised immediately.

    Backoff = ``SCRAPER_PROBE_GW_RETRY_BACKOFF_S`` capped by the remaining
    client deadline; each retry's own httpx timeout is capped the same way,
    so the overall budget never grows. Raises the LAST exception on
    exhaustion (one infra classification downstream); appends NOTHING to the
    rung census (the outer untouched code does that exactly once per rung).
    """
    post_url = f"{service_url}/probe-single"
    retries = _gw_retry_n()
    deadline = time.monotonic() + client_timeout
    attempt = 0
    while True:
        if attempt == 0:
            # byte-identical legacy first attempt: the full client timeout.
            attempt_timeout = client_timeout
        else:
            remaining = deadline - time.monotonic()
            attempt_timeout = min(client_timeout, remaining)
            if attempt_timeout <= 0:
                raise httpx.ReadTimeout(
                    f"gateway retry budget exhausted for {step_name} "
                    f"({client_timeout}s client deadline)"
                )
        last_exc: BaseException | None = None
        try:
            resp = httpx.post(post_url, json=probe_payload, timeout=attempt_timeout)
            resp.raise_for_status()
            return resp.json()
        except httpx.TimeoutException:
            # a client-deadline cut is a real measurement of the wall —
            # a retry cannot save it (and would burn the whole budget).
            raise
        except httpx.HTTPStatusError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            qualifies = status in (502, 504) and (
                payload_timeout <= _gw_retry_max_payload_s()
            )
            if not qualifies or attempt >= retries:
                raise
            last_exc = exc
        except httpx.TransportError as exc:
            if getattr(exc, "response", None) is not None or attempt >= retries:
                raise
            last_exc = exc
        attempt += 1
        backoff = min(_gw_retry_backoff_s(), max(0.0, deadline - time.monotonic()))
        if log is not None:
            log(
                f"{step_name} gateway {_rung_exc_status(last_exc)} — "
                f"retry {attempt}/{retries} in {backoff:.0f}s"
            )
        time.sleep(backoff)


def _probe_rung_async(
    probe_payload: dict,
    payload_timeout: float,
    client_timeout: float,
    service_url: str,
    step_name: str,
    log=None,
) -> dict:
    """The async-lane rung: submit, then poll until terminal.

    Submit ``POST {service}/probe-single/async`` (timeout 30):
      - 202 → the launch is COMMITTED — poll loop until
        ``start + client_deadline - 15`` (poll GET client timeout 15;
        interval = the server's ``poll_after_s`` clamped to [1, 10]);
      - 404/501 → nothing was launched server-side: latch
        ``_ASYNC_UNAVAILABLE`` (process-global) and take THIS rung (and
        every later one) via the legacy sync POST;
      - 429 → re-raised AS-IS (the outer 429-park precedence wins);
      - transport/timeout → re-raised (infra classify downstream) — NEVER
        re-POSTed (double-launch guard);
      - any other status (400/422/5xx) → raised like the sync path.

    Poll: 202-pending → continue; terminal (any status) →
    ``raise_for_status() + json()`` EXACTLY like sync, so a replayed 504/500
    raises HTTPStatusError and classifies byte-identically (B1); a 404 body
    with ``expired: true`` raises ``httpx.ReadTimeout``; POLL_TOLERANCE
    consecutive poll transport errors raise the last one; the poll deadline
    raises ``httpx.ReadTimeout``. Every raise lands in the outer except —
    ONE infra bump, ONE census line, ONE methods_tried entry per rung.
    """
    global _ASYNC_UNAVAILABLE
    if _ASYNC_UNAVAILABLE:
        return _probe_rung_sync_retrying(
            probe_payload, payload_timeout, client_timeout, service_url, step_name,
            log=log,
        )
    resp = httpx.post(
        f"{service_url}/probe-single/async", json=probe_payload, timeout=30
    )
    if resp.status_code in (404, 501):
        _ASYNC_UNAVAILABLE = True
        return _probe_rung_sync_retrying(
            probe_payload, payload_timeout, client_timeout, service_url, step_name,
            log=log,
        )
    # 429 (park precedence), 400/422 (bad payload), 5xx — raise AS-IS; the
    # outer except classifies exactly like the sync path.
    resp.raise_for_status()
    body = _probe_json_or(resp, {})
    poll_id = body.get("poll_id") if isinstance(body, dict) else None
    if resp.status_code != 202:
        # defensive: a non-202 2xx carry the final verdict body as-is.
        return body
    if not poll_id:
        raise httpx.ReadTimeout("async probe submit returned no poll_id")
    poll_deadline = time.monotonic() + client_timeout - 15
    poll_tolerance = _async_poll_tolerance()
    transport_streak = 0
    interval_hint = None
    while True:
        if time.monotonic() >= poll_deadline:
            raise httpx.ReadTimeout(f"poll deadline {client_timeout}s exceeded")
        time.sleep(_probe_poll_wait_s(interval_hint))
        try:
            poll_resp = httpx.get(
                f"{service_url}/probe-single/poll/{poll_id}", timeout=15
            )
        except httpx.TransportError:
            transport_streak += 1
            if transport_streak >= poll_tolerance:
                raise
            continue
        transport_streak = 0
        if poll_resp.status_code == 202:
            poll_body = _probe_json_or(poll_resp, {})
            if isinstance(poll_body, dict):
                interval_hint = poll_body.get("poll_after_s")
            continue
        if poll_resp.status_code == 404:
            poll_body = _probe_json_or(poll_resp, {})
            if isinstance(poll_body, dict) and poll_body.get("expired"):
                raise httpx.ReadTimeout("async probe entry expired server-side")
        # terminal (any status): EXACTLY the sync post-raise/json flow — a
        # replayed 504/500 raises HTTPStatusError and classifies as infra
        # byte-identically (the B1 contract).
        poll_resp.raise_for_status()
        return poll_resp.json()


def _probe_exchange(
    probe_payload: dict,
    payload_timeout: float,
    client_timeout: float,
    service_url: str,
    step_name: str,
    log=None,
) -> dict:
    """The rung POST, async-first (shared by ladder rungs AND the Akamai
    bypass — both are browser-or-http rungs inside the same walk): a payload
    whose timeout reaches the async floor (``SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S``)
    submits to the async lane and polls when ``SCRAPER_PROBE_ASYNC`` is on;
    everything else — and every rung once the lane has been rejected — takes
    the bounded-retry sync POST. Raises exactly like the inline
    post/raise_for_status/json this replaced (HTTPStatusError for non-2xx,
    the parsed JSON dict for 2xx)."""
    if _probe_async_enabled() and payload_timeout >= _async_min_timeout():
        return _probe_rung_async(
            probe_payload, payload_timeout, client_timeout, service_url, step_name,
            log=log,
        )
    return _probe_rung_sync_retrying(
        probe_payload, payload_timeout, client_timeout, service_url, step_name,
        log=log,
    )


# ═══════════════════════════════════════════════════════════════════════════
# [wave-73 fix-5] The admission-probe handoff (Row 92b)
# ═══════════════════════════════════════════════════════════════════════════
# The admission gate (`scraper.tasks._admission_gate`) walks the FULL probe
# ladder at submission, then discards the result when it does not convict —
# and check_accessibility re-walks the identical ladder seconds later, same
# process (the gate sits at the top of run_scrape_task, the graph runs in the
# same task). This stash hands the walked ladder over: one entry per URL,
# owner-checked (job id), consume-once, TTL-guarded. A miss (different worker
# process, expiry, mismatch) degrades to exactly today's re-probe.

_ADMISSION_HANDOFF_TTL_S = 900
_ADMISSION_HANDOFF_MAX_ENTRIES = 64
_ADMISSION_HANDOFF: dict[str, tuple[float, int, dict]] = {}


def _handoff_key(url: str) -> str:
    return (url or "").strip().rstrip("/")


def stash_admission_probe(url: str, job_id: int, probe: dict) -> None:
    """Keep the admission gate's full-ladder result for check_accessibility.

    Never raises; empty/foreign payloads are ignored; the oldest entries
    evict first when the table caps out."""
    try:
        key = _handoff_key(url)
        if not key or not isinstance(probe, dict) or not probe:
            return
        if len(_ADMISSION_HANDOFF) >= _ADMISSION_HANDOFF_MAX_ENTRIES:
            now = time.time()
            for k in [k for k, (ts, _, _) in _ADMISSION_HANDOFF.items()
                      if now - ts > _ADMISSION_HANDOFF_TTL_S]:
                _ADMISSION_HANDOFF.pop(k, None)
            while len(_ADMISSION_HANDOFF) >= _ADMISSION_HANDOFF_MAX_ENTRIES:
                _ADMISSION_HANDOFF.pop(next(iter(_ADMISSION_HANDOFF)))
        _ADMISSION_HANDOFF[key] = (time.time(), int(job_id or 0), probe)
    except Exception:
        pass


def take_admission_probe(
    url: str, job_id: int, max_age_s: int = _ADMISSION_HANDOFF_TTL_S
) -> dict | None:
    """Consume the stashed admission ladder for this (url, job). A job-id
    mismatch keeps the stash for the rightful consumer; anything expired is
    dropped. ``None`` = no handoff — the caller re-probes exactly as today."""
    try:
        key = _handoff_key(url)
        item = _ADMISSION_HANDOFF.get(key)
        if not item:
            return None
        ts, owner, probe = item
        if owner != int(job_id or 0):
            return None
        _ADMISSION_HANDOFF.pop(key, None)
        if (time.time() - ts) > max_age_s:
            return None
        return probe
    except Exception:
        return None


def run_probe_with_captcha_check(
    url: str, render_js: bool = True, job_id: int = 0, max_steps: int | None = None
) -> dict:
    """Run probe with automatic LLM captcha verification and escalation.

    Tries each escalation step. After the first captcha-free success,
    continues testing methods of the OTHER type (http vs browser) to find
    a second working method.  This gives downstream agents both an HTTP
    and a browser access option.

    Writes SessionLog entries for each escalation step so the watchdog
    sees activity and the user can see which tiers were tried.

    ``max_steps`` caps the number of probe attempts (default None = full
    ladder). No production caller passes it today — the graph and celery
    tasks (check_accessibility) always walk the full ladder uncapped, and
    the intake/partner check-site flows are pure DB lookups that never
    reach this walk — the cap stays available for bounded walks (tests,
    tooling).

    Returns a dict with:
      - method_that_worked: first successful method (backward compat)
      - http_method: cheapest HTTP method that worked (or None)
      - browser_method: cheapest browser method that worked (or None)
      - captcha_detected=True only when a rung actually returned a captcha
        page (captcha_hits counts them); a ladder that failed every rung
        with no captcha evidence returns probe_failed=True instead.
    """
    service_url = _get_browser_service_url()
    domain = _get_domain(url)

    from src.geo import detect_country as _detect_country

    country = _detect_country(url)

    # [wave-93.1 W93.1-3] Flip-aware probe walk, evaluated ONCE here (cheap:
    # the helper is exception-safe and returns None fast on the kill switch /
    # no rows / a DB-guarded test env — every hostile outcome degrades to
    # ``False`` so a non-flip-eligible walk is byte-identical to today).
    # Consumed at the walk-end gate below: when this domain has a measured
    # crawl-block record (>= MIN_BLOCK_JOBS failed jobs, zero completions),
    # a walk that stopped at a fingerprint/plain sustained win must still
    # spend the uc rung — a fingerprint identity is exactly the lie the
    # writer layer weaponizes on yeti-class domains (job 2425: probed
    # SUCCEEDED, extracted 0/156).
    try:
        from ..site_history import site_history_flip_signal

        flip_eligible = site_history_flip_signal({"url": url}) is not None
    except Exception:
        flip_eligible = False

    cached = _get_cached_method(domain)
    skip_to = 0
    if cached and not cached.get("captcha_detected", False):
        skip_to = 0
        for i, (step_name, _) in enumerate(ESCALATION_STEPS):
            if step_name == cached["method"]:
                skip_to = i
                break

    methods_tried = []
    captcha_info = None
    method_1: dict | None = None
    http_method: str | None = None
    browser_method: str | None = None
    akamai_count = 0
    # [wave-55 H1] rungs that actually returned a captcha page — the honest
    # census the all-fail tail reports instead of assuming every rung was one.
    captcha_count = 0
    # [wave-55 H1] per-rung census ("direct_http http=403") so an all-fail
    # verdict says what the wire returned, not just which rungs were sent.
    rung_outcomes: list[str] = []
    last_status_code = 0
    # [wave-21 T5] set when a rung fails with 404/410 — terminal: no transport
    # fixes a missing page, so the ladder stops instead of burning every
    # remaining rung (and the domain captcha cache stays untouched).
    not_found_status = 0
    # [wave-33 C1a] set when browser-service answered 429 — the ladder parks
    # (no rung escalation) and the tail returns a throttled verdict.
    throttle_wait: float | None = None
    # [wave-96 B3] consecutive infra-class rung failures (504-deadline /
    # transport-refused / timeout — the browser-service-unavailable class).
    # Any non-infra rung outcome (site-class census, captcha, akamai bypass
    # verdict, success) resets it.
    infra_streak = 0
    # [wave-96 B3] set when the walk aborted on the streak — the tail renders
    # the outage verdict regardless of stale site-contact census lines.
    infra_abort = False
    # [wave-93.1 W93.1-3] set when a uc rung was actually POSTed this walk
    # (ladder rung or the flip follow-up) — the follow-up never re-spends it.
    uc_spent = False

    def _log_probe_step(message: str) -> None:
        """Write probe progress as a SessionLog entry so the watchdog
        sees activity and the user can see which tiers were tried."""
        if not job_id:
            return
        try:
            from scraper.models import SessionLog

            from agents.graph import _session_seq_alloc

            with _session_seq_alloc(job_id) as alloc:
                SessionLog.objects.create(
                    job_id=job_id,
                    role=SessionLog.ROLE_SYSTEM,
                    agent="check_accessibility",
                    content=f"[PROBE] {message}",
                    seq=alloc(),
                )
        except Exception:
            pass

    def _handle_success(data: dict, step_name: str) -> dict:
        """Record a successful method and check if we need a second."""
        nonlocal method_1, http_method, browser_method
        data["captcha_verified"] = True
        mtype = _classify_method(step_name)
        if mtype == "http":
            http_method = step_name
        else:
            browser_method = step_name
        if method_1 is None:
            method_1 = data
            _save_probe_cache(domain, data)
        return data

    def _try_single_step(step_name: str, proxy_tier: str) -> dict | None:
        """Try a single escalation step. Returns data on success, None on fail."""
        nonlocal methods_tried, captcha_info, akamai_count, not_found_status
        nonlocal throttle_wait, captcha_count, rung_outcomes, last_status_code
        nonlocal uc_spent, infra_streak

        # [wave-93] step-shaped payload wall: the uc rung (a full browser
        # launch per sustain fetch) sends SCRAPER_PROBE_UC_STEP_TIMEOUT_S
        # (default 300) so the sustain phase fits; every other rung keeps
        # today's min(PROBE_TIMEOUT, 90) byte-identically. The uc client
        # covers the server's own deadline (payload + 30) with headroom;
        # the kill env (=90) restores today's 90/190 walls exactly.
        _is_uc_step = step_name.startswith("uc_") and not step_name.startswith(
            "uc_chrome_"
        )
        if _is_uc_step:
            uc_spent = True
            _step_timeout = _uc_step_timeout_s()
        else:
            _step_timeout = min(PROBE_TIMEOUT, 90)

        probe_payload: dict = {
            "url": url,
            "method": step_name,
            "timeout": _step_timeout,
            "country": country,
        }

        logger.info(
            "probe_page[accessibility]: trying %s for %s",
            step_name,
            url[:100],
        )
        # [wave-93.3 D3] the rung POST url, hoisted so the error row can name
        # the service endpoint it actually dialled (same string, same request).
        _post_url = f"{service_url}/probe-single"
        _log_probe_step(f"Trying {step_name} for {url}")

        # [wave-93.3 D1] the client wall, computed exactly as before: the
        # server deadline is the payload + 30, so the uc client covers it
        # with headroom and every other rung keeps PROBE_TIMEOUT + 10.
        _client_timeout = (
            max(PROBE_TIMEOUT + 10, _step_timeout + 40)
            if _is_uc_step
            else PROBE_TIMEOUT + 10
        )
        try:
            # [wave-93.3 D1] the exchange, async-first: eligible rungs submit
            # to /probe-single/async and poll (no long-lived request for the
            # gateway to cut); everything else takes the bounded-retry sync
            # POST. Both raise exactly like the inline post/raise_for_status/
            # json they replaced — the census/methods_tried/infra accounting
            # below runs ONCE per rung, untouched.
            data = _probe_exchange(
                probe_payload,
                _step_timeout,
                _client_timeout,
                service_url,
                step_name,
                log=_log_probe_step,
            )
            data["_request_url"] = url
            data["proxy_tier"] = proxy_tier
            methods_tried.append(step_name)
            # [wave-55 H1] the per-rung census: what this rung actually
            # returned. A 403 edge denial is a different site-state from a
            # captcha page, and the all-fail tail has to be able to say which.
            _sc = int(data.get("status_code") or 0)
            last_status_code = _sc
            rung_outcomes.append(
                f"{step_name} http={_sc}"
                + (" akamai" if data.get("needs_akamai_bypass") else "")
            )

            if not data.get("success"):
                # [wave-21 T5] 404/410 is TERMINAL — local e2e 335/336: the
                # seed PDP didn't exist and every remaining rung (fingerprint,
                # playwright, cloak, both proxy tiers) burned against a page
                # nothing can ever return, then the tail cached the whole
                # DOMAIN as captcha'd.
                if _sc in (404, 410):
                    not_found_status = _sc
                    logger.info(
                        "probe_page[accessibility]: %s returned HTTP %d — terminal "
                        "not_found for %s",
                        step_name,
                        _sc,
                        url[:80],
                    )
                    _log_probe_step(
                        f"{step_name} returned HTTP {_sc} — page does not exist, "
                        "stopping ladder"
                    )
                    return None
                if data.get("needs_akamai_bypass"):
                    akamai_count += 1
                    logger.info(
                        "probe_page[accessibility]: %s returned Akamai, trying bypass for %s",
                        step_name,
                        url[:80],
                    )
                    _log_probe_step(f"{step_name} blocked by Akamai, trying bypass...")
                    # T3.2: /probe-akamai was deleted — the cloak stealth step
                    # IS the bypass now, requested through the same
                    # /probe-single contract as every other ladder rung
                    # (timeout clamped: /probe-single caps timeout at 120).
                    # [wave-15 3.1] Bypass with the DETECTING rung's tier —
                    # this used to hardcode cloak_none, so when a
                    # datacenter/residential rung caught the Akamai block the
                    # bypass ran unproxied (different Bright Data peer, often
                    # still blocked) and the cache recorded the WRONG identity
                    # as the method that worked.
                    _bypass_method = f"cloak_{proxy_tier}"
                    try:
                        # [wave-93.3 D1] the bypass rides the SAME async-first
                        # exchange as the main rung (its payload timeout
                        # min(PROBE_TIMEOUT, 90) reaches the async floor — it
                        # is a browser cloak rung inside the protected walk).
                        # Exception flow below (429-park FIRST, then the infra
                        # classify) is untouched — the exchange raises exactly
                        # like the inline post it replaced.
                        ak_data = _probe_exchange(
                            {
                                "url": url,
                                "method": _bypass_method,
                                "timeout": min(PROBE_TIMEOUT, 90),
                            },
                            min(PROBE_TIMEOUT, 90),
                            PROBE_TIMEOUT + 10,
                            service_url,
                            _bypass_method,
                            log=_log_probe_step,
                        )
                        ak_data["_request_url"] = url
                        ak_data["proxy_tier"] = proxy_tier
                        methods_tried.append(_bypass_method)
                        if not ak_data.get("success"):
                            # [wave-32 B2] A bypass that comes back
                            # success=false is a FAILED rung — it used to
                            # fall through to _handle_success, which accepted
                            # the failing response as the method that worked
                            # and short-circuited the ladder before the
                            # all-failed tail (making the akamai negative
                            # cache write unreachable for exactly the
                            # akamai case it exists for).
                            logger.info(
                                "probe_page[accessibility]: Akamai bypass blocked (success=false) for %s",
                                url[:80],
                            )
                            _log_probe_step(
                                f"{step_name} Akamai bypass BLOCKED "
                                f"http={int(ak_data.get('status_code') or 0)} "
                                "— still no content"
                            )
                            rung_outcomes.append(
                                f"{_bypass_method} http="
                                f"{int(ak_data.get('status_code') or 0)}"
                            )
                            # [wave-96 B3] the bypass POST got a JSON verdict
                            # (site-class — the service answered): reset.
                            infra_streak = 0
                            return None
                        captcha_result = _verify_captcha_free(ak_data)
                        if captcha_result.get("captcha_detected"):
                            captcha_info = captcha_result
                            captcha_count += 1
                            rung_outcomes.append(f"{_bypass_method} captcha")
                            # [wave-96 B3] a measured captcha page — the
                            # service delivered content: reset.
                            infra_streak = 0
                            # [wave-15 3.1] This block (through the
                            # return) used to sit OUTSIDE the if — every
                            # successful bypass was discarded as a
                            # captcha page and the "returned real
                            # content" handler below was dead code, so
                            # the ladder never accepted a bypass win.
                            logger.info(
                                "probe_page[accessibility]: Akamai bypass returned captcha (%s) for %s",
                                captcha_result.get("captcha_type"),
                                url[:80],
                            )
                            _log_probe_step(
                                f"{step_name} Akamai bypass returned captcha: "
                                f"{captcha_result.get('captcha_type')}"
                            )
                            return None
                        logger.info(
                            "probe_page[accessibility]: Akamai bypass returned real content for %s",
                            url[:80],
                        )
                        _log_probe_step(
                            f"{step_name} Akamai bypass SUCCEEDED — real content"
                        )
                        # [wave-96 B3] a bypass WIN — service alive: reset.
                        infra_streak = 0
                        return _handle_success(ak_data, _bypass_method)
                    except Exception as ak_exc:
                        _ak_wait = throttle_retry_after(ak_exc)
                        if _ak_wait is not None:
                            # [wave-33 C1a] busy service during the bypass is
                            # NOT an Akamai verdict — park the ladder.
                            throttle_wait = _ak_wait
                            logger.warning(
                                "probe_page[accessibility]: Akamai bypass throttled (HTTP 429) for %s — parking ladder",
                                url[:80],
                            )
                            _log_probe_step(
                                "browser-service busy (HTTP 429) — parking ladder"
                            )
                            return None
                        logger.warning(
                            "probe_page[accessibility]: Akamai bypass failed for %s: %s",
                            url[:80],
                            ak_exc,
                        )
                        # [wave-93.3 D3] bypass failure row — same status-at-
                        # front shape as the main rung ERROR row.
                        _log_probe_step(
                            _rung_exc_lines(
                                step_name,
                                ak_exc,
                                _post_url,
                                url,
                                header=f"{step_name} Akamai bypass failed",
                            )
                        )
                        rung_outcomes.append(f"{_bypass_method} error")
                        # [wave-96 B3] C7: the bypass POST is a rung too —
                        # its exceptions bump (or reset) the SAME consecutive
                        # infra counter as the main rung POST's. The 429
                        # park above stays first and never bumps.
                        if _is_infra_exception(ak_exc):
                            infra_streak += 1
                            _abort_n = _infra_abort_n()
                            if _abort_n and infra_streak >= _abort_n:
                                raise _InfraAbort(
                                    f"{infra_streak} consecutive infra-class "
                                    f"rung failures (last: {_bypass_method})"
                                ) from ak_exc
                        else:
                            infra_streak = 0
                else:
                    # [wave-96 B3] a plain site-class refusal (edge answered,
                    # no bypass detour pending) — the service is alive; the
                    # streak restarts.
                    infra_streak = 0
                logger.info(
                    "probe_page[accessibility]: %s failed for %s",
                    step_name,
                    url[:80],
                )
                # [wave-55 H1] the status code IS the diagnosis — a bare
                # "FAILED" rung line is how 61 all-fail ladders got read as
                # captcha walls with nobody noticing the 403s on the wire.
                _log_probe_step(f"{step_name} FAILED http={_sc}")
                return None

            captcha_result = _verify_captcha_free(data)
            if captcha_result.get("captcha_detected"):
                captcha_info = captcha_result
                captcha_count += 1
                rung_outcomes.append(f"{step_name} captcha")
                # [wave-96 B3] the rung delivered a page (captcha or not) —
                # the service is alive; the streak restarts. Same for the
                # real-content success below.
                infra_streak = 0
                logger.info(
                    "probe_page[accessibility]: %s returned captcha page (%s) for %s",
                    step_name,
                    captcha_result.get("captcha_type"),
                    url[:80],
                )
                _log_probe_step(
                    f"{step_name} returned captcha: {captcha_result.get('captcha_type')}"
                )
                return None

            logger.info(
                "probe_page[accessibility]: %s returned real content for %s",
                step_name,
                url[:80],
            )
            _log_probe_step(f"{step_name} SUCCEEDED — real content")
            infra_streak = 0
            return _handle_success(data, step_name)

        except _InfraAbort:
            # [wave-96 B3] the bypass except raised the abort — it must reach
            # the ladder wrapper (_walk), not be re-classified as this rung's
            # exception (the bypass try nests inside this main try).
            raise
        except Exception as exc:
            _wait = throttle_retry_after(exc)
            if _wait is not None:
                # [wave-33 C1a] browser-service said 429 — PARK. A saturated
                # service must receive fewer launches, not a faster ladder.
                throttle_wait = _wait
                logger.warning(
                    "probe_page[accessibility]: browser-service busy (HTTP 429) at %s for %s — parking ladder",
                    step_name,
                    url[:80],
                )
                _log_probe_step("browser-service busy (HTTP 429) — parking ladder")
                methods_tried.append(step_name)
                return None
            logger.warning(
                "probe_page[accessibility]: %s error for %s: %s",
                step_name,
                url[:80],
                exc,
            )
            # [wave-93.3 D3] status at the front, full URLs, cut in prose —
            # the old "{str(exc)[:100]}" row cut mid-URL and never named the
            # status code that IS the diagnosis (wave-55 H1).
            _log_probe_step(_rung_exc_lines(step_name, exc, _post_url, url))
            methods_tried.append(step_name)
            rung_outcomes.append(f"{step_name} error")
            # [wave-96 B3] classify the rung exception: a 504-deadline /
            # transport-class failure is the SERVICE being unavailable, not
            # the site refusing — count consecutive infra rungs and abort the
            # walk at SCRAPER_PROBE_INFRA_ABORT_N (0 = disabled). Any other
            # exception class resets the streak. The 429 park above stays
            # first and parks without bumping.
            if _is_infra_exception(exc):
                infra_streak += 1
                _abort_n = _infra_abort_n()
                if _abort_n and infra_streak >= _abort_n:
                    raise _InfraAbort(
                        f"{infra_streak} consecutive infra-class rung "
                        f"failures (last: {step_name})"
                    ) from exc
            else:
                infra_streak = 0
            return None

    # ── Main escalation loop ──────────────────────────────────────────
    phase1 = True  # Looking for first method
    phase2_type = None  # Type to search for in phase 2

    attempts = 0  # actual probe attempts (excludes cache-skip iterations)

    def _walk(start: int, stop: int) -> None:
        """Walk ESCALATION_STEPS[start:stop] with today's rung semantics
        (phase-2 type filter, shared max_steps budget, 404/429 stops)."""
        nonlocal phase1, phase2_type, attempts, infra_abort
        for i in range(start, stop):
            step_name, proxy_tier = ESCALATION_STEPS[i]

            # [wave-91 F5] kill-switch parity: with SCRAPER_UC_TRANSPORT=0 the
            # django-side walk never SENDS the uc rung. Unlike the fingerprint
            # rungs (which run unconditionally django-side), the uc rung
            # launches a full browser — the rollback must be ladder-identical.
            # Skipped BEFORE the attempts budget and the methods_tried census
            # so a switch-off walk is byte-identical to the pre-wave ladder.
            if step_name.startswith("uc_") and not uc_transport_enabled():
                continue

            # In phase 2, skip methods of same type as method_1
            if not phase1 and _classify_method(step_name) == phase2_type:
                continue

            # max_steps caps the number of attempts — used by the intake check-site
            # view to bound latency (the full ESCALATION_STEPS ladder is for the real job's
            # check_accessibility node, which runs in Celery and can be slow).
            if max_steps is not None and attempts >= max_steps:
                logger.info(
                    "probe_page[accessibility]: reached max_steps=%d, stopping escalation for %s",
                    max_steps, url[:80],
                )
                return
            attempts += 1

            try:
                result = _try_single_step(step_name, proxy_tier)
            except _InfraAbort as abort_exc:
                # [wave-96 B3] infra fail-fast: the walk stops HERE —
                # methods_tried/rung_outcomes stop at the abort point and the
                # tail renders the outage verdict (the probe_failed shape,
                # INFRA literal) that graph.py's existing probe_failed branch
                # consumes with zero graph edits. 4 rungs x ~120-190s client
                # deadlines ≈ 8-13 min vs the ~50 min full dead walk.
                infra_abort = True
                logger.warning(
                    "probe_page[accessibility]: infra abort (%s) for %s",
                    abort_exc,
                    url[:80],
                )
                _log_probe_step(
                    f"INFRA ABORT — {abort_exc} (browser service "
                    "unavailable class); stopping the ladder"
                )
                return
            if result is not None:
                if phase1:
                    phase1 = False
                    phase2_type = "browser" if http_method else "http"
                    if http_method and browser_method:
                        return  # Got both from cache skip or Akamai bypass
                else:
                    return  # Found second method
            elif not_found_status:
                # [wave-21 T5] terminal 404/410 — stop walking the ladder.
                return
            if throttle_wait is not None:
                # [wave-33 C1a] parked after a 429 — no rung escalation.
                return

    if skip_to > 0:
        # Pass 0: today's skip-start — the cached rung is the first attempt.
        _walk(skip_to, skip_to + 1)
        # [wave-71 W3] Cached-rung ladder restart: when the cached (usually
        # expensive) rung FAILED, the cache-skipped cheap prefix was never
        # measured — a storm-killed browser rung reported ALL-FAIL for a site
        # a 2-second HTTP GET would pass (Nov-9 prod: residential tier dead,
        # http=0). Measure rungs 0..skip_to-1 (the cached rung is NOT
        # re-tried — it just failed; the attempts budget is shared), then
        # resume today's walk past the cached rung. The negative tails keep
        # their medicine: a 404 in the restart terminates, a 429 parks, and
        # the honest all-fail tail is unchanged.
        if (
            method_1 is None
            and not_found_status == 0
            and throttle_wait is None
            and not infra_abort
            and _ladder_restart_enabled()
        ):
            _cached_rung = ESCALATION_STEPS[skip_to][0]
            logger.warning(
                "probe_page[accessibility]: cached rung %s failed for %s — "
                "restarting the cache-skipped cheap prefix (rungs 0..%d)",
                _cached_rung, url[:80], skip_to - 1,
            )
            _log_probe_step(
                f"Cache-skip restart: cached rung {_cached_rung} failed — "
                f"walking rungs 0..{skip_to - 1}"
            )
            _walk(0, skip_to)
        if (
            method_1 is None
            and not_found_status == 0
            and throttle_wait is None
            and not infra_abort
        ):
            # Cached rung failed (restart ran or was disabled) — resume past
            # it exactly as today's contiguous walk would have.
            _walk(skip_to + 1, len(ESCALATION_STEPS))
    else:
        _walk(0, len(ESCALATION_STEPS))

    # ── [wave-93.1 W93.1-3] Flip-aware probe walk ──────────────────────
    # On a flip-eligible domain the walk's stop shapes (the phase-2 filter
    # skipping every browser rung after an HTTP-family first win; the
    # cache-skip pass trying ONLY the cached rung; the cache-skip restart
    # ending at a prefix win) all finish WITHOUT ever POSTing uc_residential
    # — the derivation then carries a measured fingerprint identity, which is
    # exactly the measured lie the writer layer weaponizes on PX-class sites
    # (job 2425: fingerprint probed SUCCEEDED → extraction 0/156). Spend the
    # uc rung ONE more time so its success/failure is measured:
    #   uc FAILS  → the walk completes with the fingerprint method as
    #               method_that_worked (the attempt rides methods_tried /
    #               rung_outcomes — the rung census);
    #   uc WINS   → method_that_worked becomes the uc identity and the probe
    #               cache stores the FINAL winner, so the next walk skips
    #               straight to the uc identity.
    # Bounded: ONE extra rung, the shared max_steps budget, no spend after a
    # terminal 404/410 or a 429 park, and the SCRAPER_UC_TRANSPORT kill
    # switch keeps the rollback ladder-identical. A non-flip-eligible domain
    # (flip_eligible False) never reaches this gate — byte-identical walk.
    if (
        flip_eligible
        and not uc_spent
        and method_1 is not None
        and not_found_status == 0
        and throttle_wait is None
        and not infra_abort
        and uc_transport_enabled()
        and (max_steps is None or attempts < max_steps)
    ):
        logger.info(
            "probe_page[accessibility]: flip-eligible domain — spending the uc rung for %s",
            url[:80],
        )
        _log_probe_step(
            "Flip-eligible domain (measured site-history blocks, zero "
            "completions) — spending uc_residential so the uc identity is "
            "measured, not just the fingerprint rung the walk stopped on"
        )
        attempts += 1
        try:
            uc_data = _try_single_step("uc_residential", "residential")
        except _InfraAbort:
            # [wave-96 B3] a winner already exists (the flip gate requires
            # method_1) — the follow-up's infra failure must not displace the
            # measured win; its census line is already recorded.
            uc_data = None
        if uc_data is not None:
            # uc SUSTAINED — promote it to the walk's winner (the primary
            # return below carries it) and cache the FINAL identity.
            method_1 = uc_data
            _save_probe_cache(domain, uc_data)
            _log_probe_step(
                "uc_residential SUSTAINED — uc identity becomes "
                "method_that_worked (flip walk)"
            )

    # ── All done ──────────────────────────────────────────────────────
    if method_1:
        primary = method_1
        primary["http_method"] = http_method
        primary["browser_method"] = browser_method
        logger.info(
            "probe_page[accessibility]: done — http=%s, browser=%s for %s",
            http_method or "none",
            browser_method or "none",
            url[:80],
        )
        return primary

    logger.warning(
        "probe_page[accessibility]: no rung returned usable content for %s. Tried: %s",
        url[:80],
        methods_tried,
    )
    _log_probe_step(f"ALL methods failed. Tried: {', '.join(methods_tried)}")

    if not_found_status:
        # [wave-21 T5] Honest terminal verdict. Deliberately NOT the legacy
        # captcha-shaped failure below, and deliberately NO domain cache
        # write: a missing page says nothing about the domain's other pages
        # (335/336 would have cached michaelhill/marimekko as captcha'd).
        _log_probe_step(
            f"URL not found (HTTP {not_found_status}) — page does not exist"
        )
        return {
            "success": False,
            "not_found": True,
            "method": methods_tried[-1] if methods_tried else "none",
            "http_method": None,
            "browser_method": None,
            "proxy_tier": "none",
            "status_code": not_found_status,
            "title": "",
            "body_length": 0,
            "needs_browser": True,
            "blocked": False,
            "captcha_detected": False,
            "captcha_type": "",
            "captcha_confidence": 0.0,
            "captcha_reasoning": "URL not found — no captcha involved",
            "methods_tried": methods_tried,
            "_request_url": url,
            "jsonld": [],
            "meta": {},
            "selector_results": {},
            "akamai_detected": False,
            "akamai_method_count": 0,
            "error": (
                f"URL not found (HTTP {not_found_status}) — page does not exist; "
                "no proxy or browser can fix a missing page"
            ),
        }

    if throttle_wait is not None and not method_1:
        # [wave-33 C1a] Honest backpressure verdict: the site was never
        # judged — browser-service is busy. Deliberately NO domain cache
        # write (busy says nothing about the domain) and no akamai/captcha
        # semantics; when a phase-1 method already succeeded the primary
        # return above wins instead.
        _log_probe_step(
            "browser-service busy (HTTP 429) — parked; "
            + (", ".join(methods_tried) or "no rungs") + " tried"
        )
        return {
            "success": False,
            "throttled": True,
            "retry_after_s": round(throttle_wait, 1),
            "method": methods_tried[-1] if methods_tried else "none",
            "http_method": None,
            "browser_method": None,
            "proxy_tier": "none",
            "status_code": 429,
            "title": "",
            "body_length": 0,
            "needs_browser": True,
            "blocked": False,
            "captcha_detected": False,
            "captcha_type": "",
            "captcha_confidence": 0.0,
            "captcha_reasoning": "browser-service busy — no site verdict",
            "methods_tried": methods_tried,
            "_request_url": url,
            "jsonld": [],
            "meta": {},
            "selector_results": {},
            "akamai_detected": False,
            "akamai_method_count": 0,
            "error": (
                f"browser-service busy (HTTP 429) — throttled after "
                f"{len(methods_tried)} rung(s); retry after ~{throttle_wait:.0f}s. "
                "This is backpressure, not a site verdict."
            ),
        }

    if akamai_count > 0:
        # [wave-32 B2] The missing negative-direction write: the domain
        # DEMANDED a bypass and no rung satisfied it — record the requirement
        # so the next job's cache read doesn't say "no bypass needed" (587:
        # marimekko poisoned a second job). Field scope (C2): this write
        # touches needs_akamai_bypass ONLY — a previously-learned good
        # method on the domain must survive, and akamai-block is not captcha.
        try:
            from scraper.models import ProbeCache

            ProbeCache.objects.update_or_create(
                domain=domain,
                defaults={"needs_akamai_bypass": True},
            )
        except Exception:
            pass
    else:
        try:
            from scraper.models import ProbeCache

            # [wave-55 H1] Field scope (wave-32 B2 parity with the akamai
            # tail above): this write touches the flags the rungs actually
            # measured — a previously-learned good method must survive, and
            # the last-tried rung must stop being minted as the "method that
            # works" (the 2026-10-05 audit found 32 cloak_residential rows
            # that never worked on any host). captcha_detected now records
            # what was SEEN, so a no-captcha all-fail leaves a visibly empty
            # row instead of captcha poison.
            ProbeCache.objects.update_or_create(
                domain=domain,
                defaults={
                    "needs_akamai_bypass": False,
                    "captcha_detected": bool(captcha_info),
                },
            )
        except Exception:
            pass

    # [wave-55 H1] Honest tail. This used to declare captcha_detected=True
    # whenever the ladder came back empty-handed, so a 403 on the wire on
    # every rung (job 1220 skinceuticals: 15 rungs, 0 captcha pages) ended
    # the job as a captcha wall — 61 of 62 captcha_blocked rows in the
    # 2026-10-05 audit had NO captcha rung. The verdict now reads the census:
    # zero captcha rungs AND zero akamai rungs is a distinct probe_failed
    # outcome (an honest, retryable failure), not a captcha claim.
    #
    # [wave-96 B4] …and the message reads the census too, with TWO honest
    # shapes (plan §3.5d):
    #   INFRA  — every rung error-class (the abort case, or a natural tail
    #            where infra rungs >= SCRAPER_PROBE_INFRA_ABORT_N): the
    #            service was unavailable, and the literal carries an EXISTING
    #            site_history._OUTAGE_TOKENS member ("browser service
    #            unavailable") so row_is_block demotes outage rows to
    #            NOT-evidence — no vocabulary edit.
    #   SITE   — the rungs reached the site and were refused: same token
    #            structure, and the "captcha" word is dropped entirely when
    #            no captcha rung was measured (the wave-55 H1 misbrand).
    # Both keep the two load-bearing tokens: the "[PROBE-FAILED" prefix
    # (views.py retryable flag) and "all probe methods failed" (site_history
    # Class-B detection). This is message-only but NOT verdict-neutral (C3):
    # FUTURE rows carrying the INFRA literal flip from Class-B block-evidence
    # to demoted NOT-evidence.
    _census = ", ".join(rung_outcomes) or "no rungs completed"
    _abort_n = _infra_abort_n()
    _error_rungs = sum(1 for _o in rung_outcomes if _o.endswith(" error"))
    _infra_outage = bool(infra_abort) or (
        bool(rung_outcomes)
        and _error_rungs == len(rung_outcomes)
        and _error_rungs >= _abort_n
    )
    if not captcha_info and (akamai_count == 0 or infra_abort):
        _log_probe_step(
            f"PROBE FAILED — all {len(methods_tried)} rungs returned no content "
            f"and no captcha page ({_census})"
        )
        if _infra_outage:
            _error = (
                f"[PROBE-FAILED 0/{len(methods_tried)} browser_unavailable] "
                f"all probe methods failed — browser service unavailable "
                f"({_census})"
            )
        else:
            _error = (
                f"[PROBE-FAILED 0/{len(methods_tried)}] all probe methods "
                f"failed ({_census})"
            )
        return {
            "success": False,
            "probe_failed": True,
            "not_found": False,
            "method": methods_tried[-1] if methods_tried else "none",
            "http_method": None,
            "browser_method": None,
            "proxy_tier": "none",
            "status_code": last_status_code,
            "title": "",
            "body_length": 0,
            "needs_browser": True,
            "blocked": False,
            "captcha_detected": False,
            "captcha_hits": 0,
            "captcha_type": "",
            "captcha_confidence": 0.0,
            "captcha_reasoning": "no rung returned a captcha page",
            "methods_tried": methods_tried,
            "rung_outcomes": rung_outcomes,
            "_request_url": url,
            "jsonld": [],
            "meta": {},
            "selector_results": {},
            "akamai_detected": akamai_count > 0,
            "akamai_method_count": akamai_count,
            "error": _error,
        }

    if akamai_count == len(methods_tried):
        # [wave-96 B4] the all-akamai arm is a measured claim and stays.
        _error = f"All {len(methods_tried)} probe methods blocked by Akamai Bot Manager"
    elif captcha_count:
        # [wave-96 B4] measured captcha rungs keep the honest-count literal.
        _error = (
            f"[{captcha_count}/{len(methods_tried)} captcha] "
            "probe methods returned captcha pages or failed"
        )
    else:
        # [wave-96 B4] the old fallback arm minted "[0/N captcha] probe
        # methods returned captcha pages or failed" with ZERO measured
        # captcha rungs — the same census-derived treatment as the tail
        # above: no unmeasured captcha claim, census in the message.
        _error = (
            f"[PROBE-FAILED 0/{len(methods_tried)}] all probe methods "
            f"failed ({_census})"
        )

    return {
        "success": False,
        "not_found": False,
        "method": methods_tried[-1] if methods_tried else "none",
        "http_method": None,
        "browser_method": None,
        "proxy_tier": "none",
        "status_code": last_status_code,
        "title": "",
        "body_length": 0,
        "needs_browser": True,
        "blocked": True,
        "captcha_detected": bool(captcha_info),
        "captcha_hits": captcha_count,
        "captcha_type": captcha_info.get("captcha_type", "unknown")
        if captcha_info
        else "",
        "captcha_confidence": captcha_info.get("confidence", 0) if captcha_info else 0,
        "captcha_reasoning": captcha_info.get("reasoning", "")
        if captcha_info
        else "no rung returned a captcha page",
        "methods_tried": methods_tried,
        "rung_outcomes": rung_outcomes,
        "_request_url": url,
        "jsonld": [],
        "meta": {},
        "selector_results": {},
        "akamai_detected": akamai_count > 0,
        "akamai_method_count": akamai_count,
        "error": _error,
    }


# [wave-17 S4] Advisory LISTING probe — the connectivity measurement the
# pipeline used to skip entirely. The main ladder probes the SAMPLE PDP; for
# navigation/list_page/search_term jobs the endpoint discovery actually needs
# is the LISTING URL in search_criteria — and a PDP that fetches fine over
# plain HTTP says nothing about the listing (prod-289 crocs: PDP direct_http
# OK, listing 429/429/403/403 on every HTTP tier, browser rung never tried).
# Bounded (≤3 /probe-single rungs), advisory (a failed probe NEVER ends the
# job), and honest: it records which transport the listing itself accepts.
LISTING_PROBE_MAX_RUNGS = 4


def run_listing_probe_advisory(
    listing_url: str, pdp_data: dict, job_id: int = 0
) -> dict:
    """Probe the listing/discovery URL with a SMALL, smart rung set.

    Rungs, in order (stop at the first success):
      1. the sample PDP's working HTTP rung, if any (same transport often
         shared — cheapest possible answer "listing works over HTTP too");
      2. ``cloak_none`` — the cheapest browser rung (what a stealth browser
         does unproxied);
      3. ``cloak_datacenter`` — datacenter egress (the tier the sample PDP
         most often needs — a single recipe tier covering BOTH URL classes
         is the outcome the downstream recipe derivation prefers);
      4. ``cloak_residential`` — the browser rung at the strongest tier
         (prod-289-class edges admit the browser only from residential IPs).

    Returns ``{probed_url, advisory, method_that_worked, http_ok, browser_ok,
    needs_browser, blocked, status_code, body_length, methods_tried,
    attempts}``. ``needs_browser=True`` is the load-bearing flag: HTTP rungs
    failed on the listing while a browser rung reached it — discovery must
    ride the browser rung even though the PDP is cheap HTTP.
    """
    service_url = _get_browser_service_url()

    from src.geo import detect_country as _detect_country

    country = _detect_country(listing_url)

    rungs: list[str] = []
    pdp_http = str(pdp_data.get("http_method") or "").strip()
    # T0.3: fingerprint_* PDP wins seed too — same cheap HTTP transport is
    # often shared with the listing, and it's the cheapest possible answer.
    if _is_http_method(pdp_http):
        rungs.append(pdp_http)
    rungs.append("cloak_none")
    rungs.append("cloak_datacenter")
    rungs.append("cloak_residential")
    rungs = rungs[:LISTING_PROBE_MAX_RUNGS]

    def _log(message: str) -> None:
        if not job_id:
            return
        try:
            from scraper.models import SessionLog

            from agents.graph import _session_seq_alloc

            with _session_seq_alloc(job_id) as alloc:
                SessionLog.objects.create(
                    job_id=job_id,
                    role=SessionLog.ROLE_SYSTEM,
                    agent="check_accessibility",
                    content=f"[LISTING-PROBE] {message}",
                    seq=alloc(),
                )
        except Exception:
            pass

    attempts: list[dict] = []
    winner: dict | None = None
    winner_method = ""
    throttled_after: float | None = None  # [wave-33 C1a]
    for rung in rungs:
        _log(f"trying {rung} for listing {listing_url[:80]}")
        try:
            resp = httpx.post(
                f"{service_url}/probe-single",
                json={
                    "url": listing_url,
                    "method": rung,
                    "timeout": 60,
                    "country": country,
                },
                timeout=75,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            _wait = throttle_retry_after(exc)
            if _wait is not None:
                # [wave-33 C1a] park: busy service, no more rungs.
                throttled_after = _wait
                attempts.append(
                    {"method": rung, "throttled": True, "error": "browser-service busy (HTTP 429)"}
                )
                _log(f"{rung} throttled (HTTP 429) — browser-service busy, parking rungs")
                break
            # [wave-93.3 D3] error widened [:200]→[:400] + additive "status"
            # (consumers read only .get("blocked")/method keys); the row keeps
            # the [LISTING-PROBE] prefix (owned by _log) with status at front.
            attempts.append(
                {
                    "method": rung,
                    "error": str(exc)[:400],
                    "status": _rung_exc_status(exc),
                }
            )
            _log(
                _rung_exc_lines(
                    rung, exc, f"{service_url}/probe-single", listing_url
                )
            )
            continue
        ok = bool(data.get("success"))
        attempts.append(
            {
                "method": rung,
                "success": ok,
                "status_code": data.get("status_code"),
                "body_length": data.get("body_length"),
                "blocked": bool(data.get("blocked")),
                # [wave-92] additive observability (§3e): did this rung
                # SUSTAIN? Absent server keys (older browser_service) →
                # False/0 — an unverified win, never a fabricated pass.
                "sustained_ok": bool(data.get("sustained_ok", False)),
                "sustained_fetches": int(data.get("sustained_fetches") or 0),
            }
        )
        if ok:
            winner = data
            winner_method = rung
            _log(f"{rung} SUCCEEDED on the listing ({data.get('body_length')} bytes)")
            break
        _log(f"{rung} failed on the listing")

    # T0.3: prefix-derived — a fingerprint_* win is an HTTP win (TLS
    # impersonation, no browser), not needs_browser=True.
    http_ok = _is_http_method(winner_method)
    browser_ok = bool(winner_method) and not http_ok
    # [wave-48 T2] yield verdict — a content-rich HTTP win with ZERO PDP-ish
    # anchors in the non-JS HTML is a client-rendered listing (job 1082
    # wonderbly: 142KB Astro+Algolia shell passed the byte floor with 0 grid
    # anchors and shipped 2 of firstn/10). A missing count (older
    # browser-service) is UNKNOWN — treated as False, never as zero. jsonld
    # is deliberately NOT propagated: _pdp_listing_swap's guard
    # (graph.py:2124) reads this dict's "jsonld" key and would revive a
    # live-but-inert wave-39 veto.
    _winner_count = (winner or {}).get("item_link_count")
    _client_rendered = bool(
        http_ok
        and _winner_count == 0
        and int((winner or {}).get("body_length") or 0) >= 20_000
    )
    result: dict = {
        "probed_url": listing_url,
        "advisory": True,
        "method_that_worked": winner_method,
        "http_ok": http_ok,
        "browser_ok": browser_ok,
        # Load-bearing: the listing is browser-only → discovery must ride the
        # browser rung regardless of what the sample PDP accepts.
        "needs_browser": browser_ok,
        "blocked": not bool(winner_method),
        "status_code": (winner or {}).get("status_code", 0),
        "body_length": (winner or {}).get("body_length", 0),
        "methods_tried": [a.get("method") for a in attempts],
        "attempts": attempts,
        # [wave-33 C1a] present-and-True only when a 429 parked the rungs.
        "throttled": throttled_after is not None,
        "retry_after_s": round(throttled_after, 1) if throttled_after else None,
        # [wave-48 T2] yield verdict (None = unknown — no measurement).
        "item_link_count": _winner_count,
        "listing_client_rendered": _client_rendered,
        "client_rendered_reason": (
            "http_rung_zero_item_links" if _client_rendered else ""
        ),
    }
    if _client_rendered:
        _log(
            "listing stamped CLIENT-RENDERED (http win, 0 item anchors, "
            f"{(winner or {}).get('body_length')} bytes)"
        )
    if throttled_after is not None and not winner_method:
        _log("listing advisory PARKED on browser-service 429 — no site verdict")
    if not winner_method:
        _log(
            "listing BLOCKED on all advisory rungs ("
            + ", ".join(str(m) for m in result["methods_tried"]) + ")"
        )
    return result


def get_probe_tools() -> list:
    @tool
    def probe_page(url: str, render_js: bool = True) -> str:
        """Test page accessibility with automatic proxy escalation.

        Delegates to browser_service. Each identity is a (transport,
        proxy-tier) pair; the escalation ladder walks transports from cheap
        to expensive, and within each transport walks tiers none →
        datacenter → residential (unconfigured tiers are skipped):

        1. direct_http[_tier] — plain HTTP GET
        2. fingerprint_{chrome,safari184}_tier — curl_cffi browser-TLS
           impersonation (browser client hello/HTTP2, no JS)
        3. playwright_tier — real Chromium via Playwright
        4. cloak_tier — CloakBrowser stealth Chromium
           (anti-fingerprinting); `uc_chrome_*` names are accepted as
           deprecated aliases of cloak_* for cached results

        When any rung detects Akamai Bot Manager, the CloakBrowser rung of
        the SAME tier is tried immediately as the bypass; if it fails the
        ladder continues to the next identity instead of stopping, so a
        proxied deployment still gets its remaining tiers.

        The probe cache remembers which method worked for a domain,
        so subsequent probes skip straight to that method for speed.

        Returns the first successful result with page data including
        JSON-LD, meta tags, and common selector test results.

        Args:
            url: The fully-qualified URL to probe.
            render_js: If true, also try browser rendering (default true).

        Returns:
            Structured text describing what worked and what was extracted.
        """
        service_url = _get_browser_service_url()
        domain = _get_domain(url)

        from src.geo import detect_country as _detect_country

        country = _detect_country(url)

        cached = _get_cached_method(domain)
        start_method = None
        if cached:
            start_method = cached["method"]

        use_single = start_method is not None
        probe_payload: dict = {
            "url": url,
            "timeout": min(PROBE_TIMEOUT, 120),
        }
        if use_single:
            probe_payload["method"] = start_method
        else:
            probe_payload["render_js"] = render_js
        if country:
            probe_payload["country"] = country

        endpoint = "/probe-single" if use_single else "/probe"

        logger.info(
            "probe_page: probing %s via %s%s (render_js=%s, cached_method=%s)",
            url[:200],
            service_url,
            endpoint,
            render_js,
            start_method,
        )

        try:
            resp = httpx.post(
                f"{service_url}{endpoint}",
                json=probe_payload,
                timeout=PROBE_TIMEOUT + 10,
            )
            resp.raise_for_status()
            data = resp.json()
            data["_request_url"] = url
            logger.info(
                "probe_page: result method=%s, success=%s, akamai=%s for %s",
                data.get("method"),
                data.get("success"),
                data.get("needs_akamai_bypass"),
                url[:100],
            )

            captcha_result = {"captcha_detected": False}
            if not start_method:
                captcha_result = _verify_captcha_free(data)
            if captcha_result.get("captcha_detected"):
                logger.info(
                    "probe_page: LLM detected captcha (%s) for %s, method=%s",
                    captcha_result.get("captcha_type"),
                    url[:80],
                    data.get("method"),
                )

            if not captcha_result.get("captcha_detected"):
                _save_probe_cache(domain, data)

            from .context import get_probe_method, update_probe_result

            update_probe_result(data)
            logger.info(
                "probe_page: updated context, probe_method=%s",
                get_probe_method(),
            )

            if data.get("needs_akamai_bypass") and not data.get("success"):
                logger.info(
                    "probe_page: Akamai detected, escalating to cloak bypass via /probe-single for %s",
                    url[:100],
                )
                try:
                    # T3.2: /probe-akamai deleted — the cloak stealth step IS
                    # the bypass; same /probe-single contract, clamped timeout.
                    # [wave-15 3.1] same-tier bypass here too — the /probe
                    # aggregate's proxy_tier is the tier that detected Akamai.
                    _bypass_method = f"cloak_{data.get('proxy_tier', 'none') or 'none'}"
                    ak_resp = httpx.post(
                        f"{service_url}/probe-single",
                        json={
                            "url": url,
                            "method": _bypass_method,
                            "timeout": min(PROBE_TIMEOUT, 90),
                        },
                        timeout=PROBE_TIMEOUT + 10,
                    )
                    ak_resp.raise_for_status()
                    ak_data = ak_resp.json()
                    ak_data["_request_url"] = url
                    logger.info(
                        "probe_page: akamai result method=%s, success=%s for %s",
                        ak_data.get("method"),
                        ak_data.get("success"),
                        url[:100],
                    )
                    _save_probe_cache(domain, ak_data)
                    from .context import update_probe_result

                    update_probe_result(ak_data)
                    return _format_probe_result(ak_data)
                except Exception as ak_exc:
                    _ak_wait = throttle_retry_after(ak_exc)
                    if _ak_wait is not None:
                        # [wave-33 C1a] busy service — the bypass was never
                        # judged; do NOT cache the detecting rung's data as
                        # if the bypass had run.
                        logger.warning(
                            "probe_page: akamai bypass throttled (HTTP 429) for %s",
                            url[:100],
                        )
                        return _format_probe_result(
                            {
                                **data,
                                "throttled": True,
                                "retry_after_s": round(_ak_wait, 1),
                                "error": (
                                    "browser-service busy (HTTP 429) — Akamai "
                                    "bypass not attempted; backpressure, not a site verdict"
                                ),
                            }
                        )
                    logger.warning("probe_page: akamai escalation failed: %s", ak_exc)
                    return _format_probe_result(data)

            return _format_probe_result(data)

        except httpx.ConnectError:
            logger.error("probe_page: browser_service unreachable at %s", service_url)
            return (
                f"PROBE RESULT for {url}\n"
                f"Method: service_unavailable\n"
                f"Proxy tier: none\n"
                f"HTTP status: 0\n"
                f"Error: Browser service ({service_url}) is unreachable. "
                f"Ensure browser_service container is running.\n"
                f"\nAll methods failed — cannot test selectors."
            )
        except httpx.HTTPStatusError as exc:
            _wait = throttle_retry_after(exc)
            if _wait is not None:
                # [wave-33 C1a] busy service — backpressure verdict, and the
                # result is deliberately NOT cached as a domain fact.
                logger.warning(
                    "probe_page: browser-service busy (HTTP 429) for %s", url[:100]
                )
                return (
                    f"PROBE RESULT for {url}\n"
                    f"Method: throttled\n"
                    f"Proxy tier: none\n"
                    f"HTTP status: 429\n"
                    f"Error: browser-service busy (HTTP 429) — backpressure, "
                    f"not a site verdict; retry after ~{_wait:.0f}s.\n"
                    f"\nAll methods failed — cannot test selectors."
                )
            logger.error(
                "probe_page: browser-service HTTP %d for %s",
                exc.response.status_code,
                url[:100],
            )
            return (
                f"PROBE RESULT for {url}\n"
                f"Method: error\n"
                f"Proxy tier: none\n"
                f"HTTP status: {exc.response.status_code}\n"
                f"Error: {exc}\n"
                f"\nAll methods failed — cannot test selectors."
            )
        except httpx.TimeoutException:
            logger.error("probe_page: browser_service timed out for %s", url[:100])
            return (
                f"PROBE RESULT for {url}\n"
                f"Method: timeout\n"
                f"Proxy tier: none\n"
                f"HTTP status: 0\n"
                f"Error: Browser service probe timed out after {PROBE_TIMEOUT}s.\n"
                f"\nAll methods failed — cannot test selectors."
            )
        except Exception as exc:
            logger.exception("probe_page: unexpected error for %s", url[:100])
            return (
                f"PROBE RESULT for {url}\n"
                f"Method: error\n"
                f"Proxy tier: none\n"
                f"HTTP status: 0\n"
                f"Error: {exc}\n"
                f"\nAll methods failed — cannot test selectors."
            )

    return [probe_page]


def get_probe_html_tool() -> list:
    @tool
    def probe_html(url: str) -> str:
        """Fetch a page's full HTML using the correct access method.

        Delegates to browser_service /render endpoint which uses the same
        escalation chain as probe_page but returns the raw HTML content
        instead of metadata. Use this when you need the full page DOM to
        extract links, forms, or other structural elements.

        Args:
            url: The fully-qualified URL to render.

        Returns:
            The raw HTML content (up to ~500KB) as a string, or an error
            message if all methods failed.
        """
        service_url = _get_browser_service_url()
        domain = _get_domain(url)

        from src.geo import detect_country as _detect_country

        country = _detect_country(url)

        cached = _get_cached_method(domain)
        start_method = None
        if cached:
            start_method = cached["method"]

        payload: dict = {
            "url": url,
            "timeout": PROBE_TIMEOUT,
        }
        if start_method:
            payload["start_method"] = start_method
        if country:
            payload["country"] = country

        logger.info(
            "probe_html: rendering %s via %s (cached_method=%s)",
            url[:200],
            service_url,
            start_method,
        )

        try:
            resp = httpx.post(
                f"{service_url}/render",
                json=payload,
                timeout=PROBE_TIMEOUT + 10,
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("success"):
                html = data.get("html", "")
                method = data.get("method", "unknown")
                logger.info(
                    "probe_html: success method=%s, html_len=%d for %s",
                    method,
                    len(html),
                    url[:100],
                )
                MAX_HTML = 200_000
                if len(html) > MAX_HTML:
                    logger.info(
                        "probe_html: truncating HTML from %d to %d chars",
                        len(html),
                        MAX_HTML,
                    )
                    html = (
                        html[:MAX_HTML]
                        + f"\n\n<!-- TRUNCATED: original was {len(html)} chars -->"
                    )
                return html

            error = data.get("error", "Unknown error")
            logger.warning("probe_html: failed for %s: %s", url[:100], error)
            return f"RENDER FAILED for {url}\nMethod: {data.get('method', 'unknown')}\nError: {error}"

        except httpx.ConnectError:
            logger.error("probe_html: browser_service unreachable at %s", service_url)
            return f"RENDER FAILED for {url}\nError: Browser service unreachable at {service_url}"
        except httpx.HTTPStatusError as exc:
            _wait = throttle_retry_after(exc)
            if _wait is not None:
                # [wave-33 C1a] distinct busy token — backpressure, not a
                # render failure.
                logger.warning("probe_html: browser-service busy (HTTP 429) for %s", url[:100])
                return (
                    f"RENDER THROTTLED for {url}\n"
                    f"Error: browser-service busy (HTTP 429) — backpressure, "
                    f"not a site verdict; retry after ~{_wait:.0f}s"
                )
            logger.error("probe_html: browser-service HTTP %d for %s", exc.response.status_code, url[:100])
            return f"RENDER FAILED for {url}\nError: {exc}"
        except httpx.TimeoutException:
            logger.error("probe_html: timed out for %s", url[:100])
            return f"RENDER FAILED for {url}\nError: Timed out after {PROBE_TIMEOUT}s"
        except Exception as exc:
            logger.exception("probe_html: unexpected error for %s", url[:100])
            return f"RENDER FAILED for {url}\nError: {exc}"

    return [probe_html]
