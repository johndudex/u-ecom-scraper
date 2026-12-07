import contextvars
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.geo import detect_country
from src.page_analysis import (
    extract_jsonld,
    extract_meta_tags,
    extract_title,
    has_price,
    is_blocked,
)
from src.uc_relay import (
    UC_TRANSPORT_ENV,
    get_relay_port,
    set_credential_loader,
    uc_transport_enabled,
)

from .capacity import (
    GLOBAL_MEMORY_GATE_RATIO,
    _cgroup_memory_ratio,
    probe_slots_available,
)
from .config import get_proxy_config, residential_upstream_loader

logger = logging.getLogger(__name__)

# [wave-91 D3] the relay singleton resolves creds via the SAME loader family
# as the tier guard (get_proxy_config → residential tier), so guard-pass
# implies relay-creds. Injection is inert where no creds are configured.
set_credential_loader(residential_upstream_loader)

DISPLAY = os.environ.get("DISPLAY", ":98")
DEFAULT_TIMEOUT = 60

PROXY_TIERS = ["none", "datacenter", "residential"]


# NOTE: ``uc_chrome_*`` steps were removed — CloakBrowser (``cloak_*``) is the
# documented successor that "defeats Akamai where vanilla Playwright AND UC mode
# fail". The default deployment also has no proxies configured
# (PROXY_*_USER empty), so the datacenter/residential tiers are skipped at
# runtime via the guard in ``run_probe``/``render_page`` — leaving a 3-step
# escalation (direct_http → playwright → cloak) in the common case. Legacy
# ProbeCache ``start_method`` values naming ``uc_chrome_*`` are aliased to
# ``cloak_*`` via ``_resolve_start_method`` so cached hints keep working.
# See docs/browser-service-rework-plan.md.
#
# [wave-91] ``uc_residential`` is a NEW last rung, NOT a restoration of the
# removed ``uc_chrome_*`` rungs: new mechanism (a local ``src.uc_relay`` auth
# relay — ALL extension-based proxy auth is dead on Chrome 158, and a 407
# that reaches Chrome deadlocks UC's reconnect), new position (LAST — a
# residential-class Chrome launch is only spent after cloak_residential
# failed), new target class (PerimeterX-style blocks cloak cannot pass).
# The legacy aliases above still resolve uc_chrome_* → cloak_*; they are
# untouched by this rung.
ESCALATION_STEPS = [
    ("direct_http", "none"),
    ("playwright_none", "none"),
    ("cloak_none", "none"),
    ("direct_http_datacenter", "datacenter"),
    ("playwright_datacenter", "datacenter"),
    ("cloak_datacenter", "datacenter"),
    ("direct_http_residential", "residential"),
    ("playwright_residential", "residential"),
    ("cloak_residential", "residential"),
    ("uc_residential", "residential"),
]

# ── curl_cffi fingerprint sub-ladder (T3.8) ───────────────────────────────
# ``fingerprint_*`` is an HTTP-CLIENT tier (browser TLS/HTTP2 + header-order
# impersonation), NOT a browser: no JS runs, so an SPA shell still needs a
# browser step afterwards. It is spliced into every proxy tier right after
# that tier's plain-HTTP step and before its browser launches — a curl
# handshake costs ~1-2s where a Chrome launch costs 15-45s, and a site that
# 403s httpx on TLS fingerprint alone is passed without launching anything.
#
# Method names follow the existing ``{mechanism}_{tier}`` convention used by
# ``playwright_*``/``cloak_*``, so the full set is:
#   fingerprint_chrome_none / fingerprint_chrome_datacenter /
#   fingerprint_chrome_residential / fingerprint_safari184_none /
#   fingerprint_safari184_datacenter / fingerprint_safari184_residential
# All start with the stable ``fingerprint_`` prefix (HTTP-flavoured — this is
# deliberately NOT in the stealth/browser method prefix sets).
#
# Profile SUB-LADDER, empirically chosen (C5 spike): "chrome" and "safari184"
# passed sephora.de (200, ~855KB) where "chrome136"/"firefox133" were
# 403-blocked, so those two are deliberately absent. "chrome" is curl_cffi's
# alias for the newest Chrome fingerprint in the PINNED library version —
# which is why requirements.txt pins ``curl_cffi==0.16.2`` (an unpinned bump
# would silently change the TLS fingerprint this rung depends on).
FINGERPRINT_PROFILES = ("chrome", "safari184")
FINGERPRINT_METHOD_PREFIX = "fingerprint_"

# "0" removes the rungs entirely and restores the pre-T3.8 ladder byte for
# byte; anything else (including unset) keeps them. Fail-escalating: the
# rungs only execute when every step above them already failed.
FINGERPRINT_STEP_ENV = "SCRAPER_PROBE_FINGERPRINT_STEP"


def fingerprint_step_enabled() -> bool:
    return os.environ.get(FINGERPRINT_STEP_ENV, "1").strip().lower() != "0"


# ── [wave-92] sustained-fetch verification (verify-on-success-only) ────────
# A probe tier may only be declared GOOD (become ``method_that_worked``
# upstream) if it SUSTAINS: the same URL fetched N× consecutively (default 5,
# cap 10 since wave-93 — SCRAPER_PROBE_SUSTAIN_N=3 reproduces wave-92),
# incl. the initial, each fetch passing the rung's OWN existing single-shot
# success predicate — NO new detector anywhere (the i18n false-positive
# guard: this loop only re-applies what each rung's gate already applies).
# PX-class sites serve the first request and block sustained crawling, so a
# single-shot success can LIE (job 2425: ``fingerprint_chrome_none`` probed
# SUCCEEDED → strategy ``http_requests`` → extraction 0/156; job 2427 lied
# one rung higher on ``fingerprint_chrome_residential``).
#
# Cost discipline: verify-on-success-only — a rung failing its initial gate
# pays ZERO extra fetches (most rungs 403 immediately; the loop is entered
# only after the rung's own gate PASSED). Kill switch
# ``SCRAPER_PROBE_SUSTAIN=0`` restores single-shot behavior byte for byte:
# no extra fetches, no sleeps, no new dict keys anywhere.
#
# The verdict's strength is bounded by its session model (stated, not
# oversold): direct_http/fingerprint proxy tiers fetch from N independent
# exit IPs; the none-tier rungs share one egress IP; playwright/cloak reuse
# ONE browser ctx for N gotos (the crawl model of the generated navigation
# scrapers); uc opens N COLD SB sessions (W91-11 forbids an in-session
# second uc_open) — "3 cold sessions each got one page" does not prove one
# session gets N pages (documented, owner-accepted residual risk). Same-URL
# tolerance is necessary-not-sufficient for crawl tolerance, and CDN edge
# caches can serve refetches without touching origin.
SUSTAIN_ENV = "SCRAPER_PROBE_SUSTAIN"
SUSTAIN_N_ENV = "SCRAPER_PROBE_SUSTAIN_N"
SUSTAIN_DELAY_ENV = "SCRAPER_PROBE_SUSTAIN_DELAY_S"
SUSTAIN_BUDGET_ENV = "SCRAPER_PROBE_SUSTAIN_BUDGET_S"

# Wall-clock cap for the whole sustain phase when no caller budget is known.
# Sits below every known binding wall for the three probe endpoints (their
# server deadlines are request.timeout+30/+60 with request.timeout ≥ 90 in
# the django-ladder shapes); the /navigate uc arm wraps its own budget, so
# this fallback only serves genuinely unknown callers.
_SUSTAIN_NO_CALLER_BUDGET_FALLBACK_S = 85.0
# Subtracted from the caller budget: absorbs serialization + response
# transport + clock skew (plan §3b budget safety).
_SUSTAIN_BUDGET_MARGIN_S = 10.0
# A sustain phase left with less than this cannot fit even one refetch —
# floored honestly at LOOP ENTRY (see _sustained_verify), never short-
# circuited to the single-shot success dict.
_SUSTAIN_MIN_REFETCH_S = 2.0
_SUSTAIN_MAX_N = 10
_SUSTAIN_MAX_DELAY_S = 30.0
# Measured-block status set — the same "measured block only" spirit as
# graph.py _BLOCK_STATUS_CODES/_is_block_signature: a probe failure is not a
# measured block; these five are.
_SUSTAIN_BLOCK_STATUS_CODES = (401, 403, 407, 429, 503)
# Refetch 404/410 → the page WENT MISSING mid-sequence (geo-wall class). The
# django terminal not_found gate reads the TOP-LEVEL status_code, so the
# failure dict scrubs it (§3c) — the django gate itself stays untouched.
_SUSTAIN_NOT_FOUND_CODES = (404, 410)
# The sustained_fail_reason vocabulary (§3c class map).
SUSTAIN_FAIL_REASONS = (
    "", "blocked", "transport", "budget", "capacity", "status",
    "refetch_not_found",
)

# Caller budget for the sustain phase, set INSIDE the executor worker by the
# server endpoints that reach the _try_* rungs (server._run_with_sustain_
# budget). Default 0 = unknown caller → the 85s hard fallback. loop.run_in_
# executor does NOT propagate the caller's context into the worker thread,
# and the PROBE/NAVIGATE executor threads are long-lived and pooled, so
# every setter MUST token-reset in a finally (a leaked budget would flow
# into the NEXT request that pooled thread runs).
sustain_caller_budget_s: contextvars.ContextVar = contextvars.ContextVar(
    "sustain_caller_budget_s", default=0.0
)


def sustained_probe_enabled() -> bool:
    """Kill switch for the whole sustain phase. Mirrors
    ``fingerprint_step_enabled()`` — call-time read, flip in Railway env
    without redeploy. "0" → single-shot behavior byte-identical to today."""
    return os.environ.get(SUSTAIN_ENV, "1").strip().lower() != "0"


def _sustain_count() -> int:
    """TOTAL sustained fetches incl. the initial. Tolerant parse (_env_int
    style); <2 means single-shot (the wiring treats it as off); clamped to
    ≤10 (cost bound). [wave-93] default 3 → 5 (cap 5 → 10);
    ``SCRAPER_PROBE_SUSTAIN_N=3`` reproduces wave-92 exactly."""
    try:
        n = int(os.environ.get(SUSTAIN_N_ENV, "") or 5)
    except (TypeError, ValueError):
        return 5
    return max(1, min(_SUSTAIN_MAX_N, n))


def _sustain_delay_s() -> float:
    """Sleep between consecutive fetches. Float ≥0, clamped ≤30; malformed
    → default 1.5."""
    try:
        d = float(os.environ.get(SUSTAIN_DELAY_ENV, "") or 1.5)
    except (TypeError, ValueError):
        return 1.5
    return max(0.0, min(_SUSTAIN_MAX_DELAY_S, d))


def _sustain_sleep(seconds: float) -> None:
    """Indirection seam: tests record instead of stalling; never inline
    time.sleep at the call sites."""
    time.sleep(seconds)


def _sustain_budget_s(caller_budget_s: float, elapsed_s: float) -> float:
    """Wall-clock cap for the whole sustain phase (fetches 2..N + delays).

    Auto (env unset/0/garbage) = DERIVED from the actual caller budget:
    ``caller_budget − elapsed_since_rung_start − margin``, floored at 0.
    ``elapsed_s`` is measured from BEFORE the initial fetch, so fetch 1's
    cost is inside the subtraction — the auto cap is what remains for
    fetches 2..N after the initial fetch has already been paid (the initial
    fetch is covered by the formula, not forgotten by it). An explicit env
    value can only TIGHTEN (clamped to the derived cap when a caller budget
    is known; it can never exceed it); with no known caller budget the
    explicit value is hard-capped at 85. A floored-or-insufficient cap
    fails the tier honestly at LOOP ENTRY — it never short-circuits to the
    single-shot success dict.
    """
    try:
        explicit = float(os.environ.get(SUSTAIN_BUDGET_ENV, "") or 0.0)
    except (TypeError, ValueError):
        explicit = 0.0
    if explicit < 0:
        explicit = 0.0
    if caller_budget_s and caller_budget_s > 0:
        derived = max(
            0.0,
            float(caller_budget_s) - float(elapsed_s) - _SUSTAIN_BUDGET_MARGIN_S,
        )
        return min(explicit, derived) if explicit > 0 else derived
    fallback = _SUSTAIN_NO_CALLER_BUDGET_FALLBACK_S
    return min(explicit, fallback) if explicit > 0 else fallback


def _sustain_failure_dict(
    *,
    reason: str,
    statuses: list,
    elapsed_s: list,
    initial: dict,
    observed: Optional[dict],
    extras: Optional[dict] = None,
    omit_status: bool = False,
    error: str = "",
    scrub_not_found: bool = False,
    evaluate_akamai: bool = False,
) -> dict:
    """Build the mid-sustain FAILURE dict.

    The ``_failure_result`` DICT SHAPE with per-class ``blocked`` — NOT the
    helper verbatim (it hardcodes ``blocked=True``; a probe failure is not a
    measured block). When a fetch observation exists, the failing fetch's
    OWN dict is the base (right rung shape: uc's needs_uc/no-status_code,
    fingerprint's profile, playwright/cloak's akamai flag); only synthesized
    dicts (transport/budget/capacity — no observation) fall back to the bare
    shape plus the rung's ``extras``.
    """
    if observed is not None:
        out = dict(observed)
        out["success"] = False
        out["error"] = error or str(observed.get("error") or "")
    else:
        out = {
            "success": False,
            "method": initial.get("method", ""),
            "proxy_tier": initial.get("proxy_tier", "none"),
            "status_code": 0,
            "title": "",
            "body_length": 0,
            "needs_browser": True,
            "blocked": False,
            "jsonld": [],
            "meta": {},
            "selector_results": {},
            "error": error,
        }
        if extras:
            out.update(extras)
        if omit_status:
            out.pop("status_code", None)
    out["blocked"] = reason == "blocked"
    if evaluate_akamai and out["blocked"]:
        # Measured block: copy _detect_akamai evaluated on the FAILING fetch
        # (the rung captured it via _capture_html_for_render on every fetch).
        # Preserves today's same-tier bypass arm contract. The uc rung keeps
        # its pinned D12 always-False — this flag is never forced for it.
        out["needs_akamai_bypass"] = _detect_akamai(
            _render_captured_html or "", int(out.get("status_code") or 0)
        )
    if scrub_not_found:
        # TOP-LEVEL status scrub: the last observed non-404/410 status (the
        # initial fetch's, typically 200; 0 if none). The django 404/410
        # terminal gate reads THIS field — the gate is untouched; the server
        # dict just stops advertising a mid-sustain 404 as the rung's status.
        scrubbed = 0
        for s in reversed(statuses):
            if s not in _SUSTAIN_NOT_FOUND_CODES:
                scrubbed = int(s)
                break
        if "status_code" in out or not omit_status:
            out["status_code"] = scrubbed
    out.update(
        {
            "sustained_verify": True,
            "sustained_fetches": len(statuses),
            "sustained_ok": False,
            "sustained_fail_reason": reason,
            "sustained_status_codes": list(statuses),
            "sustained_fetch_elapsed_s": list(elapsed_s),
        }
    )
    return out


def _sustained_verify(
    refetch,
    *,
    initial: dict,
    initial_status: int,
    initial_elapsed_s: float,
    rung_started_mono: float,
    rung_timeout: float,
    classify_measured_block,
    extras: Optional[dict] = None,
    omit_status: bool = False,
    none_reason: str = "transport",
    akamai_on_block: bool = True,
) -> dict:
    """Shared sustain driver: fetch 2..N with the rung's OWN gate, verbatim,
    per fetch (no new detector). Only called when the initial gate PASSED.

    ``refetch(fetch_timeout)`` performs ONE transport-specific fetch and
    returns the rung's own single-shot dict for it (its ``success`` key IS
    the rung's gate verdict), returns None when the transport is
    unavailable (classified as ``none_reason``: capacity for uc, transport
    otherwise), or raises on a dead session/ctx (classified as transport,
    or budget when the kill was the budget-derived per-fetch timeout).
    Returns the dict the rung returns: the success dict (contents from the
    LAST fetch — freshest) + observability fields, or the per-class failure
    dict, or the LOOP-ENTRY budget failure with sustained_fetches=1 — never
    the single-shot success dict unproven.
    """
    n = _sustain_count()
    delay = _sustain_delay_s()
    statuses = [int(initial_status or 0)]
    elapsed_s = [round(float(initial_elapsed_s), 3)]
    last = initial

    # LOOP-ENTRY budget floor (§3c — exactly where the lie would return):
    # an insufficient cap FAILS the tier honestly with only the initial
    # fetch recorded. NEVER the single-shot success dict; NEVER
    # success=True unproven. Reachable: advisory cloak goto45+settle ≈ 55s
    # vs budget 60 → remaining −5; uc fetch 1 alone can exceed its timeout.
    total_elapsed = time.monotonic() - rung_started_mono
    phase_cap = _sustain_budget_s(
        sustain_caller_budget_s.get() or 0.0, total_elapsed
    )
    if phase_cap <= 0 or phase_cap < delay + _SUSTAIN_MIN_REFETCH_S:
        return _sustain_failure_dict(
            reason="budget",
            statuses=statuses,
            elapsed_s=elapsed_s,
            initial=initial,
            observed=None,
            extras=extras,
            omit_status=omit_status,
            error=(
                f"sustain budget exhausted at loop entry "
                f"(cap {phase_cap:.1f}s after {total_elapsed:.1f}s elapsed)"
            ),
        )

    def _observed_failure(reason: str, observed: Optional[dict], error: str,
                          scrub: bool = False, akamai: bool = False) -> dict:
        return _sustain_failure_dict(
            reason=reason,
            statuses=statuses,
            elapsed_s=elapsed_s,
            initial=initial,
            observed=observed,
            extras=extras,
            omit_status=omit_status,
            error=error,
            scrub_not_found=scrub,
            evaluate_akamai=akamai,
        )

    loop_started = time.monotonic()
    for i in range(2, n + 1):
        phase_remaining = phase_cap - (time.monotonic() - loop_started)
        if phase_remaining <= 0 or phase_remaining < delay + _SUSTAIN_MIN_REFETCH_S:
            # Budget expiry mid-sequence: honest UNPROVEN ≠ GOOD.
            return _observed_failure(
                "budget",
                None,
                (
                    f"sustain budget expired before fetch {i}/{n} "
                    f"(remaining {phase_remaining:.1f}s of {phase_cap:.1f}s)"
                ),
            )
        fetch_timeout = min(rung_timeout, phase_remaining)
        _sustain_sleep(delay)
        fetch_started = time.monotonic()
        try:
            observed = refetch(fetch_timeout)
        except Exception as exc:
            fetch_wall = time.monotonic() - fetch_started
            elapsed_s.append(round(fetch_wall, 3))
            statuses.append(0)
            # A refetch KILLED BY its budget-derived per-fetch timeout is a
            # budget class, not transport (the kill was the clock).
            budget_killed = (
                fetch_timeout < rung_timeout
                and fetch_wall >= fetch_timeout * 0.98
            )
            reason = "budget" if budget_killed else "transport"
            return _observed_failure(
                reason,
                None,
                (
                    f"refetch {i}/{n} failed: {type(exc).__name__}: "
                    f"{str(exc)[:120]}"
                ),
            )
        elapsed_s.append(round(time.monotonic() - fetch_started, 3))
        if observed is None:
            statuses.append(0)
            # Same budget-kill discrimination for the None-returning
            # transports (fingerprint/direct_http swallow transport errors
            # into None — today's contract): a fetch-once that burned its
            # whole budget-derived wall before dying is a budget death.
            fetch_wall = time.monotonic() - fetch_started
            budget_killed = (
                fetch_timeout < rung_timeout
                and fetch_wall >= fetch_timeout * 0.98
            )
            reason = "budget" if budget_killed else none_reason
            return _observed_failure(
                reason,
                None,
                f"refetch {i}/{n} returned no result ({reason})",
            )
        statuses.append(int(observed.get("status_code") or 0))
        last = observed
        if observed.get("success"):
            continue
        # The rung's own gate failed on fetch i — classify PER CLASS.
        status = int(observed.get("status_code") or 0)
        if status in _SUSTAIN_NOT_FOUND_CODES:
            # 404/410 STATUS takes PRECEDENCE over the block classifier for
            # refetches: styled/SPA 404 shells carry generic block-shaped
            # substrings, and a mis-classified "blocked" 404 would re-open
            # the django terminal not_found arm for geo-wall 404s (the
            # job-1643 class). blocked=False; top-level status scrubbed.
            return _observed_failure(
                "refetch_not_found",
                observed,
                f"refetch {i}/{n}: URL went missing mid-sequence "
                f"(HTTP {status})",
                scrub=True,
            )
        captured = _render_captured_html or ""
        measured = (
            status in _SUSTAIN_BLOCK_STATUS_CODES
            or bool(observed.get("blocked"))
            or (
                bool(captured)
                and classify_measured_block(captured, status) is not None
            )
        )
        if measured:
            return _observed_failure(
                "blocked",
                observed,
                f"refetch {i}/{n} measured block "
                f"(status {status}, body {observed.get('body_length', 0)}B)",
                akamai=akamai_on_block,
            )
        return _observed_failure(
            "status",
            observed,
            f"refetch {i}/{n} rejected (non-block status {status})",
        )

    # ALL N PASS — success from the LAST fetch (freshest) + observability.
    out = dict(last)
    out.update(
        {
            "sustained_verify": True,
            "sustained_fetches": len(statuses),
            "sustained_ok": True,
            "sustained_fail_reason": "",
            "sustained_status_codes": list(statuses),
            "sustained_fetch_elapsed_s": list(elapsed_s),
        }
    )
    return out


def _fingerprint_steps_for_tier(proxy_tier: str) -> list[tuple[str, str]]:
    return [
        (f"{FINGERPRINT_METHOD_PREFIX}{profile}_{proxy_tier}", proxy_tier)
        for profile in FINGERPRINT_PROFILES
    ]


def active_escalation_steps() -> list[tuple[str, str]]:
    """The escalation ladder actually run: ``ESCALATION_STEPS`` with the
    fingerprint rungs spliced in after each tier's plain-HTTP step (or the
    unmodified base ladder when ``SCRAPER_PROBE_FINGERPRINT_STEP=0``).

    [wave-91 D8] the uc rung is additionally filtered out entirely while
    ``SCRAPER_UC_TRANSPORT=0`` — with the switch on (default) the ladder is
    the pre-wave behavior plus one last rung."""
    if not uc_transport_enabled():
        base = [
            (name, tier)
            for name, tier in ESCALATION_STEPS
            if not name.startswith(UC_METHOD_PREFIX)
        ]
    else:
        base = list(ESCALATION_STEPS)
    if not fingerprint_step_enabled():
        return base
    steps: list[tuple[str, str]] = []
    for step_name, proxy_tier in base:
        steps.append((step_name, proxy_tier))
        if step_name.startswith("direct_http"):
            steps.extend(_fingerprint_steps_for_tier(proxy_tier))
    return steps


def parse_fingerprint_method(method_name: str) -> Optional[tuple[str, str]]:
    """Split a fingerprint method name into ``(profile, proxy_tier)``.

    ``fingerprint_safari184_datacenter`` → ``("safari184", "datacenter")``.
    Returns None for anything that is not a fingerprint step, so callers can
    use it as the dispatch test.
    """
    if not method_name.startswith(FINGERPRINT_METHOD_PREFIX):
        return None
    profile, sep, proxy_tier = method_name[len(FINGERPRINT_METHOD_PREFIX):].rpartition("_")
    if not sep or profile not in FINGERPRINT_PROFILES or proxy_tier not in PROXY_TIERS:
        return None
    return profile, proxy_tier


# ── [wave-91 D4/D8] uc_residential rung (UC mode + residential relay) ─────
# ONE kill switch for the whole transport (D8), defined ONCE in
# src/uc_relay.py and consumed here (imported as UC_TRANSPORT_ENV /
# uc_transport_enabled); exactly "0" turns the rung off at call time.
UC_METHOD_PREFIX = "uc_"
# Residential-only (D4): the transport exists for PX-class blocks and
# politeness says don't spend residential-class launches on lower tiers.
UC_RUNG_TIERS = ("residential",)
UC_RUNG_TIMEOUT_CAP = 60


def parse_uc_method(method_name: str) -> str | None:
    """Split a uc method name into its proxy tier.

    ``uc_residential`` → ``"residential"``. Returns None for anything that is
    not a uc step — NO wildcard ``uc_`` catch (unknown uc_* names fall
    through dispatch to None, mirroring :func:`parse_fingerprint_method`).
    Gated to :data:`UC_RUNG_TIERS` so legacy ``uc_chrome_*`` names (which
    alias to cloak anyway) and any future non-residential flavor never
    dispatch here by accident.
    """
    if not method_name.startswith(UC_METHOD_PREFIX):
        return None
    tier = method_name[len(UC_METHOD_PREFIX):]
    if tier not in UC_RUNG_TIERS:
        return None
    return tier


# Legacy probe-method aliases. ``uc_chrome`` is gone (consolidated into cloak);
# cached start_method hints naming these are routed to the cloak successor so
# existing ProbeCache rows keep their skip-ahead behaviour instead of falling
# back to a full-chain re-probe.
_LEGACY_METHOD_ALIASES = {
    "uc_chrome_none": "cloak_none",
    "uc_chrome_datacenter": "cloak_datacenter",
    "uc_chrome_residential": "cloak_residential",
}


def _resolve_start_method(start_method: Optional[str]) -> Optional[str]:
    """Map legacy probe method names to their current equivalents."""
    if not start_method:
        return start_method
    return _LEGACY_METHOD_ALIASES.get(start_method, start_method)


def _proxy_tier_configured(tier: str) -> bool:
    """True if the given proxy tier has credentials configured.

    ``build_proxy_url`` returns None when the tier lacks host/username, which is
    the default deployment state (no PROXY_*_USER). We skip those tiers in the
    escalation so we don't re-run 'none'-equivalent browser launches that burn
    30-45s each.
    """
    if tier == "none":
        return True
    return bool(get_proxy_config().build_proxy_url(tier))


def _dispatch_step(
    method_name: str, url: str, timeout: int, country: Optional[str] = None,
    launch_hook=None,
):
    if method_name == "direct_http":
        return _try_direct_http(url, timeout=timeout, proxy_tier="none")
    if method_name.startswith("direct_http_"):
        tier = method_name.replace("direct_http_", "")
        return _try_direct_http(url, timeout=timeout, proxy_tier=tier, country=country)
    fingerprint = parse_fingerprint_method(method_name)
    if fingerprint:
        profile, tier = fingerprint
        return _try_fingerprint(
            url, tier, profile=profile, timeout=min(timeout, 20), country=country
        )
    uc_tier = parse_uc_method(method_name)
    if uc_tier:
        return _try_uc_residential(
            url,
            uc_tier,
            timeout=min(timeout, UC_RUNG_TIMEOUT_CAP),
            country=country,
            launch_hook=launch_hook,
        )
    if method_name.startswith("cloak_"):
        tier = method_name.replace("cloak_", "")
        return _try_cloak(
            url, tier, timeout=min(timeout, 40), country=country, launch_hook=launch_hook
        )
    if method_name.startswith("playwright_"):
        tier = method_name.replace("playwright_", "")
        pw_timeout = 35 if tier != "none" else 25
        return _try_playwright(
            url, tier, timeout=min(timeout, pw_timeout), country=country,
            launch_hook=launch_hook,
        )
    return None


def run_probe(
    url: str,
    render_js: bool = True,
    timeout: int = 120,
    start_method: Optional[str] = None,
    country: Optional[str] = None,
    proxy_tier: Optional[str] = None,
    launch_hook=None,
    should_stop=None,
) -> dict[str, Any]:
    steps_log = []
    debug_path = "/tmp/probe_debug.json"

    def _log_step(msg):
        steps_log.append(msg)
        logger.info("PROBE [%s]: %s", url[:80], msg)

    _log_step(
        f"Starting probe: render_js={render_js}, timeout={timeout}, "
        f"start_method={start_method}, proxy_tier={proxy_tier}, "
        f"fingerprint_step={fingerprint_step_enabled()}"
    )

    if country is None:
        country = detect_country(url)
        if country:
            _log_step(f"Auto-detected country: {country}")

    # Optional tier restriction from the /probe payload: run only the rungs
    # that belong to this proxy tier (caller hint, default = whole ladder).
    escalation_steps = active_escalation_steps()
    if proxy_tier:
        escalation_steps = [s for s in escalation_steps if s[1] == proxy_tier]
        _log_step(f"Proxy tier filter: {len(escalation_steps)} step(s) at tier '{proxy_tier}'")

    start_method = _resolve_start_method(start_method)
    skip_index = 0
    if start_method:
        for i, (step_name, _) in enumerate(escalation_steps):
            if step_name == start_method:
                skip_index = i
                _log_step(f"Cache hint: starting at step {i} ({step_name})")
                break

    if not render_js:
        result = _try_direct_http(url, timeout=timeout)
        if result and result.get("success"):
            return result
        return result or _failure_result("all_failed", "none", "Direct HTTP failed and render_js=false")

    last_blocked: Optional[dict] = None  # last Akamai-blocked result (returned if nothing bypasses)
    for i, (step_name, step_proxy_tier) in enumerate(escalation_steps):
        if i < skip_index:
            continue

        # Skip unconfigured proxy tiers (default deployment has no proxies —
        # datacenter/residential steps would launch through NO proxy, identical
        # to the 'none' tier already tried, wasting 30-45s each).
        if not _proxy_tier_configured(step_proxy_tier):
            _log_step(f"{step_name}: skipped (proxy tier '{step_proxy_tier}' not configured)")
            continue

        # [wave-33 T33-4] a caller that already timed out gets NO new
        # browsers — kill-on-timeout only pays off if the ladder stops too.
        if should_stop is not None and should_stop():
            _log_step("caller abandoned (timed out) — not launching new browsers")
            return _failure_result(
                "caller_abandoned", "none",
                "caller_abandoned — caller gone; ladder stopped",
            )

        _log_step(f"{step_name}: trying...")
        result = _dispatch_step(step_name, url, timeout, country=country, launch_hook=launch_hook)
        if result:
            _log_step(
                f"{step_name}: method={result.get('method')}, success={result.get('success')}, "
                f"body={result.get('body_length', 0)}, blocked={result.get('blocked')}, "
                f"err={result.get('error', '')[:120]}"
            )

        if result and result.get("needs_akamai_bypass"):
            # [wave-15 3.1] Bypass with the DETECTING rung's tier — this used
            # to hard-code "none", so a datacenter/residential detection sent
            # the bypass out unproxied (different egress, usually still
            # blocked). And when the bypass fails, CONTINUE the ladder: a
            # proxied deployment still has its remaining tiers to try.
            bypass_method = f"cloak_{step_proxy_tier}"
            _log_step(f"{step_name}: Akamai detected — trying {bypass_method} stealth bypass")
            cloak_res = _try_cloak(
                url, step_proxy_tier, timeout=min(timeout, 40), country=country,
                launch_hook=launch_hook,
            )
            if cloak_res and cloak_res.get("success"):
                _log_step(f"{bypass_method}: SUCCEEDED (Akamai bypassed)")
                return cloak_res
            last_blocked = result
            _log_step(f"{step_name}: {bypass_method} did not bypass Akamai; continuing escalation")
            continue

        if result and result.get("success"):
            _log_step(f"{step_name}: SUCCEEDED")
            return result

    _log_step("ALL FAILED")
    try:
        with open(debug_path, "w") as f:
            json.dump({"url": url, "steps": steps_log}, f, indent=2)
    except Exception:
        pass
    # Preserve the Akamai signal: a rung that detected Akamai is a different
    # diagnosis (and a different bypass prescription) than a generic failure.
    if last_blocked is not None:
        return last_blocked
    return _failure_result("all_failed", "none", "All probe methods failed")


MAX_RENDER_HTML = 500_000

_render_captured_html: str = ""
_render_captured_truncated: bool = False


def _capture_html_for_render(html: str) -> None:
    """Side-channel to capture HTML from probe functions during render_page."""
    global _render_captured_html, _render_captured_truncated
    _render_captured_truncated = len(html) > MAX_RENDER_HTML
    if _render_captured_truncated:
        html = html[:MAX_RENDER_HTML]
    _render_captured_html = html


def render_page(
    url: str,
    timeout: int = 120,
    start_method: Optional[str] = None,
    country: Optional[str] = None,
    accept_language: Optional[str] = None,
    proxy_tier: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch a page and return the full HTML using the correct access method.

    Uses the same escalation chain as ``run_probe`` but returns the raw HTML
    content (truncated to ``MAX_RENDER_HTML`` chars).  This is used by agents
    that need the full page DOM (e.g. navigation_explore for extracting
    category links, search forms, product cards).

    Returns a dict with: ``success``, ``html``, ``html_truncated`` [wave-22 C2:
    True when the returned HTML was cut to ``MAX_RENDER_HTML`` — the capture
    path slices inside ``_capture_html_for_render``, the re-fetch path is cut
    by this function's own slice], ``status_code``, ``method``, ``title``,
    ``proxy_tier``, ``error``.

    ``proxy_tier`` optionally restricts the escalation to one tier (same
    meaning as :func:`run_probe`'s).
    """
    if country is None:
        country = detect_country(url)

    _AKAMAI_METHOD_MAP = {
        "akamai_playwright_stealth": "cloak_none",
        "akamai_bypass": "cloak_none",
    }
    if start_method and start_method in _AKAMAI_METHOD_MAP:
        mapped = _AKAMAI_METHOD_MAP[start_method]
        logger.info(
            "RENDER [%s]: mapped akamai method %s -> %s",
            url[:80],
            start_method,
            mapped,
        )
        start_method = mapped

    start_method = _resolve_start_method(start_method)
    escalation_steps = active_escalation_steps()
    if proxy_tier:
        escalation_steps = [s for s in escalation_steps if s[1] == proxy_tier]
        logger.info(
            "RENDER [%s]: proxy tier filter '%s' -> %d step(s)",
            url[:80], proxy_tier, len(escalation_steps),
        )
    skip_index = 0
    if start_method:
        for i, (step_name, _) in enumerate(escalation_steps):
            if step_name == start_method:
                skip_index = i
                logger.info(
                    "RENDER [%s]: cache hint starting at %s", url[:80], step_name
                )
                break

    for i, (step_name, step_proxy_tier) in enumerate(escalation_steps):
        if i < skip_index:
            continue

        # Skip unconfigured proxy tiers (default deployment has no proxies —
        # datacenter/residential steps would launch through NO proxy, identical
        # to the 'none' tier already tried, wasting 30-45s each).
        if not _proxy_tier_configured(step_proxy_tier):
            logger.info(
                "RENDER [%s]: skipping %s (proxy tier '%s' not configured)",
                url[:80], step_name, step_proxy_tier,
            )
            continue

        logger.info("RENDER [%s]: trying %s", url[:80], step_name)
        global _render_captured_html, _render_captured_truncated
        _render_captured_html = ""
        _render_captured_truncated = False
        result = _dispatch_step(step_name, url, timeout, country=country)

        if result and result.get("needs_akamai_bypass"):
            logger.info("RENDER [%s]: Akamai detected, escalating", url[:80])
            continue

        if result and result.get("success"):
            html = _render_captured_html
            if not html:
                # [wave-22 C2] The re-fetch path returns UNTRUNCATED text —
                # the slice below is where it gets cut, so the flag is the
                # length check itself (the capture path records its own).
                html = _refetch_html(url, step_name, step_proxy_tier, timeout, country)
                html_truncated = len(html) > MAX_RENDER_HTML
            else:
                html_truncated = _render_captured_truncated
            return {
                "success": True,
                "html": html[:MAX_RENDER_HTML],
                "html_truncated": html_truncated,
                "status_code": result.get("status_code", 200),
                "method": result.get("method", step_name),
                "title": result.get("title", ""),
                "proxy_tier": step_proxy_tier,
                "error": "",
            }

    return {
        "success": False,
        "html": "",
        "status_code": 0,
        "method": "all_failed",
        "title": "",
        "proxy_tier": "none",
        "error": "All render methods failed",
    }


def _refetch_html(
    url: str,
    step_name: str,
    proxy_tier: str,
    timeout: int,
    country: Optional[str],
) -> str:
    """Best-effort re-fetch of HTML when the probe result lacks it.

    The ``_try_*`` functions include ``body_text`` (1500 chars) but not the
    raw HTML.  For methods that already have a browser session, we re-run
    a lightweight fetch to get the full page source.
    """
    try:
        if parse_uc_method(step_name):
            # [wave-91 D12/W91-11] a uc session captures its HTML inline via
            # _capture_html_for_render; an automatic re-fetch here would be a
            # SECOND uc_open in the same SB session — the documented death.
            return ""

        if step_name == "direct_http" or step_name.startswith("direct_http_"):
            import httpx
            from src.page_analysis import get_user_agent

            config = get_proxy_config()
            proxy_url = (
                config.build_proxy_url(proxy_tier, country=country)
                if proxy_tier != "none"
                else None
            )
            with httpx.Client(
                timeout=min(timeout, 15),
                follow_redirects=True,
                proxy=proxy_url,
                headers={"User-Agent": get_user_agent()},
            ) as client:
                resp = client.get(url)
                return resp.text

        if step_name.startswith("playwright_"):
            return _render_via_browser(url, step_name, proxy_tier, timeout, country)

        fingerprint = parse_fingerprint_method(step_name)
        if fingerprint:
            profile, tier = fingerprint
            return _render_via_fingerprint(
                url, tier, profile=profile, timeout=min(timeout, 20), country=country
            )

    except Exception as exc:
        logger.warning("RENDER re-fetch failed (%s): %s", step_name, exc)
    return ""


def _render_via_browser(
    url: str,
    step_name: str,
    proxy_tier: str,
    timeout: int,
    country: Optional[str],
) -> str:
    """Fetch full HTML via Playwright.

    (The former UC Chrome / seleniumbase branch was removed when the probe
    escalation was consolidated onto CloakBrowser — ``cloak_*`` captures HTML
    inline via ``_capture_html_for_render``, so it does not need this fallback.)
    """
    config = get_proxy_config()

    if step_name.startswith("playwright_"):
        from playwright.sync_api import sync_playwright

        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]
        launch_kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
        proxy = (
            config.build_playwright_proxy(proxy_tier, country=country)
            if proxy_tier != "none"
            else None
        )
        if proxy:
            launch_kwargs["proxy"] = proxy

        pw = None
        browser = None
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            page.set_default_timeout(timeout * 1000)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            page.wait_for_timeout(2000)
            return page.content()
        finally:
            if browser:
                browser.close()
            if pw:
                pw.stop()

    return ""


_SPA_MARKERS = [
    ('#__next', 'nextjs'),
    ('__NEXT_DATA__', 'nextjs'),
    ('#__react-root', 'react'),
    ('data-reactroot', 'react'),
    ('data-reactid', 'react'),
    ('__NUXT__', 'nuxt'),
    ('#__nuxt', 'nuxt'),
    ('ng-app', 'angular'),
    ('ng-controller', 'angular'),
    ('ng-view', 'angular'),
    ('[data-v-]', 'vue'),
    ('__VUE_APP__', 'vue'),
    ('v-app', 'vue'),
]


def _detect_spa(html: str, body_text: str) -> tuple[bool, str]:
    """Detect if HTML is an SPA shell that needs JS rendering.

    Returns (is_spa, framework_name).
    """
    snippet = html[:50000]
    for marker, framework in _SPA_MARKERS:
        if marker in snippet:
            return True, framework

    if len(body_text) < 200 and len(html) > 10000:
        return True, "unknown-large-shell"

    return False, ""


def _count_item_links(html: str, base_url: str) -> Optional[int]:
    """Count PDP-ish ``<a href>`` anchors in raw listing HTML.

    [wave-48 T1] The probe's success gate is a byte floor, which a
    client-rendered shell (Astro/Algolia — job 1082 wonderbly) passes with
    zero real item anchors. This count is the yield signal the listing probe
    stamps downstream as ``listing_client_rendered``. Scoring reuses
    src.discovery's job-318-hardened PDP scorer instead of a local heuristic.

    BeautifulSoup (not a regex) is load-bearing: the escaped ``<a>`` strings
    that motivated this check live inside ``<script>`` bodies, which BS4
    correctly treats as text — a regex scan counts them and silently defeats
    the flag.

    Returns None when bs4/src.discovery is unavailable — consumers must treat
    missing as "no measurement", never as 0. Imports stay function-local per
    this module's dependency doctrine.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return None
    try:
        from src.discovery import _pdp_score
    except ImportError:
        return None

    parser = "html.parser"
    try:
        import lxml  # noqa: F401

        parser = "lxml"
    except ImportError:
        pass

    try:
        base_host = (urlparse(base_url).netloc or "").lower().removeprefix("www.")
        soup = BeautifulSoup(html or "", parser)
    except Exception:
        return None

    count = 0
    for anchor in soup.find_all("a"):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        absolute = urljoin(base_url, href)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https"):
            continue
        host = (parsed.netloc or "").lower().removeprefix("www.")
        if base_host and host and host != base_host:
            continue
        if _pdp_score(absolute) > 0:
            count += 1
    return count


# ── Reusable browser helpers (shared by /probe and /navigate) ────────────

# B1-3: graceful close used to be UNBOUNDED — browser.close()/pw.stop() are
# IPC round-trips to the driver, and a wedged driver never answers. One hung
# close holds its executor slot forever; three wedge all of /navigate (callers
# then see 408s instead of 429s) or starve the maintenance pools. Past this
# grace the whole driver tree is SIGKILLed instead — a browser being discarded
# does not need a polite goodbye.
PAGE_CLOSE_GRACE_S = float(os.environ.get("PAGE_CLOSE_GRACE_S", "10"))

# Launch-path counters for /health (the poison outage's missing visibility:
# the incident's ONLY signal was buried INFO log lines while every liveness
# gauge stayed green).
#
# [wave-33 T33-1] Poison is STATE, not a lifetime count. The old /health rule
# "degrade while lifetime poison_guard > 0" latched the service unhealthy
# forever (nothing in the stack recycles an unhealthy container) — and a
# memory-pressure launch failure whose error text merely CONTAINS the guard
# signature counted the same as a truly poisoned thread. Now:
#   - a guard event blacklists the THREAD at the CURRENT pool generation
#     (server.py's executor swap bumps the generation per pool — recycled
#     thread names must not be born-guilty);
#   - a successful launch on the thread clears its blacklist (a "poisoned"
#     thread that launches again was never truly poisoned — the 09-14 storm
#     self-cleared without a restart, which lifetime-latching cannot express);
#   - lifetime counters + a windowed event log remain as telemetry only.
_LAUNCH_HEALTH = {"ok": 0, "launch_failed": 0, "poison_guard": 0}
_LAUNCH_HEALTH_LOCK = threading.Lock()
_POISON_SIGNATURE = "inside the asyncio loop"
_POISONED_THREADS: set[tuple[str, int, str]] = set()  # (pool, generation, thread)
_POOL_GENERATIONS: dict[str, int] = {}
_POISON_EVENTS: deque = deque(maxlen=500)  # (ts, pool, thread, exc class)
_LAUNCH_EVENTS: deque = deque(maxlen=2000)  # (ts, "ok"|"failed", pool)
_LAUNCH_WINDOW_DEFAULT_S = 900.0


def _thread_pool_name(thread_name: str) -> str:
    """'navigate_0' → 'navigate'; non-numbered names → themselves."""
    head, _, tail = thread_name.rpartition("_")
    return head if tail.isdigit() and head else thread_name


def _launch_health_snapshot() -> dict:
    with _LAUNCH_HEALTH_LOCK:
        return dict(_LAUNCH_HEALTH)


def _record_poison_event(
    thread_name: Optional[str] = None, exc: Optional[BaseException] = None
) -> None:
    """Record a poison-guard event: blacklist STATE + windowed telemetry.

    Module-level seam (plan §Injectability) so tests can inject events
    without driving a real launch. The critical log lives here too — state
    and its signal must not drift apart.
    """
    name = thread_name or threading.current_thread().name
    pool = _thread_pool_name(name)
    with _LAUNCH_HEALTH_LOCK:
        gen = _POOL_GENERATIONS.setdefault(pool, 0)
        _LAUNCH_HEALTH["poison_guard"] += 1
        _POISONED_THREADS.add((pool, gen, name))
        _POISON_EVENTS.append(
            (time.time(), pool, name, type(exc).__name__ if exc is not None else "")
        )
    logger.critical(
        "launch: sync-playwright guard fired on %s (pool=%s gen=%d) — thread "
        "blacklisted for browser launches until a successful launch on it or "
        "an executor swap",
        name,
        pool,
        gen,
    )


def _note_launch_failed(exc: BaseException) -> None:
    """Bookkeep a failed launch: windowed event + lifetime counter + poison
    STATE when the failure carries the sync-API-inside-asyncio signature."""
    with _LAUNCH_HEALTH_LOCK:
        _LAUNCH_HEALTH["launch_failed"] += 1
        _LAUNCH_EVENTS.append(
            (
                time.time(),
                "failed",
                _thread_pool_name(threading.current_thread().name),
            )
        )
    if _POISON_SIGNATURE in str(exc):
        _record_poison_event(exc=exc)
    else:
        logger.warning(
            "launch failed on %s: %s: %s",
            threading.current_thread().name,
            type(exc).__name__,
            str(exc)[:150],
        )


def _note_launch_ok() -> None:
    """Bookkeep a successful launch — and clear this thread's poison
    blacklist: a live dispatcher loop just launched a browser."""
    with _LAUNCH_HEALTH_LOCK:
        _LAUNCH_HEALTH["ok"] += 1
        _LAUNCH_EVENTS.append(
            (time.time(), "ok", _thread_pool_name(threading.current_thread().name))
        )
        name = threading.current_thread().name
        pool = _thread_pool_name(name)
        _POISONED_THREADS.discard((pool, _POOL_GENERATIONS.get(pool, 0), name))


def bump_launch_generation(pool: str) -> int:
    """[T33-3 handshake] server.py calls this after rebuilding a poisoned
    executor pool: replacement threads own recycled names, so the blacklist
    must not carry over. Returns the new generation."""
    with _LAUNCH_HEALTH_LOCK:
        _POOL_GENERATIONS[pool] = _POOL_GENERATIONS.get(pool, 0) + 1
        return _POOL_GENERATIONS[pool]


def launch_poison_snapshot() -> dict:
    """Current-generation poison STATE + windowed telemetry for /health."""
    now = time.time()
    with _LAUNCH_HEALTH_LOCK:
        gens = dict(_POOL_GENERATIONS)
        poisoned = sorted(
            name
            for pool, gen, name in _POISONED_THREADS
            if gen == gens.get(pool, 0)
        )
        events_1h = sum(
            1 for ts, _p, _n, _e in _POISON_EVENTS if now - ts <= 3600.0
        )
        return {
            "poisoned_threads": poisoned,
            "generations": gens,
            "poison_events_1h": events_1h,
            "poison_guard_lifetime": _LAUNCH_HEALTH["poison_guard"],
        }


def launch_window_stats(window_s: float = _LAUNCH_WINDOW_DEFAULT_S) -> dict:
    """Windowed launch outcomes — the launch-capability signal /health's
    ``browsable`` is built from (T33-2). Lifetime counters cannot express
    'the storm self-cleared'; a window can. ``by_pool`` breaks the same
    window out per executor pool (E1 launch-failure rate per pool)."""
    cutoff = time.time() - max(0.0, float(window_s))
    with _LAUNCH_HEALTH_LOCK:
        ok = sum(1 for ts, kind, _p in _LAUNCH_EVENTS if kind == "ok" and ts >= cutoff)
        failed = sum(
            1 for ts, kind, _p in _LAUNCH_EVENTS if kind == "failed" and ts >= cutoff
        )
        by_pool: dict = {}
        for ts, kind, pool in _LAUNCH_EVENTS:
            if ts < cutoff:
                continue
            slot = by_pool.setdefault(pool, {"ok": 0, "failed": 0})
            slot[kind] += 1
    return {"ok": ok, "failed": failed, "window_s": float(window_s), "by_pool": by_pool}


class _PageContext:
    """Ephemeral browser + page launched by :func:`_launch_page`.

    Holds everything the caller needs to drive the page and tear it down.
    """

    __slots__ = ("page", "browser", "pw", "stealth_used", "method", "root_pid")

    def __init__(
        self, page, browser, pw, stealth_used: bool, method: str, root_pid=None
    ):
        self.page = page
        self.browser = browser
        self.pw = pw  # sync_playwright() handle (Playwright only); None for cloak
        self.stealth_used = stealth_used
        self.method = method  # "playwright" | "cloak"
        # [wave-33 T33-4] driver root PID (same attribution _hard_kill_partial_
        # launch trusts) — the per-call registry kills THIS tree on caller
        # timeout; None = unattributable (orphan killer owns it).
        self.root_pid = root_pid

    def _graceful_close(self) -> None:
        """Best-effort polite teardown. MUST run on the session thread.

        Playwright sync objects are bound to the greenlet of the thread that
        created them — calling browser.close()/pw.stop() from any other thread
        raises greenlet.error (cannot switch to a different thread). This used
        to run on a dedicated close-worker thread: the error was swallowed by
        the bare excepts, the dispatcher greenlet stayed suspended inside its
        run loop on the creating thread, and that thread's running-loop marker
        never cleared — every later sync_playwright().start() on it died
        instantly with "using Playwright Sync API inside the asyncio loop"
        (prod 2026-09-02/03: both PROBE_EXECUTOR threads poisoned this way;
        every browser rung of /probe, /render and /probe-single returned None
        in ~1ms while all liveness gauges stayed green).
        """
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception as exc:
                logger.warning(
                    "_PageContext.close: browser.close() failed: %s: %s",
                    type(exc).__name__,
                    str(exc)[:150],
                )
        if self.pw is not None:
            try:
                self.pw.stop()
            except Exception as exc:
                logger.warning(
                    "_PageContext.close: pw.stop() failed: %s: %s — if this is "
                    "greenlet.error, the session thread has a leaked dispatcher "
                    "loop and is poisoned for future launches",
                    type(exc).__name__,
                    str(exc)[:150],
                )

    def close(self) -> None:
        """Close the browser and stop the playwright driver — BOUNDED, idempotent.

        The graceful teardown runs INLINE on the calling thread (see
        :meth:`_graceful_close` for why it must). The bound comes from a
        watchdog instead of a worker thread: if teardown exceeds
        PAGE_CLOSE_GRACE_S, the driver tree is SIGKILLed, which unblocks the
        inline close (dead transport → close()/stop() return) — the kill
        replaces nothing, it just ends the hang.
        """
        if self.browser is None and self.pw is None:
            return
        closed = threading.Event()

        def _kill_watchdog() -> None:
            if not closed.wait(PAGE_CLOSE_GRACE_S):
                killed = 0
                for holder in (self.browser, self.pw):
                    if holder is None:
                        continue
                    pid = _playwright_driver_pid(holder)
                    if pid:
                        killed += _hard_kill_tree(pid)
                if killed:
                    logger.warning(
                        "_PageContext.close: graceful close exceeded %.0fs — "
                        "SIGKILLed %d process(es) under the driver tree to unblock",
                        PAGE_CLOSE_GRACE_S,
                        killed,
                    )

        watchdog = threading.Thread(
            target=_kill_watchdog, name="page-context-close-watchdog", daemon=True
        )
        watchdog.start()
        try:
            self._graceful_close()
        finally:
            closed.set()
            self.browser = None
            self.pw = None


def _proc_child_pids(pid: int) -> set[int]:
    """Direct children of pid via /proc (Linux). Empty on any failure.

    Local copy of server.py's ``_proc_children`` reader — probe.py must not
    import server.py (it owns the FastAPI app); the reader is 10 lines.
    """
    kids: set[int] = set()
    try:
        for tid in os.listdir(f"/proc/{pid}/task"):
            try:
                with open(f"/proc/{pid}/task/{tid}/children") as fh:
                    kids.update(int(x) for x in fh.read().split())
            except OSError:
                continue
    except OSError:
        pass
    return kids


def _hard_kill_tree(root_pid: int, _list_children=_proc_child_pids) -> int:
    """SIGKILL ``root_pid`` and every descendant (via /proc children BFS).

    Returns the number of processes signalled. Depth-bounded (Chrome trees are
    shallow); per-PID kills only — never a process group, because the
    playwright driver is spawned WITHOUT its own session and shares uvicorn's
    group (killpg there would suicide the service). Anything that escapes
    (race, vanished /proc entry) is the orphan killer's job.
    """
    signalled = 0
    seen: set[int] = set()
    frontier = [root_pid]
    for _ in range(32):
        if not frontier:
            break
        nxt: list[int] = []
        for pid in frontier:
            if pid in seen:
                continue
            seen.add(pid)
            try:
                os.kill(pid, signal.SIGKILL)
                signalled += 1
            except (ProcessLookupError, PermissionError):
                pass
            nxt.extend(_list_children(pid))
        frontier = nxt
    return signalled


def _playwright_driver_pid(obj) -> Optional[int]:
    """Best-effort PID of the playwright node driver behind a Playwright
    handle or a sync Browser. Private-API shapes are guarded — returns None
    if the layout ever changes (the leak then reverts to the orphan-killer
    backstop instead of killing the wrong process)."""
    for chain in (
        lambda o: o._transport,  # Playwright handle (sync_playwright().start())
        lambda o: o._impl_obj._connection._transport,  # sync Browser
        lambda o: o._connection._transport,  # impl Browser
    ):
        try:
            return chain(obj)._proc.pid
        except AttributeError:
            continue
    return None


def _hard_kill_partial_launch(browser=None, pw=None) -> None:
    """W1: hard-kill the half-built resources of a failed ``_launch_page``.

    Without this, a launch that raises between driver-start and page-ready
    leaks the node driver AND its whole Chrome tree (prod: failed launches
    under memory pressure deepened the pressure → next launch failed → doom
    loop). The caller's ``finally`` closes a still-None context and can't help.

    SIGKILL, never a graceful ``browser.close()``/``pw.stop()``: launch
    failures happen under exactly the memory pressure this guards against,
    where the driver may be unresponsive — a blocking close would hold a
    NAVIGATE executor slot (three such hangs wedge all three threads and
    callers see 408s instead of 429s). The tree is being discarded; kill it.
    (The CALLER unwinds the sync context inline right after — see the
    pw.stop() in _launch_page's except: killing the driver makes that stop
    return immediately, so both goals are met.)
    """
    roots: list[tuple[str, int]] = []
    if pw is not None:
        pid = _playwright_driver_pid(pw)
        if pid:
            roots.append(("playwright driver", pid))
    elif browser is not None:  # cloak path: no pw handle; driver behind browser
        pid = _playwright_driver_pid(browser)
        if pid:
            roots.append(("cloak browser driver", pid))
    if not roots:
        logger.warning(
            "launch failed and no driver PID could be attributed — leaving "
            "cleanup to the orphan killer"
        )
        return
    for label, pid in roots:
        killed = _hard_kill_tree(pid)
        logger.warning(
            "launch failed: SIGKILLed %d process(es) under %s (PID %d)",
            killed,
            label,
            pid,
        )


# B1-7: resource-hygiene flags for ephemeral browsers. Cloak launches passed
# NO flags at all: Chromium defaults its shared memory to /dev/shm, so every
# cloak browser's tmpfs counted against the container cgroup AND against the
# gauge that gates /navigate — part of the chronic "80% memory" plateau was
# shm, not heap. breakpad off drops the crashpad handler overhead. Applied
# where we control the arg list; for cloakbrowser.launch() the kwarg is
# signature-checked first (guessing an unsupported kwarg would TypeError
# every cloak launch).
HYGIENE_ARGS = ["--disable-dev-shm-usage", "--disable-breakpad"]
_CLOAK_ARGS_OK: Optional[bool] = None


def _cloak_accepts_args(cloak_launch) -> bool:
    """One-time capability probe of the installed cloakbrowser.launch."""
    global _CLOAK_ARGS_OK
    if _CLOAK_ARGS_OK is None:
        try:
            import inspect

            _CLOAK_ARGS_OK = "args" in inspect.signature(cloak_launch).parameters
        except (TypeError, ValueError):
            _CLOAK_ARGS_OK = False
        if not _CLOAK_ARGS_OK:
            logger.info("cloakbrowser.launch does not accept args= — hygiene flags skipped")
    return _CLOAK_ARGS_OK


def _launch_page(
    method: str = "auto",
    proxy_tier: str = "none",
    country: Optional[str] = None,
    stealth: str = "auto",
    timeout: int = 60,
) -> _PageContext:
    """Launch an ephemeral browser + page for a single operation.

    ``method`` / ``stealth`` resolve as:
      - stealth="cloak" or method="cloak" → CloakBrowser direct launch
      - otherwise → vanilla Playwright Chromium

    Returns a :class:`_PageContext`. Caller MUST ``.close()`` it (usually in a
    ``finally``). The cloak path calls ``cloakbrowser.launch()`` directly — it
    does NOT rely on the ``.pth`` global monkeypatch.

    Both launch sequences are wrapped: a failure between driver-start and
    page-ready hard-kills the partial driver/Chrome tree before re-raising
    (see :func:`_hard_kill_partial_launch`).
    """
    config = get_proxy_config()

    if method == "auto":
        method = "cloak" if stealth == "cloak" else "playwright"

    if method not in ("playwright", "cloak"):
        raise ValueError(
            f"_launch_page unsupported method: {method!r} (use 'playwright' or 'cloak')"
        )

    if method == "cloak":
        from cloakbrowser import launch as cloak_launch

        launch_kwargs: dict[str, Any] = {"headless": True}
        if _cloak_accepts_args(cloak_launch):
            launch_kwargs["args"] = list(HYGIENE_ARGS)
        proxy = (
            config.build_proxy_url(proxy_tier, country=country)
            if proxy_tier != "none"
            else None
        )
        if proxy:
            launch_kwargs["proxy"] = proxy
        browser = None
        try:
            browser = cloak_launch(**launch_kwargs)
            page = browser.new_page()
            page.set_default_timeout(timeout * 1000)
        except Exception as exc:
            _note_launch_failed(exc)
            _hard_kill_partial_launch(browser=browser)
            raise
        _note_launch_ok()
        return _PageContext(
            page,
            browser,
            pw=None,
            stealth_used=True,
            method="cloak",
            root_pid=_playwright_driver_pid(browser) if browser is not None else None,
        )

    # default: vanilla Playwright
    from playwright.sync_api import sync_playwright

    launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-breakpad"]
    launch_kwargs = {"headless": True, "args": launch_args}
    proxy = (
        config.build_playwright_proxy(proxy_tier, country=country)
        if proxy_tier != "none"
        else None
    )
    if proxy:
        launch_kwargs["proxy"] = proxy
    pw = None
    browser = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(**launch_kwargs)
        page = browser.new_page()
        page.set_default_timeout(timeout * 1000)
    except Exception as exc:
        _note_launch_failed(exc)
        _hard_kill_partial_launch(browser=browser, pw=pw)
        # W1 kills the driver TREE; the sync CONTEXT must still be unwound
        # inline (same thread — greenlet-safe) or its suspended dispatcher
        # loop poisons this executor thread forever (the 09-02 prod outage:
        # one real failed launch → every later launch on that thread died
        # with the sync-API-inside-asyncio guard in ~1ms). With the driver
        # dead, stop() cannot hang on protocol round-trips — the transport
        # is already EOF.
        if pw is not None:
            try:
                pw.stop()
            except Exception as stop_exc:
                logger.warning(
                    "launch failure cleanup: pw.stop() failed: %s: %s",
                    type(stop_exc).__name__,
                    str(stop_exc)[:150],
                )
        raise
    _note_launch_ok()
    return _PageContext(
        page,
        browser,
        pw=pw,
        stealth_used=False,
        method="playwright",
        root_pid=_playwright_driver_pid(pw) if pw is not None else None,
    )


def _extract_page_data(
    page,
    extract_selectors: Optional[dict[str, str]] = None,
    return_what: str = "all",
    max_html: int = 2_000_000,
) -> dict[str, Any]:
    """Extract HTML and/or selector data from a Playwright ``page``.

    Always captures ``page.content()`` (needed for block classification); the
    full HTML is only included in the returned dict when ``return_what`` asks
    for it — the caller decides whether to ship it in the HTTP response.

    ``return_what``: ``"all"`` | ``"html"`` | ``"data"`` | ``"none"``.
    ``extract_selectors``: ``{name: css_selector}`` → collected as
    ``{name: [{"text": str, "href": str}, ...]}``.

    Returns ``{"html", "html_truncated", "data"}``.

    ``html`` is ALWAYS populated (needed for block classification downstream).
    The caller decides whether to include it in its HTTP response based on
    ``return_what`` (filter when it is not in ``("all", "html")``).
    """
    try:
        html = page.content()
    except Exception as exc:
        logger.info("extract page.content() failed: %s", exc)
        html = ""

    truncated = len(html) > max_html
    html_out = html[:max_html] if truncated else html

    result: dict[str, Any] = {
        "html": html_out,
        "html_truncated": truncated,
        "data": {},
    }

    if return_what in ("all", "data") and extract_selectors:
        data: dict[str, list[dict[str, str]]] = {}
        for name, selector in extract_selectors.items():
            items: list[dict[str, str]] = []
            try:
                elements = page.query_selector_all(selector)
                for el in elements:
                    text = ""
                    try:
                        text = (el.inner_text() or "").strip()
                    except Exception:
                        try:
                            text = (el.text_content() or "").strip()
                        except Exception:
                            pass
                    href = ""
                    try:
                        href = el.get_attribute("href") or ""
                    except Exception:
                        pass
                    items.append({"text": text, "href": href})
            except Exception as exc:
                logger.debug("selector %r (%s) failed: %s", name, selector, exc)
            data[name] = items
        result["data"] = data

    return result


def _classify_block(html: str, status_code: int = 0) -> Optional[str]:
    """Classify a page's block state.

    Returns one of ``"antibot"``, ``"captcha"``, ``"empty"``, or ``None`` (page
    looks OK). Reuses :func:`src.page_analysis.is_blocked` for keyword matching.
    """
    if not html or len(html) < 200:
        return "empty"
    snippet = html[:5000]
    if is_blocked(snippet):
        lower = snippet.lower()
        captcha_markers = (
            "cf-browser-verification",
            "please complete the security check",
            "are you a robot",
            "please verify you are a human",
            "checking your browser",
            "just a moment",
            "captcha",
        )
        if any(m in lower for m in captcha_markers):
            return "captcha"
        return "antibot"
    if status_code in (401, 403, 429, 503):
        return "antibot"
    return None


# ── [wave-91] uc rung block classification ─────────────────────────────────
# The shared ``_classify_block`` borrows ``src.page_analysis.BLOCK_PATTERNS``
# whose generic substrings ("please enable javascript" noscript tags,
# "blocked" CSP/JS strings, "referenceerror") sit in the head of healthy
# e-commerce pages: the yeti.com E2E run fetched the FULL 185417-byte PDP
# (byte-identical to the W91-12 spike) and the borrowed classifier rejected
# it ``block=antibot``. The uc rung classifies PX-class challenge markers
# anywhere (zero hits on the real content page — spike-validated marker
# set), while generic markers apply only to SMALL pages, because a real
# challenge/interstitial page is tiny and real content is not.
_UC_CHALLENGE_MARKERS = (
    "px-captcha",
    "press & hold",
    "press and hold",
    "human challenge",
    "access denied",
    "access-denied",
    "request blocked",
    "client side authentication",
    "unusual traffic",
    "are you a robot",
    "please verify you are a human",
    "akamai bot manager",
)
_UC_SMALL_PAGE_BYTES = 50_000


def _classify_uc_block(html: str) -> Optional[str]:
    """Classify block state for the uc rung (content-aware).

    Same contract as :func:`_classify_block` minus ``status_code`` (selenium
    has no response object) and minus the generic-substring false positives
    on large real content pages (see comment above).
    """
    if not html or len(html) < 200:
        return "empty"
    lower = html.lower()
    if "px-captcha" in lower or "press & hold" in lower or "press and hold" in lower:
        return "captcha"
    if any(m in lower for m in _UC_CHALLENGE_MARKERS):
        return "antibot"
    if len(html) < _UC_SMALL_PAGE_BYTES:
        if "captcha" in lower:
            return "captcha"
        if is_blocked(html):
            return "antibot"
    return None


def _direct_http_fetch_once(
    url: str, timeout: int = 15, proxy_tier: str = "none", country: Optional[str] = None
) -> Optional[dict]:
    """ONE direct-HTTP fetch + the rung's own gate → its own single-shot
    dict (wave-92: the per-fetch unit of the sustain loop)."""
    try:
        import httpx

        from src.page_analysis import get_user_agent

        config = get_proxy_config()
        proxy_url = config.build_proxy_url(proxy_tier, country=country) if proxy_tier != "none" else None

        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            proxy=proxy_url,
            headers={"User-Agent": get_user_agent()},
        ) as client:
            resp = client.get(url)
        html = resp.text
        _capture_html_for_render(html)
        blocked = is_blocked(html[:5000])
        jsonld = extract_jsonld(html)
        meta = extract_meta_tags(html)
        title = extract_title(html)

        body_text = _extract_body_text(html)

        # [wave-15 3.1] Akamai detection on EVERY tier — the none-only gate
        # meant a datacenter/residential rung that got Akamai-blocked was
        # misreported as a generic failure, so the bypass never fired and the
        # caller never learned the block was Akamai.
        if _detect_akamai(html, resp.status_code):
            method_name = f"direct_http_{proxy_tier}" if proxy_tier != "none" else "direct_http"
            return {
                "success": False,
                "method": method_name,
                "proxy_tier": proxy_tier,
                "status_code": resp.status_code,
                "title": title,
                "body_length": len(html),
                "needs_browser": True,
                "blocked": True,
                "needs_akamai_bypass": True,
                "jsonld": jsonld,
                "meta": meta,
                "selector_results": "Skipped — Akamai detected",
                "error": "Akamai Bot Manager detected",
            }

        # [wave-21 T4] Success requires a 2xx: styled ~1MB 404 pages
        # (michaelhill/marimekko, local e2e 335/336) used to pass this gate
        # on size alone, poisoning the probe cache with a dead seed.
        has_meaningful_content = (
            200 <= resp.status_code < 300 and len(html) > 2000 and not blocked
        )
        has_price_in_jsonld = any(has_price(block) for block in jsonld)

        spa_detected, spa_framework = _detect_spa(html, body_text)

        method_name = f"direct_http_{proxy_tier}" if proxy_tier != "none" else "direct_http"

        if has_meaningful_content:
            selector_results = "Skipped — direct HTTP"
            needs_browser = not has_price_in_jsonld and len(jsonld) == 0

            if spa_detected:
                needs_browser = True
                selector_results = f"SPA detected ({spa_framework}) — JS rendering required"

            return {
                "success": True,
                "method": method_name,
                "proxy_tier": proxy_tier,
                "status_code": resp.status_code,
                "title": title,
                "body_length": len(html),
                "body_text": body_text,
                "needs_browser": needs_browser,
                "blocked": False,
                "jsonld": jsonld,
                "meta": meta,
                "selector_results": selector_results,
                "error": "",
                "spa_detected": spa_detected,
                "spa_framework": spa_framework,
                # [wave-48 T1] yield signal — PDP-ish anchors in the non-JS
                # HTML. 0 on a content-rich shell = client-rendered listing.
                "item_link_count": _count_item_links(html, url),
            }

        # [wave-21 T4] Fetched-but-rejected returns a dict (not None) so the
        # escalation ladder can see the STATUS — a 404/5xx miss must reach
        # probe_tools' terminal not_found verdict (wave-21 T5). None stays
        # reserved for transport-level failure ("rung unavailable").
        return {
            "success": False,
            "method": method_name,
            "proxy_tier": proxy_tier,
            "status_code": resp.status_code,
            "title": title,
            "body_length": len(html),
            "body_text": body_text,
            "needs_browser": True,
            "blocked": False,
            "jsonld": jsonld,
            "meta": meta,
            "selector_results": "Skipped — page blocked, empty or non-2xx",
            "error": f"fetch rejected (status {resp.status_code})",
        }

    except Exception as exc:
        logger.info("Direct HTTP (%s) failed: %s", proxy_tier, exc)
        return None


def _try_direct_http(url: str, timeout: int = 15, proxy_tier: str = "none", country: Optional[str] = None) -> Optional[dict]:
    """Probe via plain HTTP — one fetch + [wave-92] sustained verification.

    A GOOD declaration requires the rung to SUSTAIN: N total fetches (default
    3 incl. the initial), each re-applying this rung's own single-shot gate
    verbatim (2xx + >2000 bytes + not ``is_blocked(html[:5000])`` — no new
    detector). Verify-on-success-only: a rung failing its initial gate pays
    ZERO extra fetches. ``SCRAPER_PROBE_SUSTAIN=0`` → single-shot, byte for
    byte today's behavior.
    """
    started = time.monotonic()
    result = _direct_http_fetch_once(url, timeout=timeout, proxy_tier=proxy_tier, country=country)
    if (
        result is not None
        and result.get("success")
        and sustained_probe_enabled()
        and _sustain_count() >= 2
    ):
        return _sustained_verify(
            lambda fetch_timeout: _direct_http_fetch_once(
                url, timeout=fetch_timeout, proxy_tier=proxy_tier, country=country
            ),
            initial=result,
            initial_status=int(result.get("status_code") or 0),
            initial_elapsed_s=time.monotonic() - started,
            rung_started_mono=started,
            rung_timeout=timeout,
            # this rung's own block signal, verbatim (its gate IS
            # is_blocked(html[:5000]) — nothing new here).
            classify_measured_block=lambda html, status: (
                "antibot" if is_blocked(html[:5000]) else None
            ),
        )
    return result


def _fingerprint_session(
    profile: str,
    proxy_url: Optional[str],
    timeout: int,
):
    """Build a curl_cffi session impersonating ``profile``.

    Split out so both the probe step and the render re-fetch share one
    construction site (and one place to learn about a curl_cffi API change).
    Import is inside the function: curl_cffi is a browser-image dependency and
    probe.py must stay importable where it is not installed.
    """
    from curl_cffi import requests as curl_requests

    # NOTE: no explicit User-Agent here. The impersonated TLS handshake is only
    # coherent with curl_cffi's own matching header set (``default_headers``);
    # stamping src.page_analysis.get_user_agent() on top would pair one
    # browser's JA3 with another's UA — the mismatch this rung exists to avoid.
    kwargs: dict[str, Any] = {"impersonate": profile, "timeout": timeout}
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return curl_requests.Session(**kwargs)


def _fingerprint_fetch_once(
    url: str,
    proxy_tier: str = "none",
    profile: str = "chrome",
    timeout: int = 20,
    country: Optional[str] = None,
) -> Optional[dict]:
    """ONE curl_cffi fetch + the rung's own gate → its own single-shot dict
    (wave-92: the per-fetch unit of the sustain loop).

    Returns ``None`` only when the library itself is unavailable or the
    fetch raised (transport); a fetched-but-rejected page returns
    ``success=False`` so the escalation log records why the rung failed.
    """
    method_name = f"{FINGERPRINT_METHOD_PREFIX}{profile}_{proxy_tier}"
    try:
        config = get_proxy_config()
        proxy_url = (
            config.build_proxy_url(proxy_tier, country=country)
            if proxy_tier != "none"
            else None
        )
    except Exception as exc:
        logger.info("Fingerprint (%s) setup failed: %s", method_name, exc)
        return None

    # Fresh Session per attempt: curl_cffi keeps connection + cookie state on
    # the session, and a profile that was just challenged must not hand that
    # state to the next profile.
    try:
        with _fingerprint_session(profile, proxy_url, timeout) as session:
            resp = session.get(url, timeout=timeout)
    except Exception as exc:
        logger.info("Fingerprint (%s) failed: %s", method_name, exc)
        return None

    status_code = resp.status_code
    html = resp.text or ""
    _capture_html_for_render(html)
    blocked = is_blocked(html[:5000])
    jsonld = extract_jsonld(html)
    meta = extract_meta_tags(html)
    title = extract_title(html)
    body_text = _extract_body_text(html)

    block_class = _classify_block(html, status_code)
    # [wave-21 T4] 2xx gate — same rationale as _try_direct_http.
    has_content = (
        200 <= status_code < 300 and len(html) > 2000 and block_class is None
    )

    if has_content:
        has_price_in_jsonld = any(has_price(block) for block in jsonld)
        needs_browser = not has_price_in_jsonld and len(jsonld) == 0
        spa_detected, spa_framework = _detect_spa(html, body_text)
        if spa_detected:
            needs_browser = True
            selector_results = f"SPA detected ({spa_framework}) — JS rendering required"
        else:
            selector_results = "Skipped — fingerprint HTTP"

        return {
            "success": True,
            "method": method_name,
            "proxy_tier": proxy_tier,
            "status_code": status_code,
            "title": title,
            "body_length": len(html),
            "body_text": body_text,
            "needs_browser": needs_browser,
            "blocked": False,
            "jsonld": jsonld,
            "meta": meta,
            "selector_results": selector_results,
            "error": "",
            "spa_detected": spa_detected,
            "spa_framework": spa_framework,
            # [wave-48 T1] yield signal — same contract as _try_direct_http.
            "item_link_count": _count_item_links(html, url),
            "fingerprint_profile": profile,
        }

    logger.info(
        "Fingerprint (%s) rejected: status=%s bytes=%d block=%s/%s",
        method_name, status_code, len(html), block_class, blocked,
    )
    return {
        "success": False,
        "method": method_name,
        "proxy_tier": proxy_tier,
        "status_code": status_code,
        "title": title,
        "body_length": len(html),
        "body_text": body_text,
        "needs_browser": True,
        # [wave-21 T4] honest blocked: a 404/5xx rejection is a miss, not a
        # block — only a classified challenge/block shape is.
        "blocked": block_class is not None,
        # Deliberately NOT ``needs_akamai_bypass``: this is an early, cheap
        # rung — tripping the cloak bypass here would also stop the ladder
        # before the (untried) datacenter/residential tiers.
        "jsonld": jsonld,
        "meta": meta,
        "selector_results": "Skipped — page blocked, empty or challenge-shaped",
        "error": f"fingerprint fetch rejected (block={block_class or 'unknown'})",
        "fingerprint_profile": profile,
    }


def _try_fingerprint(
    url: str,
    proxy_tier: str = "none",
    profile: str = "chrome",
    timeout: int = 20,
    country: Optional[str] = None,
) -> Optional[dict]:
    """Probe via curl_cffi browser-TLS impersonation (HTTP client, NOT a browser).

    Sits after the plain-HTTP step in each proxy tier (see
    :func:`active_escalation_steps`). Deliberately a *profile sub-ladder*
    rather than a single impersonate value — a fresh Session per profile, each
    attempt individually guarded, so one raising profile (unknown alias, TLS
    negotiation failure) returns instead of killing the step.

    Success uses the same bar as the neighbouring steps: a real status plus
    meaningful content (:func:`_classify_block` + the 2000-byte floor). A 200
    whose body is a tiny challenge page is a FAIL here just as it is for
    ``direct_http``.

    [wave-92] A GOOD declaration requires the rung to SUSTAIN: N total
    fetches (default 3 incl. the initial), each re-applying this rung's own
    structured classifier verbatim (``_classify_block`` + the 2000-byte
    floor — the defect rungs fingerprint_chrome_none/residential are
    precisely this class, jobs 2425/2427). Verify-on-success-only; the kill
    switch restores single-shot byte for byte. The rung's single-shot dicts
    deliberately carry NO ``needs_akamai_bypass``; the one exception is a
    mid-sustain measured block, where the driver copies
    ``_detect_akamai(failing fetch)`` per plan §3c.
    """
    started = time.monotonic()
    result = _fingerprint_fetch_once(
        url, proxy_tier, profile=profile, timeout=timeout, country=country
    )
    if (
        result is not None
        and result.get("success")
        and sustained_probe_enabled()
        and _sustain_count() >= 2
    ):
        return _sustained_verify(
            lambda fetch_timeout: _fingerprint_fetch_once(
                url, proxy_tier, profile=profile, timeout=fetch_timeout,
                country=country,
            ),
            initial=result,
            initial_status=int(result.get("status_code") or 0),
            initial_elapsed_s=time.monotonic() - started,
            rung_started_mono=started,
            rung_timeout=timeout,
            # the rung's OWN structured classifier, verbatim per fetch.
            classify_measured_block=_classify_block,
            extras={"fingerprint_profile": profile},
        )
    return result


def _extract_body_text(html: str, limit: int = 1500) -> str:
    """Visible text of ``<body>`` (first ``limit`` chars), '' if unavailable.

    Shared by the HTTP-flavoured probe steps so their ``body_text`` payload
    (which feeds the downstream captcha/LLM checks) has one implementation.
    """
    if len(html) <= 500:
        return ""
    import re as _re

    match = _re.search(r"<body[^>]*>(.*?)</body>", html, _re.DOTALL | _re.IGNORECASE)
    if not match:
        return ""
    text = _re.sub(r"<[^>]+>", " ", match.group(1))
    return _re.sub(r"\s+", " ", text).strip()[:limit]


def _render_via_fingerprint(
    url: str,
    proxy_tier: str,
    profile: str = "chrome",
    timeout: int = 20,
    country: Optional[str] = None,
) -> str:
    """Full-HTML re-fetch for a ``fingerprint_*`` step (render_page fallback).

    ``_try_fingerprint`` already captures the HTML inline, so this normally
    never runs — it exists so a caller that reaches :func:`_refetch_html`
    with a fingerprint method still gets content instead of ''.
    """
    try:
        config = get_proxy_config()
        proxy_url = (
            config.build_proxy_url(proxy_tier, country=country)
            if proxy_tier != "none"
            else None
        )
        with _fingerprint_session(profile, proxy_url, timeout) as session:
            resp = session.get(url, timeout=timeout)
        return resp.text or ""
    except Exception as exc:
        logger.warning(
            "RENDER re-fetch failed (%s_%s): %s", profile, proxy_tier, exc
        )
    return ""


def _safe_page_content(page, attempts: int = 3, wait_ms: int = 1500) -> str:
    """``page.content()`` that survives an in-flight navigation.

    Redirect chains (locale rewrites, consent walls, tracking hops) keep
    navigating after ``goto(domcontentloaded)`` returns; a ``page.content()``
    issued mid-commit raises "Unable to retrieve content because the page is
    navigating" — and the probe rung treated that raise as a hard block,
    recording pages that a patient fetch opens fine as blocked (prod crocs
    listing: every cloak rung false-blocked this way). Waits out the commit
    and re-reads, bounded; returns "" only when every attempt raised, so the
    caller's blocked/empty classification still runs on real evidence.
    """
    for attempt in range(max(1, attempts)):
        try:
            page.wait_for_load_state("load", timeout=wait_ms)
        except Exception:
            pass  # load event is best-effort; content() below is the real read
        try:
            return page.content()
        except Exception as exc:
            logger.info(
                "page.content() race (attempt %d/%d): %s",
                attempt + 1, attempts, str(exc)[:120],
            )
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                pass
    return ""


# Bounded challenge/hydration settle: ~9.5s of extra patience, spent only when
# the page still looks blocked or empty (healthy pages return immediately).
_CHALLENGE_SETTLE_STEPS_MS = (2500, 3000, 4000)


def _settle_past_challenge(page) -> str:
    """Read page HTML once it stops looking like a challenge/empty shell.

    Anti-bot interstitials (Cloudflare managed challenge) and JS hydration
    often resolve seconds after domcontentloaded; a flat 2s snapshot reads the
    challenge page and the rung reports the site blocked even though a patient
    fetch opens it (prod crocs listing: cloak rungs flip-flopped
    success/blocked across identical calls purely on challenge timing).
    Polls bounded: returns as soon as content passes the blocked test with
    real length; otherwise keeps the LAST read so a persistent challenge
    still classifies as blocked — honestly, on settled evidence.
    """
    html = _safe_page_content(page)
    for step_ms in _CHALLENGE_SETTLE_STEPS_MS:
        if len(html) > 2000 and not is_blocked(html[:5000]):
            return html
        try:
            page.wait_for_timeout(step_ms)
        except Exception:
            pass
        html = _safe_page_content(page)
    return html


def _safe_title(page) -> str:
    """``page.title()`` under the same navigation race (same raise class)."""
    for _ in range(2):
        try:
            return page.title() or ""
        except Exception:
            try:
                page.wait_for_timeout(800)
            except Exception:
                pass
    return ""


def _browser_fetch_on_page(
    ctx,
    url: str,
    timeout: float,
    method_name: str,
    proxy_tier: str,
    needs_stealth: bool,
) -> dict:
    """ONE goto + settle + the browser rungs' OWN gate → their own
    single-shot dict (wave-92: the per-fetch unit of the sustain loop — the
    caller owns the ctx lifecycle; a dead ctx raises to the driver as a
    transport failure). The initial fetch and every refetch run the exact
    same code path. """
    page = ctx.page

    resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
    page.wait_for_timeout(2000)

    html = _settle_past_challenge(page)
    _capture_html_for_render(html)
    title = _safe_title(page)
    blocked = is_blocked(html[:5000])
    jsonld = extract_jsonld(html)
    meta = extract_meta_tags(html)
    status_code = resp.status if resp else 0

    body_text = ""
    try:
        body_text = page.evaluate("() => document.body?.innerText?.substring(0, 1500) || ''")[:1500]
    except Exception:
        pass

    # [wave-21 T4] 2xx gate — same rationale as _try_direct_http.
    has_content = (
        200 <= status_code < 300 and len(html) > 2000 and not blocked
    )
    if has_content:
        from src.page_analysis import run_selector_tests

        selector_results = run_selector_tests(page)
        payload = {
            "success": True,
            "method": method_name,
            "proxy_tier": proxy_tier,
            "status_code": status_code,
            "title": title[:200],
            "body_length": len(html),
            "body_text": body_text,
            "needs_browser": True,
            "blocked": False,
            "jsonld": jsonld,
            "meta": meta,
            "selector_results": selector_results,
            "error": "",
        }
        if needs_stealth:
            payload["needs_stealth"] = True
        return payload

    payload = {
        "success": False,
        "method": method_name,
        "proxy_tier": proxy_tier,
        "status_code": status_code,
        "title": title[:200],
        "body_length": len(html),
        "body_text": body_text,
        "needs_browser": True,
        # [wave-21 T4] honest blocked — a 404/5xx miss is not a block.
        "blocked": blocked,
        "needs_akamai_bypass": _detect_akamai(html, status_code),
        "jsonld": jsonld,
        "meta": meta,
        "selector_results": "Skipped — page blocked or empty",
        "error": "Page blocked or empty content",
    }
    if needs_stealth:
        payload["needs_stealth"] = True
    return payload


def _try_playwright(
    url: str,
    proxy_tier: str,
    timeout: int = 25,
    country: Optional[str] = None,
    launch_hook=None,
) -> Optional[dict]:
    """Probe via ephemeral Playwright Chrome — one launch + [wave-92]
    sustained verification.

    The sustain REUSES the ctx (ONE launch, N gotos): the job's generated
    navigation scraper crawls sustained from ONE browser session (launch
    once, paginate) — "one session gets N pages" is exactly the operational
    pattern PX rate-limits, so it is the strongest end-to-end claim. A ctx
    death mid-sequence IS a sustained failure and fails the tier honestly
    (transport). Verify-on-success-only; kill switch → single-shot.
    """
    ctx = None
    started = time.monotonic()
    try:
        ctx = _launch_page(method="playwright", proxy_tier=proxy_tier, country=country, stealth="none", timeout=timeout)
        if launch_hook is not None:
            try:
                launch_hook(ctx)
            except Exception as hook_exc:
                logger.warning("launch_hook failed: %s: %s", type(hook_exc).__name__, str(hook_exc)[:120])
        method_name = f"playwright_{proxy_tier}"
        result = _browser_fetch_on_page(
            ctx, url, timeout, method_name, proxy_tier, needs_stealth=False
        )
        if (
            result.get("success")
            and sustained_probe_enabled()
            and _sustain_count() >= 2
        ):
            return _sustained_verify(
                lambda fetch_timeout: _browser_fetch_on_page(
                    ctx, url, fetch_timeout, method_name, proxy_tier,
                    needs_stealth=False,
                ),
                initial=result,
                initial_status=int(result.get("status_code") or 0),
                initial_elapsed_s=time.monotonic() - started,
                rung_started_mono=started,
                rung_timeout=timeout,
                # this rung's own block signal, verbatim (its gate IS
                # is_blocked(html[:5000]) — nothing new here).
                classify_measured_block=lambda html, status: (
                    "antibot" if is_blocked(html[:5000]) else None
                ),
            )
        return result

    except Exception as exc:
        logger.info("Playwright (%s) failed: %s", proxy_tier, exc)
        return None
    finally:
        if ctx:
            ctx.close()


def _try_cloak(
    url: str,
    proxy_tier: str,
    timeout: int = 40,
    country: Optional[str] = None,
    launch_hook=None,
) -> Optional[dict]:
    """Probe with CloakBrowser — a stealth Chromium with C++-level fingerprint
    patches that defeats Akamai/anti-bot where vanilla Playwright and UC mode fail.
    Mirror of ``_try_playwright`` but drives cloak's stealth binary directly
    via :func:`_launch_page` (Option 2 — NOT the ``.pth`` monkeypatch).

    [wave-92] sustained verification with ctx reuse, same model as
    ``_try_playwright`` (ONE launch, N gotos — the crawl model of the
    generated navigation scrapers)."""
    ctx = None
    started = time.monotonic()
    try:
        ctx = _launch_page(method="cloak", proxy_tier=proxy_tier, country=country, stealth="cloak", timeout=timeout)
        if launch_hook is not None:
            try:
                launch_hook(ctx)
            except Exception as hook_exc:
                logger.warning("launch_hook failed: %s: %s", type(hook_exc).__name__, str(hook_exc)[:120])
        method_name = f"cloak_{proxy_tier}"
        result = _browser_fetch_on_page(
            ctx, url, timeout, method_name, proxy_tier, needs_stealth=True
        )
        if (
            result.get("success")
            and sustained_probe_enabled()
            and _sustain_count() >= 2
        ):
            return _sustained_verify(
                lambda fetch_timeout: _browser_fetch_on_page(
                    ctx, url, fetch_timeout, method_name, proxy_tier,
                    needs_stealth=True,
                ),
                initial=result,
                initial_status=int(result.get("status_code") or 0),
                initial_elapsed_s=time.monotonic() - started,
                rung_started_mono=started,
                rung_timeout=timeout,
                # this rung's own block signal, verbatim (its gate IS
                # is_blocked(html[:5000]) — nothing new here).
                classify_measured_block=lambda html, status: (
                    "antibot" if is_blocked(html[:5000]) else None
                ),
            )
        return result

    except Exception as exc:
        logger.info("Cloak (%s) failed: %s", proxy_tier, exc)
        return None
    finally:
        if ctx:
            ctx.close()


# Bounded challenge/hydration settle for the uc rung — there is no Playwright
# page object here, only SB's page source. Both knobs are module constants so
# tests (and impatient operators) can shorten them.
UC_SETTLE_BUDGET_S = float(os.environ.get("UC_SETTLE_BUDGET_S", "10"))
_UC_SETTLE_POLL_S = 1.0


def _uc_settle_source(sb, budget_s: float) -> str:
    """Read SB page source once it stops looking blocked/empty.

    Mirror of :func:`_settle_past_challenge` for a SeleniumBase session:
    polls ``sb.get_page_source()`` bounded — a healthy page returns
    immediately, while a challenge keeps its LAST read so a persistent block
    still classifies as blocked, honestly, on settled evidence.
    """
    deadline = time.time() + max(0.5, budget_s)
    html = ""
    while True:
        try:
            html = sb.get_page_source() or ""
        except Exception:
            html = ""
        if len(html) > 2000 and not is_blocked(html[:5000]):
            return html
        if time.time() >= deadline:
            return html
        time.sleep(_UC_SETTLE_POLL_S)


def _uc_capacity_available() -> bool:
    """[wave-91 F3] The /probe walk has NO per-rung admission (server's
    ``_admit`` fires only on /probe-single), so the uc rung mirrors the
    memory+slot gate itself. Slot check is a PEEK, not an acquire: on
    /probe-single the endpoint already holds this call's slot, and the rung
    must not double-charge it."""
    ratio = _cgroup_memory_ratio()
    if (
        GLOBAL_MEMORY_GATE_RATIO > 0
        and ratio is not None
        and ratio >= GLOBAL_MEMORY_GATE_RATIO
    ):
        logger.info(
            "UC rung: memory gate (ratio=%.2f >= %.2f) — refusing launch",
            ratio,
            GLOBAL_MEMORY_GATE_RATIO,
        )
        return False
    if not probe_slots_available():
        logger.info("UC rung: probe slots exhausted — refusing launch")
        return False
    return True


def _uc_fetch_once(
    url: str,
    proxy_tier: str,
    timeout: int = 60,
    country: str | None = None,
    launch_hook=None,
) -> dict | None:
    """ONE complete SB session + relay lifecycle → one probe result.

    [wave-92 S5] The per-fetch unit of the uc sustain loop: each sustained
    fetch is its OWN complete SB session + relay (W91-11 forbids a 2nd
    ``uc_open`` in-session — a second open in one session dies after an
    error page), with the availability gates re-checked per fetch. Returns
    None only when the rung is unavailable (kill switch, unconfigured tier,
    capacity, no relay — classified ``capacity`` by the sustain driver);
    raises on session/transport death (classified ``transport``), with the
    orphan-kill hygiene running BEFORE the raise.

    Result mirrors ``_try_cloak`` (``needs_browser``/``needs_stealth`` True,
    plus ``needs_uc: True``) minus ``status_code`` (no response object on
    selenium — consumers use .get, so omitting it is safe) and minus
    selector_tests (run_selector_tests needs a Playwright page).
    ``needs_akamai_bypass`` is ALWAYS explicitly False: the bypass arm re-runs
    cloak at this rung's tier, which already failed by the time uc ran.

    ``country`` is accepted for dispatch-shape parity with the sibling rungs
    but deliberately unused: relay credentials are tier-level (D3), not
    geo-suffixed.
    """
    method_name = f"uc_{proxy_tier}"
    if not uc_transport_enabled():
        logger.info("UC rung: disabled (%s=0)", UC_TRANSPORT_ENV)
        return None
    if not _proxy_tier_configured("residential"):
        return None
    if not _uc_capacity_available():
        return None
    relay_port = get_relay_port()
    if not relay_port:
        logger.info("UC rung: relay unavailable (no creds/kill switch) — skipped")
        return None

    proxy_arg = f"127.0.0.1:{relay_port}"
    sb_kwargs = {
        "uc": True,
        "xvfb": True,
        "proxy": proxy_arg,
        "chromium_arg": [
            f"--proxy-server=http://{proxy_arg}",
            "--disable-blink-Features=AutomationControlled",
        ],
    }
    driver_pid: int | None = None
    try:
        # dependency doctrine (same seam as curl_cffi/cloakbrowser): the
        # import is function-local so probe.py stays importable where the
        # browser-image dependency is absent.
        from seleniumbase import SB

        with SB(**sb_kwargs) as sb:
            sb.uc_open_with_reconnect(url, reconnect_time=4)
            # [wave-91 F9] capture the driver PID AFTER uc_open_with_reconnect
            # completes — the reconnect can recycle the driver process.
            try:
                driver_pid = int(sb.driver.service.process.pid)
            except Exception:
                driver_pid = None
            if launch_hook is not None and driver_pid:
                try:
                    launch_hook(SimpleNamespace(root_pid=driver_pid))
                except Exception as hook_exc:
                    logger.warning(
                        "launch_hook failed: %s: %s",
                        type(hook_exc).__name__,
                        str(hook_exc)[:120],
                    )
            html = _uc_settle_source(sb, min(UC_SETTLE_BUDGET_S, float(timeout)))
            if _classify_uc_block(html) is not None:
                # ONE best-effort challenge handle, then one re-read (W91-12
                # fact 3: the handle is not spike-verified — best effort
                # only, exceptions swallowed).
                try:
                    sb.uc_gui_handle_captcha()
                except Exception as exc:
                    logger.info(
                        "UC rung: captcha handle unavailable: %s: %s",
                        type(exc).__name__,
                        str(exc)[:120],
                    )
                try:
                    html = sb.get_page_source() or ""
                except Exception:
                    pass
            _capture_html_for_render(html)
            title = ""
            try:
                title = (sb.get_title() or "")[:200]
            except Exception:
                pass
            jsonld = extract_jsonld(html)
            meta = extract_meta_tags(html)
            body_text = _extract_body_text(html)
            block_class = _classify_uc_block(html)

            has_content = len(html) > 2000 and block_class is None
            if has_content:
                return {
                    "success": True,
                    "method": method_name,
                    "proxy_tier": proxy_tier,
                    "title": title,
                    "body_length": len(html),
                    "body_text": body_text,
                    "needs_browser": True,
                    "needs_stealth": True,
                    "needs_uc": True,
                    "blocked": False,
                    "needs_akamai_bypass": False,  # D12 — never from uc
                    "jsonld": jsonld,
                    "meta": meta,
                    "selector_results": "Skipped — selenium session",
                    "error": "",
                }
            logger.info(
                "UC (%s) rejected: bytes=%d block=%s",
                method_name, len(html), block_class,
            )
            return {
                "success": False,
                "method": method_name,
                "proxy_tier": proxy_tier,
                "title": title,
                "body_length": len(html),
                "body_text": body_text,
                "needs_browser": True,
                "needs_stealth": True,
                "needs_uc": True,
                "blocked": block_class is not None,
                "needs_akamai_bypass": False,  # D12 — never from uc
                "jsonld": jsonld,
                "meta": meta,
                "selector_results": "Skipped — selenium session",
                "error": f"uc transport rejected (block={block_class or 'unknown'})",
            }
    except Exception as exc:
        logger.info(
            "UC (%s) failed: %s: %s",
            method_name, type(exc).__name__, str(exc)[:150],
        )
        if driver_pid:
            # orphan hygiene: SB's own quit is best-effort; a hung driver
            # tree (incl. the Xvfb display _kill_orphan_chrome never matches)
            # dies here instead of leaking.
            killed = _hard_kill_tree(driver_pid)
            if killed:
                logger.warning(
                    "UC rung: SIGKILLed %d process(es) under driver PID %d",
                    killed, driver_pid,
                )
        raise


def _try_uc_residential(
    url: str,
    proxy_tier: str,
    timeout: int = 60,
    country: str | None = None,
    launch_hook=None,
) -> dict | None:
    """Probe via SeleniumBase UC mode through the local auth relay.

    [wave-91 D4/D12] LAST rung of the ladder (only reached after
    cloak_residential failed): UC Chromium pointed at the ``src.uc_relay``
    relay on 127.0.0.1 — the relay injects Proxy-Authorization toward the
    residential upstream, so Chrome never sees a 407 (all extension-based
    auth is dead on Chrome 158).

    [wave-92] A GOOD declaration requires the rung to SUSTAIN: N total
    fetches (owner-directed, default 5 cap 10 since wave-93 —
    SCRAPER_PROBE_SUSTAIN_N=3 reproduces wave-92), each a COMPLETE new SB
    session via :func:`_uc_fetch_once` — the WEAKEST session model of the
    five rungs ("N cold sessions each got one page" does not prove one
    session gets N pages; documented, owner-accepted residual risk). The
    availability gates re-check per fetch (no hammering on refusal).
    Verify-on-success-only; kill switch → single-shot byte for byte. A
    mid-sustain measured block keeps the uc D12 contract
    (``needs_akamai_bypass`` always False); session death is transport
    (never a block); capacity refusal is its own honest class.
    """
    started = time.monotonic()
    try:
        result = _uc_fetch_once(
            url, proxy_tier, timeout=timeout, country=country,
            launch_hook=launch_hook,
        )
    except Exception:
        # session death on the INITIAL fetch — today's contract (None).
        # _uc_fetch_once already logged + orphan-killed before raising.
        return None
    if (
        result is not None
        and result.get("success")
        and sustained_probe_enabled()
        and _sustain_count() >= 2
    ):
        return _sustained_verify(
            lambda fetch_timeout: _uc_fetch_once(
                url, proxy_tier, timeout=fetch_timeout, country=country,
                launch_hook=launch_hook,
            ),
            initial=result,
            initial_status=0,  # uc: no status by design
            initial_elapsed_s=time.monotonic() - started,
            rung_started_mono=started,
            rung_timeout=timeout,
            # the rung's OWN content-aware classifier, verbatim per fetch.
            classify_measured_block=lambda html, status: _classify_uc_block(html),
            extras={
                "needs_browser": True,
                "needs_stealth": True,
                "needs_uc": True,
                "needs_akamai_bypass": False,  # D12 — never from uc
            },
            omit_status=True,
            none_reason="capacity",
            # D12: the uc rung NEVER asks for the cloak bypass (the bypass
            # arm re-runs cloak at this tier, which already failed before uc
            # ran) — a mid-sustain measured block keeps needs_akamai_bypass
            # False, exactly like a fetch-1 block does today.
            akamai_on_block=False,
        )
    return result


def _navigate_uc_fetch(url: str, proxy_tier: str = "residential", timeout: int = 60):
    """[wave-91 D7] /navigate uc arm: ONE SB session + relay, fetch shape.

    Lives next to the probe rung so the seleniumbase seam stays single. The
    uc-proven drafts self-launch via the UC template and never call
    /navigate — this arm exists so a uc transport exists for one-shot
    fetches (e.g. a navigation job's phase-1 listing read on a PX site).

    Returns a NavigateResponse-shaped dict (html/title/status_code/blocked);
    never raises. HTML comes from the rung's inline capture (the /render
    side-channel) — an automatic re-fetch would be a 2nd uc_open in the
    session (W91-11), which is why server.py's _refetch-style paths never
    re-drive a uc method.
    """
    failure = {
        "success": False,
        "url": url,
        "status_code": 0,
        "title": "",
        "html": "",
        "html_truncated": False,
        "html_len": 0,
        "data": {},
        "blocked": True,
        "blocked_type": "uc_unavailable",
        "method_used": "uc",
        "stealth_used": True,
        "cookies": [],
        "actions_run": [],
        "errors": [],
        "error": "",
    }
    if not uc_transport_enabled():
        failure["error"] = "uc transport disabled (SCRAPER_UC_TRANSPORT=0)"
        return failure
    if not get_relay_port():
        failure["error"] = "uc relay unavailable (residential creds not configured?)"
        return failure

    global _render_captured_html, _render_captured_truncated
    _render_captured_html = ""
    _render_captured_truncated = False
    probe_result = _try_uc_residential(
        url, "residential", timeout=min(int(timeout), UC_RUNG_TIMEOUT_CAP)
    )
    html = _render_captured_html or ""
    if not probe_result:
        failure["error"] = failure["error"] or "uc session failed (see browser_service log)"
        return failure
    success = bool(probe_result.get("success"))
    return {
        "success": success,
        "url": url,
        "status_code": 200 if success else 0,
        "title": probe_result.get("title", ""),
        "html": html,
        "html_truncated": _render_captured_truncated,
        "html_len": len(html),
        "data": {},
        "blocked": bool(probe_result.get("blocked")),
        "blocked_type": "antibot" if probe_result.get("blocked") else None,
        "method_used": probe_result.get("method", "uc_residential"),
        "stealth_used": True,
        "cookies": [],
        "actions_run": [],
        "errors": [],
        "error": probe_result.get("error", "") or None,
    }


def _detect_akamai(html: str, status_code: int = 0) -> bool:
    lower = html[:5000].lower()
    signals = [
        "sec-if-cpt-container",
        "sec-cpt-if",
        "akamai_beacon",
        "sensor_data",
        "/akam/",
    ]
    if any(s in lower for s in signals):
        return True
    if status_code == 403 and len(html) < 5000:
        text = lower[:2000]
        if any(kw in text for kw in ["access denied", "blocked", "forbidden", "reference #"]):
            return True
    return False


def _failure_result(method: str, proxy_tier: str, error: str) -> dict[str, Any]:
    return {
        "success": False,
        "method": method,
        "proxy_tier": proxy_tier,
        "status_code": 0,
        "title": "",
        "body_length": 0,
        "needs_browser": True,
        "blocked": True,
        "jsonld": [],
        "meta": {},
        "selector_results": {},
        "error": error,
    }
