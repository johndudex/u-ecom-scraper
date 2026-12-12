"""Shared constants for the LangGraph scraping pipeline.

This module must NEVER import from any other module in the agents package
to avoid circular import risks.
"""

# Raised 3 → 6: complex sites need a strategy cascade (try http → playwright → api)
# plus in-strategy fixes/re-maps. Bounded by the strategy space (≤4 strategies) +
# MAX_REMAPS, so it can't loop forever. Each strategy switch records into
# state.strategies_tried so a failed strategy is never re-picked.
MAX_TEST_RETRIES: int = 2  # was 6 — cap the codegen loop so hard sites give up fast

MAX_VALIDATE_RETRIES: int = 2
# Cap on low-coverage (analysis exists but < MIN_COVERAGE) retry cycles through
# product_analyzer. The low-coverage interrupt path previously had NO cap
# (infinite loop risk). Mirrors MAX_VALIDATE_RETRIES / MAX_REANALYZE_CYCLES.
MAX_COVERAGE_RETRIES: int = 2

# How many times a failed field mapping can be re-done by product_analyzer
# before giving up (a mapping failure routes back to product_analyzer instead
# of code_writer — see route_after_testing). Re-maps share the test_retry_count
# budget (each re-map cycle goes through code_writer), so this is an additional
# cap on the mapping-specific recovery path.
MAX_REMAPS: int = 2

FINAL_RETRY_SENTINEL: int = 99

FINAL_RETRY_FAILED: str = "final_retry_failed"

DEAD_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308, 404, 410, 451})

# Remarks substrings that mark a row a soft-404 ("product not found", …).
# Lives beside DEAD_STATUS_CODES so dead-row consumers that cannot import the
# router (scraper.tasks' rescue evidence reads it as a fallback tier — wave-40
# T8 r1) still get the real markers; route_after_testing imports it from here.
SOFT_404_MARKERS: tuple[str, ...] = (
    "soft 404",
    "product not found",
    "no longer available",
    "discontinued",
    "not a product page",
)

# ── Scraper CLI contract (discovery modes) ───────────────────────────────────
#
# Single source of truth for the discovery surface run_execution passes to a
# generated scraper and the vocabulary the deterministic guard + the
# prompt/message edits share (so they can never drift apart). Consumers:
#   * subagents.build_code_writer_message / build_code_tester_message (soft)
#   * run_execution._accepted_cli_flags / _filter_supported_args (hard stripper)
#   * run_execution.cli_contract_violation (FIX 1 deterministic check)
#   * route_after_testing._contract_bad routing
# Anti-drift: tests/test_cli_contract_prompt.py parses each template with the
# SAME ast walk _accepted_cli_flags uses and asserts per-family subsets.

CONTRACT_VIOLATION_MARKER: str = "CLI CONTRACT VIOLATION"
SCRAPER_ENV_LISTING: str = "SCRAPER_LISTING_URL"

# [T3.1/wave-13] Probe method prefixes that mean a STEALTH browser tier was
# what actually reached the site. Widening-only shared constant: every
# "is this stealth-proven?" site in the graph/routers reads this tuple, so a
# future stealth flavor (e.g. the fingerprint probe family) is one edit —
# before, 6 hand-maintained `("uc_chrome", "cloak")` tuples drifted (the
# drift is exactly how akamai_*-suffixed successes fell out of the
# anti-bot/override logic). Widening-only: the non-stealth branch of every
# consumer is byte-identical under this tuple. [wave-91] "uc_" joins the
# tuple (subsuming the kept "uc_chrome", which stays for self-documentation):
# uc_residential — the SeleniumBase UC + local-relay rung — is stealth-proven
# everywhere the cloak family is.
STEALTH_METHOD_PREFIXES: tuple[str, ...] = ("uc_chrome", "cloak", "uc_")

# [wave-28/job-524 revolve] The curl_cffi TLS-impersonation probe family.
# Deliberately NOT folded into STEALTH_METHOD_PREFIXES despite the T3.1
# comment above anticipating it: the semantics are OPPOSITE. A stealth
# prefix means "every browser rung ran and was blocked → derive the cloak
# browser"; a fingerprint prefix means "plain-HTTP TLS was rejected, the
# impersonated HTTP client answered" — the fingerprint rungs splice in right
# after each direct_http rung (browser_service/probe.py), so the browser
# rungs AFTER them never ran. The proven transport is HTTP (http_fetch's
# fingerprint tier), not a browser. Consumers: _derive_strategy (strategy +
# tier preservation + override suppression) and _enforce_anti_bot_strategy
# (exemption). context.py/run_execution cloak checks intentionally EXCLUDE
# this prefix (context.py T3.6 documents the same exclusion).
FINGERPRINT_METHOD_PREFIXES: tuple[str, ...] = ("fingerprint",)

# ── [wave-93] Fail-fast ban circuit breaker (cascade sentinel) ───────────────
#
# When a generated scraper aborts its own crawl after N consecutive bans
# (src/ban_guard.BanBreaker, plan §2a), it writes metadata.banned_abort into
# the output artifact and exits 2. The testing cascade needs a DETERMINISTIC
# consumer for that exit: run_scraper (both lanes), route_after_testing's
# pre-read + classify arm, and run_execution's production record all key on
# the token below. Wording constraint [C10]: it must NEVER contain
# "timeout"/"exceeded"/launch/selector/traceback vocabulary so no earlier
# failure class can steal it — and it is deliberately placed at the TOP of
# classify_test_failure because "blocked" (a real word in the token) is also
# matched by _BLOCKED_RE further down.
BAN_ABORT_SENTINEL: str = "BAN-ABORT:"

# [wave-93.4 A4] Prefix of the honesty stamp run_scraper emits when a
# url_list run starts with NO seed at all (empty payload, or the heal's
# write failed). The P1 complaint-ontology harness class keys on THIS
# PREFIX only; the full sentence lives at the stamp site in
# agents.tools.shell_tools (master R2 GAP 3: the heal's OSError path is
# indistinguishable to the caller, so the head clause must not claim
# emptiness). Kept here so the classifier (route_after_testing) and the
# stamp producer (shell_tools) can never drift apart. Module stays
# import-pure: plain str literal, no imports.
SEED_STAGE_ABSENT_STAMP: str = "[seed staged] absent"


def ban_abort_token(n: int, last_url: str = "", last_status: int = 0) -> str:
    """Deterministic sentinel for a ban-breaker abort, e.g.
    ``"BAN-ABORT: blocked after 5 consecutive bans (last=https://...)"``.

    [wave-93 D] ``last_status`` rides the token when the templates' abort
    metadata carries it: a 429 trip is the retest/backoff family (UNPROVEN
    window — back off and re-test the SAME draft), while 403/others keep the
    F6 strategy/pass semantics. Zero/absent keeps the legacy shape
    byte-identical.
    """
    token = (
        f"BAN-ABORT: blocked after {int(n)} consecutive bans "
        f"(last={last_url or ''}"
    )
    try:
        status_val = int(last_status or 0)
    except (TypeError, ValueError):
        status_val = 0
    if status_val:
        token += f", last_status={status_val}"
    return token + ")"


def parse_ban_abort_token(text: str):
    """Best-effort inverse of :func:`ban_abort_token` [wave-93 F6/F7].

    Returns ``{"consecutive_bans": N, "last_url": ..., "last_status": ...}``
    for the FIRST token found in ``text``, else None. Best-effort by
    contract: a URL containing ")" or "," can truncate ``last_url`` — the
    structured metadata dict is the authority wherever it is available; this
    parser only serves the tester-report channel (where the tester pasted
    the token and no metadata read is possible).
    """
    import re

    if not text:
        return None
    match = re.search(
        r"BAN-ABORT: blocked after (\d+) consecutive bans "
        r"\(last=([^),]*)(?:, last_status=(\d{1,3}))?\)",
        str(text),
    )
    if not match:
        return None
    parsed = {
        "consecutive_bans": int(match.group(1)),
        "last_url": match.group(2),
        "last_status": int(match.group(3) or 0),
    }
    return parsed


NAV_INPUT_MODES: frozenset[str] = frozenset({"navigation", "list_page", "search_term"})
# Matches _select_template_file's api family (graph.py) — "api" / "internal_api".
API_STRATEGIES: frozenset[str] = frozenset({"api", "internal_api"})

# Base flags every strategy supports (testing + execution basics).
URL_LIST_FLAGS: tuple[str, ...] = ("--input", "--urls", "--sample", "--limit")

# Template-family declaration sets (verified by the anti-drift test):
#   playwright/http_navigation/navigation: full discovery surface
#   requests: --fresh-discovery + --discover-only, no --listing-url/--query
#   api family: --fresh-discovery only (no listing page — discovery IS the API)
#   ssr_div_list: --listing-url only (declares neither --fresh-discovery nor
#     --discover-only — do NOT advertise them)
#   UC/shopify: base only (no discovery flags)
NAV_FAMILY_FLAGS: tuple[str, ...] = URL_LIST_FLAGS + (
    "--fresh-discovery", "--discover-only", "--listing-url",
)
# --query is declared ONLY by http_navigation/navigation (the SFCC/search-form
# family). playwright search_term is env-driven (SCRAPER_LISTING_URL) —
# advertising --query for a playwright draft would demand a flag its own
# template lacks (anti-drift test enforces this).
SEARCH_QUERY_FAMILY_FLAGS: tuple[str, ...] = URL_LIST_FLAGS + (
    "--fresh-discovery", "--discover-only", "--query",
)
SEARCH_ENV_FAMILY_FLAGS: tuple[str, ...] = URL_LIST_FLAGS + (
    "--fresh-discovery", "--discover-only", "--listing-url",
)
API_NAV_FLAGS: tuple[str, ...] = URL_LIST_FLAGS + ("--fresh-discovery",)
SSR_NAV_FLAGS: tuple[str, ...] = URL_LIST_FLAGS + ("--listing-url",)


def required_cli_flags(input_mode: str, strategy: str = "") -> tuple[str, ...]:
    """Flags the generated scraper's argparse MUST declare for this job.

    Prompt-side enumeration (FIX 2) and the guard's bounce message use this.
    Strategy-aware: the set must stay ⊆ what the selected template family
    actually declares or the anti-drift test fails in CI.
    """
    im = (input_mode or "").strip().lower()
    st = (strategy or "").strip().lower()
    if im not in NAV_INPUT_MODES:
        return URL_LIST_FLAGS  # url_list and unknown modes: no discovery flags
    if st in API_STRATEGIES:
        return API_NAV_FLAGS
    if st == "ssr_div_list":
        return SSR_NAV_FLAGS
    if im == "search_term":
        if st in ("http_navigation", "http_requests", ""):
            # Known --query-declaring family (or unknown → the SFCC default).
            return SEARCH_QUERY_FAMILY_FLAGS
        # playwright family: env-driven search, --listing-url not --query
        return SEARCH_ENV_FAMILY_FLAGS
    return NAV_FAMILY_FLAGS
