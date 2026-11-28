"""Environment + pinned seam constants for mcp_service (arch §1.1, §10).

Refuse-to-boot (contract §1): ``MCP_SERVICE_SECRET`` must be set and must NOT
be the historical dev string (``dev-mcp-secret``) — importing this module
with a bad secret raises ``SystemExit`` (nonzero), so uvicorn dies at startup
with a clear stderr message instead of serving with a guessable secret.
``MCP_DEV=1`` is the local-only escape hatch for the dev string.

The seam path strings below are PINNED EXACTLY (contract §2): trailing slash
included, and the httpx client sets ``follow_redirects=False`` so any future
path change fails loud (transport error), never silently-401 — the
APPEND_SLASH 301 class where a total outage looks exactly like a bad token.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# --- Seam wire constants (plan_contract.md §1/§2) — byte-exact --------------

SEAM_SECRET_HEADER = "X-MCP-Service-Secret"
INTROSPECT_PATH = "/api/mcp/introspect/"  # trailing slash is load-bearing
USAGE_PATH = "/api/mcp/usage/"  # consumed by W5's usage middleware
DEV_SECRET_SENTINEL = "dev-mcp-secret"  # the historical dev string, refused

# --- Contract ceilings (§8) — env may lower, never raise ---------------------

INTROSPECT_TIMEOUT_CEILING_S = 1.0
INTROSPECT_MAX_CONCURRENCY_CEILING = 32
NEGATIVE_CACHE_TTL_CEILING_S = 5.0

# --- Anti-amplification defaults (contract §8a) ------------------------------

IP_BUCKET_RATE_PER_S = 20.0  # ~20 r/s per peer IP on the Starlette shell
IP_BUCKET_BURST = 40  # burst 40 per peer IP

# --- MCP-layer token rate limiting (arch §6 "Rate abuse"; W6) ----------------
# ~30 r/s burst 60 PER MCP TOKEN, in-process (the paired ApiKey's own
# upstream limiter is the second, separate layer). Kill switch below follows
# the house convention: default ON, "0" disables.
RATE_LIMIT_RPS = 30.0
RATE_LIMIT_BURST = 60

# --- MCP-layer caps (arch §3.3 table; binding decision 2) ---------------------
# Every output surface is bounded: the byte cap lives on the download tool
# (streaming-abort, over-cap -> ToolError pointing at get_job_output paging),
# the row cap on get_job_output, the list cap on list_jobs/list_extractors.

DOWNLOAD_CAP_BYTES = 5 * 1024 * 1024  # 5 MB hard byte cap (binding decision 2)
OUTPUT_PAGE_SIZE_CAP = 200  # get_job_output row cap at the MCP layer
LIST_PAGE_SIZE_CAP = 100  # list_jobs / list_extractors row cap
SCRAPER_CODE_CAP_BYTES = 64 * 1024  # get_job_scraper_code truncation cap

# Health probe bearer — a fixed JUNK token; /health's upstream check expects
# the seam to answer 200 {"active": false} for it. Never a real credential.
HEALTH_PROBE_TOKEN = "health-probe-not-a-real-token"


@dataclass(frozen=True)
class Settings:
    service_port: int
    django_base_url: str
    service_secret: str
    dev_mode: bool
    introspect_timeout_s: float
    introspect_max_concurrency: int
    negative_cache_ttl_s: float
    ip_bucket_rate_per_s: float
    ip_bucket_burst: int
    rate_limit_enabled: bool
    rate_limit_per_s: float
    rate_limit_burst: int
    download_cap_bytes: int
    output_page_size_cap: int
    list_page_size_cap: int
    scraper_code_cap_bytes: int
    usage_flush_eager: bool


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def load_settings() -> Settings:
    # [deploy 2026-11-28, prod+staging outage] A leading space in a Railway
    # variable box produced base_url ' http://…:8000' — httpx rejects the
    # invalid URL, verify_token fail-closes to None, /health reports
    # degraded. EVERY string env read strips whitespace so a stray space in
    # any operator UI can never break the seam again.
    secret = os.environ.get("MCP_SERVICE_SECRET", "").strip()
    dev_mode = os.environ.get("MCP_DEV", "").strip() == "1"

    if not secret:
        raise SystemExit(
            "mcp_service: refusing to start — MCP_SERVICE_SECRET is unset. "
            "Set it in .env to the SAME value the django service reads "
            "(deploy parity, plan_contract.md §1)."
        )
    if secret == DEV_SECRET_SENTINEL and not dev_mode:
        raise SystemExit(
            "mcp_service: refusing to start — MCP_SERVICE_SECRET is the "
            "historical dev string. Set a real secret, or set MCP_DEV=1 to "
            "explicitly allow local development."
        )

    base_url = os.environ.get("DJANGO_BASE_URL", "http://django:8000").strip().rstrip("/")

    return Settings(
        service_port=_env_int("MCP_SERVICE_PORT", 8003),
        django_base_url=base_url,
        service_secret=secret,
        dev_mode=dev_mode,
        # Env may lower the bounds; the ceilings are contract limits (§8).
        introspect_timeout_s=min(
            _env_float("MCP_INTROSPECT_TIMEOUT_S", INTROSPECT_TIMEOUT_CEILING_S),
            INTROSPECT_TIMEOUT_CEILING_S,
        ),
        introspect_max_concurrency=min(
            _env_int("MCP_INTROSPECT_MAX_CONCURRENCY", 32),
            INTROSPECT_MAX_CONCURRENCY_CEILING,
        ),
        negative_cache_ttl_s=min(
            _env_float("MCP_NEGATIVE_CACHE_TTL_S", NEGATIVE_CACHE_TTL_CEILING_S),
            NEGATIVE_CACHE_TTL_CEILING_S,
        ),
        ip_bucket_rate_per_s=_env_float(
            "MCP_IP_BUCKET_RATE_PER_S", IP_BUCKET_RATE_PER_S
        ),
        ip_bucket_burst=_env_int("MCP_IP_BUCKET_BURST", IP_BUCKET_BURST),
        # W6 token rate limiting: default ON; "0" disables (house kill-switch
        # convention). Env may retune the numbers freely — the in-process
        # bucket is a throttle, not a security ceiling (the contract §8
        # ceilings above are the ones env may only LOWER).
        rate_limit_enabled=os.environ.get("MCP_RATE_LIMIT", "1") != "0",
        rate_limit_per_s=_env_float("MCP_RATE_LIMIT_RPS", RATE_LIMIT_RPS),
        rate_limit_burst=_env_int("MCP_RATE_LIMIT_BURST", RATE_LIMIT_BURST),
        download_cap_bytes=_env_int("MCP_DOWNLOAD_CAP_BYTES", DOWNLOAD_CAP_BYTES),
        output_page_size_cap=_env_int("MCP_OUTPUT_PAGE_SIZE_CAP", OUTPUT_PAGE_SIZE_CAP),
        list_page_size_cap=_env_int("MCP_LIST_PAGE_SIZE_CAP", LIST_PAGE_SIZE_CAP),
        scraper_code_cap_bytes=_env_int(
            "MCP_SCRAPER_CODE_CAP_BYTES", SCRAPER_CODE_CAP_BYTES
        ),
        # Contract §5: the e2e sets MCP_USAGE_FLUSH=eager so
        # rows_created == calls_made holds at check time. NOT a kill switch —
        # it is a flush-mode override, default buffered.
        usage_flush_eager=os.environ.get("MCP_USAGE_FLUSH", "") == "eager",
    )


settings = load_settings()
