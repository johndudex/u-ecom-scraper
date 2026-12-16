"""LLM factory — thin wrapper around langchain-openai ChatOpenAI for Z.AI.

Phase 2 (Per-Phase Execution Contract): replaces the blind ``max_retries=5`` SDK
retry — which amplified one hung z.ai request to ~30-60 min — with classified,
bounded, jittered per-call retry (``ClassifiedRetryChatOpenAI``). The retry lives
in the LLM layer (subclass of ``_generate``/``_agenerate``) so it composes with
``bind_tools`` + the react loop: a transient blip on the 20th tool call no longer
discards the prior 19. Caller-bug errors (auth/bad-request) fail fast; transient
classes (timeout/connection/5xx) retry a bounded number of times with
exponential-jitter backoff; 429 honors Retry-After.

Also consults the per-model circuit breaker (``llm_breaker``): a tripped model's
traffic routes to its provider-local fallback (ZAI_FALLBACK_MODEL for Z.AI
models; LITELLM_FALLBACK_MODEL — normally empty = no swap — for ``litellm/``
models). Breaker state is recorded in ``ClassifiedRetryChatOpenAI`` (the retry
layer intercepts every call and knows its model name); the old
``CircuitBreakerCallback`` was dead code on langchain-core 1.5.1+ (callbacks
never receive the ``serialized`` payload, so it could never extract a model).

Provider routing: a model name prefixed ``litellm/`` (configurable via
``LITELLM_MODEL_PREFIXES``) is sent to the LiteLLM proxy (``LITELLM_BASE_URL``)
with the prefix stripped client-side — see ``_provider_for``. The prefix IS the
kill switch: unsetting it routes the model back to Z.AI with no code change.

Kill-switch ``LLM_CLASSIFIED_RETRY`` (settings, default on): off → revert to the
pre-Phase-2 plain ChatOpenAI with the old ``max_retries``.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time

import openai
from django.conf import settings
from langchain_core.outputs import ChatResult
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from .llm_breaker import effective_model, record_failure, record_success

logger = logging.getLogger(__name__)

# Exception classification (openai v2 hierarchy).
_CALLER_BUG_ERRORS = (
    openai.BadRequestError,
    openai.AuthenticationError,
    openai.PermissionDeniedError,
    openai.NotFoundError,
    openai.UnprocessableEntityError,
)
_TRANSIENT_ERRORS = (
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.InternalServerError,
)

# [job-84 chemistwarehouse] Mid-stream transport deaths arrive as BARE httpx
# exceptions: openai's SSE reader has no `except httpx.*` clauses, so the
# proxy tearing down a chunked response ("peer closed connection without
# sending complete message body (incomplete chunked read)") escapes the
# openai hierarchy entirely and fell through every retry arm on attempt 1.
# TransportError is the common ancestor of RemoteProtocolError/ReadError/
# WriteError/ConnectError — exactly the transient class.
try:
    import httpx as _httpx

    _HTTPX_TRANSPORT_ERRORS = (_httpx.TransportError,)
except Exception:  # pragma: no cover — httpx ships with langchain-openai
    _HTTPX_TRANSPORT_ERRORS = ()

_TRANSIENT_ERRORS = _TRANSIENT_ERRORS + _HTTPX_TRANSPORT_ERRORS

# [wave-23 W23-1] The no-chunk hang class (writer-convergence plan RC-1): Z.AI's
# SSE keepalive bytes keep resetting httpx's read timeout while yielding NO
# chunks, so a dead generation sat invisible until the PHASE wall-clock reaper
# abandoned the whole invocation (local 343 attempt 2: 1800s, zero model
# output; prod 377: two consecutive 1800s writer phases → job dead). Neither
# the breaker (counts only calls that RAISE) nor the retry ladder ever saw it.
# The fix bounds the NO-CHUNK INTERVAL and raises a transient-class error, so
# the existing classified ladder retries it and — exhausted — the breaker
# counts it and the next get_llm swaps to the fallback model. Subclassing
# httpx.ReadTimeout makes it transient WITHOUT touching classification.
try:
    import httpx as _httpx

    class LLMNoChunkTimeout(_httpx.ReadTimeout):
        """No chunk arrived within ``LLM_NO_CHUNK_TIMEOUT`` — transient class."""

except Exception:  # pragma: no cover — httpx ships with langchain-openai

    class LLMNoChunkTimeout(TimeoutError):  # type: ignore[no-redef]
        """Fallback shape when httpx is unavailable (still timeout-flavored)."""


def _no_chunk_timeout(client=None) -> float:
    """No-chunk watchdog budget in seconds (lazy read; 0 disables the guard).

    Default 240s: comfortably above healthy first-token latency for long
    codegen prompts (measured silent-but-healthy turns ran 73-150s) and far
    below the 1800s phase abandonment the watchdog replaces.

    [wave-58 guardian change 5] ``client`` may carry a per-lane override
    (``_no_chunk_timeout_override``): the writer lane streams now, and its
    measured first-chunk latency over a writer-shaped prefill (58K chars +
    9 tools, canary 2026-10-11, n=5) ran median 38.7s / p95 141.3s — only
    1.7x under the global 240s. The writer lane therefore carries its own
    300s budget instead of loosening the global for every short analysis
    call.
    """
    try:
        if client is not None:
            override = getattr(client, "_no_chunk_timeout_override", None)
            if override:
                return float(override)
    except Exception:
        pass
    try:
        return float(getattr(settings, "LLM_NO_CHUNK_TIMEOUT", 240))
    except Exception:
        return 240.0


# [wave-67 W2] Writer-window stream telemetry cadence (log lines ONLY — no
# actuation, no re-dispatch; the no-progress threshold is pinned in wave-68
# from one batch day of this data).
_WRITER_STREAM_PROGRESS_S = 60.0

_AUTO = object()
"""Sentinel default for ``telemetry_job``: resolve the writer scope in the
consumer's CALLER thread at entry (raw threads don't inherit contextvars)."""


def _cache_telemetry_enabled() -> bool:
    """[wave-69 P0] LLM_CACHE_TELEMETRY kill-switch (default ON)."""
    try:
        return bool(getattr(settings, "LLM_CACHE_TELEMETRY", True))
    except Exception:
        return True


def _telemetry_scope() -> tuple:
    """(job_id, agent_name) for ANY agent — deliberately NO writer gate here
    (contrast ``_writer_stream_job``): the cache-economics baseline needs the
    line on every agent, not just the writer. Never raises."""
    try:
        from .tools.context import get_agent_name, get_state

        return (get_state() or {}).get("job_id"), get_agent_name() or "unknown"
    except Exception:
        return None, "unknown"


def _usage_from_chunks(chunks) -> dict:
    """Walk REVERSED chunks for the usage-bearing final chunk (langchain-openai
    puts usage_metadata on the last chunk when stream_usage=True).
    ``input_token_details.cache_read`` is LiteLLM's normalization of DeepSeek's
    ``prompt_cache_hit_tokens``. Fail-open → {}.

    [wave-69 P0b] the internal ``_stream``/``_astream`` generators yield
    ``ChatGenerationChunk`` WRAPPERS — usage rides on ``.message``, while the
    public ``.stream()`` unwraps to AIMessageChunk. Live-probed: writers'
    buffered chunks carry usage ONLY at ``.message`` level, so the walk reads
    BOTH (this is why the writer lane logged zero [LLM-CACHE] lines while
    every non-streaming agent logged fine)."""
    try:
        for ch in reversed(list(chunks)):
            u = getattr(ch, "usage_metadata", None) or getattr(
                getattr(ch, "message", None), "usage_metadata", None
            )
            if isinstance(u, dict) and u:
                details = u.get("input_token_details") or {}
                return {
                    "in": int(u.get("input_tokens") or 0),
                    "out": int(u.get("output_tokens") or 0),
                    "cache_read": int((details or {}).get("cache_read") or 0),
                    "provider": _provider_tag(ch),
                }
    except Exception:
        pass
    return {}


def _provider_tag(chunk) -> str:
    """Best-effort serving-provider attribution from the response metadata
    (OpenRouter/LiteLLM pass a model/provider tag in response_metadata when
    they pass one at all). 'na' when absent — a provider that stops reporting
    must be DIAGNOSABLE, not silently indistinguishable from a real miss.
    [wave-69 P0b] same wrapper dig as _usage_from_chunks: ChatGenerationChunk
    carries response_metadata on ``.message``."""
    try:
        rm = getattr(chunk, "response_metadata", None) or getattr(
            getattr(chunk, "message", None), "response_metadata", None
        ) or {}
        if isinstance(rm, dict):
            for key in ("provider", "model_provider", "serving_provider"):
                v = rm.get(key)
                if v:
                    return str(v)[:40]
            m = rm.get("model")
            if m:
                return str(m)[:40]
    except Exception:
        pass
    return "na"


def _log_cache_line(model_tag: str, dur_s: float, usage: dict) -> None:
    """Emit ONE [LLM-CACHE] line per successful call. Called from the
    streaming/generate overrides AFTER record_success, OUTSIDE the retry
    lambda — one line = one billed completion."""
    if not _cache_telemetry_enabled() or not usage:
        return
    try:
        job, agent = _telemetry_scope()
        _in = usage.get("in") or 0
        hit = (usage.get("cache_read") or 0) / _in if _in else None
        logger.info(
            "[LLM-CACHE] job=%s agent=%s model=%s dur=%.1fs in=%s out=%s "
            "cache_read=%s hit=%s provider=%s",
            job if job is not None else "na",
            agent,
            model_tag,
            dur_s,
            usage.get("in") or "na",
            usage.get("out") or "na",
            usage.get("cache_read") or "na",
            f"{hit:.2f}" if hit is not None else "na",
            usage.get("provider") or "na",
        )
    except Exception:
        pass  # telemetry never breaks a call


def _writer_stream_job():
    """Job id when the calling frame is a code_writer invocation, else None.
    Writer windows are the only scope carrying stream telemetry (W2). Never
    raises — telemetry must not be able to break a stream."""
    try:
        from .tools.context import get_agent_name, get_state

        if get_agent_name() != "code_writer":
            return None
        return (get_state() or {}).get("job_id")
    except Exception:
        return None


def _consume_with_no_chunk_deadline(
    stream_iter,
    timeout: float,
    poll: float = 0.5,
    model_tag: str = "",
    telemetry_job: object = _AUTO,
) -> list:
    """Buffer ``stream_iter`` with a hard bound on the no-chunk interval.

    WHY A WORKER THREAD: the blocking SSE read runs in the CALLER's frame — a
    watchdog that only watches timestamps cannot unblock it, and httpx's read
    timeout cannot fire while keepalive bytes arrive (that is the hang).
    Consuming in a daemon worker lets the caller poll PROGRESS (chunk count)
    and abandon the attempt when no new chunk lands within ``timeout``,
    raising ``LLMNoChunkTimeout``. The abandoned worker leaks exactly like the
    wall-clock reaper's abandoned invocation thread — bounded by the transient
    retry budget (transient_max + 1 workers per call) and holding only its
    socket. A monotone counter (not an Event) can't lose a progress signal to
    a clear/set race between worker and waiter.

    [wave-67 W2] Writer-window stream telemetry (instrumentation ONLY — the
    no-progress re-dispatch is deliberately NOT here; threshold unpinned until
    one batch day of data): when the call is scoped to a code_writer window
    (``telemetry_job``), the worker logs a first-chunk TTFB line, periodic
    ``[LLM-STREAM-PROGRESS]`` lines (``_WRITER_STREAM_PROGRESS_S``), and a
    final ``dur/chunks/chars`` summary — including on mid-stream failure.
    ``telemetry_job`` resolves in the CALLER's thread by default (raw threads
    don't inherit contextvars); all telemetry is failure-isolated and touches
    no window, timeout, retry, or budget. The ``timeout <= 0`` kill-switch
    path keeps its exact pre-watchdog behavior (no telemetry).
    """
    if telemetry_job is _AUTO:
        telemetry_job = _writer_stream_job()  # caller thread — scope once
    if timeout <= 0:
        return list(stream_iter)  # kill-switch: exact pre-watchdog behavior
    import threading

    chunks: list = []
    errors: list = []
    counter = [0]
    done = threading.Event()

    def _worker():
        t0 = time.monotonic()
        ttfb: float | None = None
        n_chars = 0
        next_progress = t0 + _WRITER_STREAM_PROGRESS_S

        def _note_chunk(chunk):
            nonlocal ttfb, n_chars, next_progress
            try:
                now = time.monotonic()
                if ttfb is None:
                    ttfb = now - t0
                    logger.info(
                        "[LLM-STREAM] job=%s model=%s first chunk ttfb=%.1fs",
                        telemetry_job, model_tag, ttfb,
                    )
                content = getattr(chunk, "content", "")
                n_chars += len(content if isinstance(content, str) else str(content))
                if now >= next_progress:
                    logger.info(
                        "[LLM-STREAM-PROGRESS] job=%s t=%.0fs chunks=%d chars=%d",
                        telemetry_job, now - t0, counter[0], n_chars,
                    )
                    next_progress = now + _WRITER_STREAM_PROGRESS_S
            except Exception:
                pass  # telemetry never breaks a stream

        try:
            for chunk in stream_iter:
                chunks.append(chunk)
                counter[0] += 1
                if telemetry_job is not None:
                    _note_chunk(chunk)
        except BaseException as exc:  # re-raised on the waiter below
            errors.append(exc)
        finally:
            if telemetry_job is not None:
                try:
                    logger.info(
                        "[LLM-STREAM] job=%s model=%s dur=%.1fs chunks=%d "
                        "chars=%d ttfb=%s",
                        telemetry_job, model_tag, time.monotonic() - t0,
                        counter[0], n_chars,
                        f"{ttfb:.1f}s" if ttfb is not None else "none",
                    )
                except Exception:
                    pass
            done.set()

    threading.Thread(
        target=_worker, daemon=True, name="llm-no-chunk-watch"
    ).start()
    deadline = time.monotonic() + timeout
    seen = 0
    while True:
        if done.wait(poll):
            if errors:
                raise errors[0]
            return chunks
        if counter[0] != seen:
            seen = counter[0]
            deadline = time.monotonic() + timeout
        elif time.monotonic() >= deadline:
            raise LLMNoChunkTimeout(
                f"no chunk for {timeout:.0f}s (LLM_NO_CHUNK_TIMEOUT) — "
                "abandoning stream attempt; classified retry handles it"
            )


def _retry_settings() -> dict:
    """Read retry config lazily (Django settings may not be ready at import).

    Two classes, two ladders (job12-fix-plan-FINAL §S1). The **rate-limit**
    class burned its whole budget in ~7.5s on job 12 (4× HTTP 429 in an 8s
    burst; sleeps 1.6/4.2/1.7s) and the exception then took the whole graph
    down — it now gets 6 attempts, its own base (2.0) and a 1.0s floor
    (``uniform(0, x)`` could legally return ~0s → an instant guaranteed-repeat
    429). Worst case 6×30s = 180s, ~17% of the 900s job wall; the job-12 burst
    is absorbed with margin. The **transient** class is unchanged.
    """
    try:
        return {
            # ── transient (timeout/connection/5xx) — unchanged, test-locked ──
            "transient_max": int(getattr(settings, "LLM_RETRY_TRANSIENT_MAX", 2)),
            "backoff_base": float(getattr(settings, "LLM_RETRY_BACKOFF_BASE", 1.5)),
            "backoff_cap": float(getattr(settings, "LLM_RETRY_BACKOFF_CAP", 30.0)),
            # ── rate limit (429) — classed ladder ──
            "ratelimit_max": int(getattr(settings, "LLM_RETRY_RATELIMIT_MAX", 6)),
            "ratelimit_base": float(getattr(settings, "LLM_RETRY_RATELIMIT_BASE", 2.0)),
            "backoff_floor": float(getattr(settings, "LLM_RETRY_BACKOFF_FLOOR", 1.0)),
        }
    except Exception:
        return {
            "transient_max": 2,
            "ratelimit_max": 6,
            "backoff_base": 1.5,
            "ratelimit_base": 2.0,
            "backoff_cap": 30.0,
            "backoff_floor": 1.0,
        }


def _parse_retry_after(exc: BaseException) -> float | None:
    """Pull a Retry-After value (seconds) from a RateLimitError, capped."""
    try:
        resp = getattr(exc, "response", None)
        if resp is not None and hasattr(resp, "headers"):
            ra = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
            if ra is not None:
                return min(float(ra), 60.0)
    except Exception:
        pass
    return None


# Retry-After jitter half-width: the jittered sleep is uniform in
# [0.8·RA, 1.2·RA], clamped to [floor, cap]. Chosen so N workers that 429'd
# together (all reading the SAME Retry-After) no longer wake in lockstep and
# re-collide, while every wake-up stays inside the window the provider asked
# for. ±20% keeps a 10s guidance within 8-12s — materially de-correlated at
# job-12 burst scale, without inventing a delay the provider didn't ask for.
_RETRY_AFTER_JITTER = 0.20


def _backoff_delay(
    attempt: int,
    cfg: dict,
    kind: str = "transient",
    retry_after: float | None = None,
) -> float:
    """Full-jitter exponential backoff for one retry of ``kind``.

    Transient class keeps its original shape — uniform in
    ``[0, min(cap, backoff_base·2**attempt)]``. The rate-limit class swaps in
    ``ratelimit_base`` and never sleeps less than ``backoff_floor`` (a ~0s
    sleep would re-fire the 429 immediately).

    A provider Retry-After is honored but jittered (see ``_RETRY_AFTER_JITTER``)
    and then clamped into ``[floor, cap]`` — so a huge guidance collapses onto
    the cap instead of eating the job wall clock.
    """
    import random as _r  # local alias to keep module surface clean

    base, floor = (
        (cfg["ratelimit_base"], cfg["backoff_floor"])
        if kind == "rate_limit"
        else (cfg["backoff_base"], 0.0)
    )
    cap = cfg["backoff_cap"]
    if retry_after is not None:
        delay = _r.uniform(
            retry_after * (1.0 - _RETRY_AFTER_JITTER),
            retry_after * (1.0 + _RETRY_AFTER_JITTER),
        )
        return min(max(delay, floor), cap)
    ceiling = max(floor, min(cap, base * (2 ** attempt)))
    return _r.uniform(floor, ceiling) if ceiling > floor else floor


# ── Provider routing (LiteLLM proxy) ─────────────────────────────────────────

def _litellm_prefixes() -> tuple[str, ...]:
    """Configured provider prefixes (``litellm/`` by default). Read lazily —
    Django settings may not be ready at import."""
    try:
        raw = getattr(settings, "LITELLM_MODEL_PREFIXES", "litellm/")
        if isinstance(raw, str):
            raw = raw.split(",")
        return tuple(p for p in (s.strip() for s in raw) if p)
    except Exception:
        return ("litellm/",)


def _is_litellm_model(model: str) -> bool:
    """True if ``model`` should route to the LiteLLM proxy. Requires the
    feature flag AND a key — without a key the proxy would 401 every call."""
    try:
        if not getattr(settings, "LITELLM_ENABLED", True):
            return False
        if not getattr(settings, "LITELLM_API_KEY", ""):
            return False
    except Exception:
        return False
    return model.startswith(_litellm_prefixes())


def _model_route(model: str) -> tuple[str, str]:
    """Registry override from the Models registry (Model Config section,
    2026-10-20 reshape; every row URL'd since 0054): (base_url, api_key) of
    the ACTIVE ModelConfig whose runtime id matches. Bare ids match the
    URL'd rows (the norm); legacy "litellm/…"-prefixed strings still match
    blank-URL rows (pre-0054 mirrors) — "" values → the caller's branch
    fallbacks. The key comes from the row's credential (Fernet-decrypted
    from MODEL_CONFIG_ENCRYPTION_KEY); a missing or unreadable credential →
    "" → the caller pairs the row's URL with the env LITELLM_API_KEY.
    Degrades to ("", "") on ANY failure — the registry is a routing nicety
    and must never take routing down. One indexed read per get_llm call
    (agent-build cadence, same as resolve_agent_model)."""
    try:
        # function-level import (module must stay importable before the app
        # registry is populated — same contract as resolve_agent_model).
        from scraper.crypto import decrypt_secret
        from scraper.models import ModelConfig

        qs = ModelConfig.objects.filter(is_active=True).select_related(
            "credential"
        )
        row = None
        for p in _litellm_prefixes():
            if model.startswith(p):
                row = qs.filter(base_url="", model_id=model[len(p):]).first()
                break
        if row is None:
            row = qs.exclude(base_url="").filter(model_id=model).first()
        if row:
            key = ""
            if row.credential_id:
                try:
                    key = decrypt_secret(row.credential.encrypted_key)
                except Exception:
                    # Tampered token / rotated-away env key — degrade to the
                    # global key, never break routing over config.
                    logger.warning(
                        "[MODEL-CONFIG] credential decrypt failed for %s; "
                        "using the global key", row.name,
                    )
            return (row.base_url or "").rstrip("/"), key
    except Exception:
        logger.warning(
            "[MODEL-CONFIG] model route lookup failed (%s); using the "
            "global proxy URL and key", sys.exc_info()[0].__name__,
        )
    return "", ""


def _provider_for(model: str) -> tuple[str, str, str]:
    """Resolve (base_url, api_key, model_name_to_send) for a model.

    A registry row's own URL wins outright, and its key is ITS credential or
    the env ``LITELLM_API_KEY`` — never another provider's branch key (the
    row's URL and key must pair). Legacy LiteLLM-prefixed strings without a
    URL'd row route to ``LITELLM_BASE_URL`` with the prefix stripped
    client-side (the breaker key stays the FULL configured string — see
    ``ClassifiedRetryChatOpenAI._breaker_key``). Everything unregistered goes
    to Z.AI unchanged.
    """
    # ModelConfig registry override wins; blank/missing → each branch's
    # legacy posture (legacy proxy rows → global proxy URL + LITELLM key;
    # unregistered ids → Z.AI).
    base_override, key_override = _model_route(model)
    if base_override:
        name = model
        if _is_litellm_model(model):
            for p in _litellm_prefixes():
                if model.startswith(p):
                    name = model[len(p):]
                    break
        return (
            base_override,
            key_override or getattr(settings, "LITELLM_API_KEY", ""),
            name,
        )
    if _is_litellm_model(model):
        for p in _litellm_prefixes():
            if model.startswith(p):
                return (
                    getattr(settings, "LITELLM_BASE_URL", "https://llm.johnjf.xyz/v1"),
                    key_override or getattr(settings, "LITELLM_API_KEY", ""),
                    model[len(p):],
                )
    return (
        getattr(settings, "ZAI_BASE_URL", "https://api.z.ai/api/coding/paas/v4/"),
        getattr(settings, "ZAI_API_KEY", ""),
        model,
    )


def _litellm_fallback(requested: str) -> str | None:
    """Breaker fallback for ``requested``.

    [T3.13g/wave-13] litellm models → ``LITELLM_FALLBACK_MODEL`` if set, else
    ``ZAI_MAIN_MODEL`` — a REAL default. Previously the default was ``""``
    (no swap): when the proxy route dies mid-stream (job 84's writer deaths —
    peer-closed / chunked-read), all breaker attempts re-hit the SAME flaky
    route and the phase is lost. The swap is safe cross-provider because
    ``_provider_for`` resolves the endpoint FROM the swapped name — a ZAI
    model name routes to Z.AI direct (streaming off), never through the proxy,
    so the old "GLM-name through the proxy would 404" objection doesn't apply.
    Set ``LITELLM_FALLBACK_MODEL`` to keep the swap proxy-local (operator
    override); set it to a literal ``"none"`` to disable swapping entirely.
    ZAI models → ``None`` = use the configured ``ZAI_FALLBACK_MODEL`` default
    (effective_model treats None as "not specified", NOT as "no fallback" —
    the distinction matters, see llm_breaker.effective_model).
    """
    if _is_litellm_model(requested):
        configured = str(getattr(settings, "LITELLM_FALLBACK_MODEL", "") or "").strip()
        if configured.lower() == "none":
            return ""  # explicit opt-out → effective_model's no-swap sentinel
        if configured:
            return configured
        return getattr(settings, "ZAI_MAIN_MODEL", "") or ""
    return None


def _provider_code(exc: BaseException) -> str | None:
    """Provider error code from an openai exception, if it carries one.

    Z.AI's 429s arrive as ``{"error": {"code": 1302, ...}}`` — the SDK surfaces
    that as ``exc.body``. The bare class name (``RateLimitError``) hides which
    limit was hit, and job 12's 429s were indistinguishable from any other 429.
    """
    for container in (getattr(exc, "body", None), getattr(exc, "error", None)):
        if not isinstance(container, dict):
            continue
        err = container.get("error", container)
        if isinstance(err, dict):
            if err.get("code") is not None:
                return str(err["code"])
        elif err is not None:
            return str(err)
    code = getattr(exc, "code", None)
    return str(code) if code is not None else None


def _error_detail(exc: BaseException) -> str:
    """Stable ``Class/http=NNN/code=N`` string for the exhaustion record."""
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if status:
        parts.append(f"http={status}")
    code = _provider_code(exc)
    if code is not None:
        parts.append(f"code={code}")
    return "/".join(parts)


def _retry_budget(kind: str, cfg: dict) -> int:
    return cfg["ratelimit_max"] if kind == "rate_limit" else cfg["transient_max"]


def _codewriter_retry_overrides() -> dict:
    """[wave-52 candidate 6] The code_writer's stretched transient ladder.

    Z.AI TTFB on the writer's ~25K-token prefill crosses a ~60s connection
    reset in load windows (jobs 514/515/517/518/519 — five identical writer
    deaths at ~61s); the global 2-attempt ladder (~2min exposure) cannot
    outlive even a short burst. Only the three transient knobs move — the
    rate-limit ladder and every other agent keep the test-locked defaults.
    """
    return {
        "transient_max": int(getattr(settings, "LLM_RETRY_CODEWRITER_TRANSIENT_MAX", 4)),
        "backoff_base": float(getattr(settings, "LLM_RETRY_CODEWRITER_BACKOFF_BASE", 15.0)),
        "backoff_cap": float(getattr(settings, "LLM_RETRY_CODEWRITER_BACKOFF_CAP", 90.0)),
    }


def _effective_retry_cfg(client: ClassifiedRetryChatOpenAI) -> dict:
    """Global retry settings merged with the client's per-instance override
    (set via ``get_llm(retry_cfg=...)``). No override → byte-identical to
    ``_retry_settings()``."""
    cfg = _retry_settings()
    override = getattr(client, "_retry_cfg_override", None)
    if override:
        cfg = {**cfg, **override}
    return cfg


def _retry_classified_sync(fn, cfg: dict, *, model: str | None = None, sleep=time.sleep):
    """Run a sync LLM call with classified retry. Raises the last exception after
    the class's retry budget is exhausted."""
    attempt, slept = 0, 0.0
    while True:
        try:
            return fn()
        except openai.RateLimitError as exc:
            attempt, slept = _handle_retry(
                "rate_limit", exc, attempt, slept, cfg,
                retry_after=_parse_retry_after(exc), sleep=sleep, model=model,
            )
        except _TRANSIENT_ERRORS as exc:
            attempt, slept = _handle_retry(
                "transient", exc, attempt, slept, cfg, sleep=sleep, model=model
            )
        except RuntimeError as exc:
            # [wave-15 PR-2b/W15-B] A bare RuntimeError("Event loop is
            # closed") escapes both the openai and httpx hierarchies — it
            # comes from a langchain-openai CACHED async httpx client whose
            # keep-alive belongs to an already-closed loop (the same agent
            # object invoked under two asyncio loops — the code_writer
            # syntax-fix/CLI-contract-fix re-invoke pattern). It died with
            # ZERO retries before reaching any arm. Classify as transport:
            # the retries feed the breaker, which swaps to the fallback model
            # (a fresh instance → a fresh client) when it trips. Generic
            # RuntimeErrors are NOT masked.
            if "event loop is closed" not in str(exc).lower():
                raise
            attempt, slept = _handle_retry(
                "transient", exc, attempt, slept, cfg, sleep=sleep, model=model
            )
        except _CALLER_BUG_ERRORS:
            raise  # caller/config bug — never retry
        except openai.APIError as exc:
            # Generic APIError (not a recognized subclass) — conservative retry.
            attempt, slept = _handle_retry(
                "transient", exc, attempt, slept, cfg, sleep=sleep, model=model
            )


async def _retry_classified_async(fn, cfg: dict, *, model: str | None = None, asleep=asyncio.sleep):
    """Async counterpart of _retry_classified_sync.

    The sleep is awaited HERE, not inside a shared helper: handing
    ``asyncio.sleep`` to a sync helper just leaks an un-awaited coroutine, so
    the async path previously had no backoff at all.
    """
    attempt, slept = 0, 0.0
    while True:
        try:
            return await fn()
        except openai.RateLimitError as exc:
            attempt, slept, delay = _next_retry(
                "rate_limit", exc, attempt, slept, cfg,
                retry_after=_parse_retry_after(exc), model=model,
            )
        except _TRANSIENT_ERRORS as exc:
            attempt, slept, delay = _next_retry("transient", exc, attempt, slept, cfg, model=model)
        except RuntimeError as exc:
            # [wave-15 PR-2b/W15-B] See the twin arm in _retry_classified_sync:
            # a cross-loop cached httpx client surfaces here as a bare
            # RuntimeError("Event loop is closed") — previously zero retries.
            if "event loop is closed" not in str(exc).lower():
                raise
            attempt, slept, delay = _next_retry("transient", exc, attempt, slept, cfg, model=model)
        except _CALLER_BUG_ERRORS:
            raise
        except openai.APIError as exc:
            attempt, slept, delay = _next_retry("transient", exc, attempt, slept, cfg, model=model)
        await asleep(delay)


def _handle_retry(
    kind: str,
    exc,
    attempt: int,
    slept: float,
    cfg: dict,
    *,
    sleep=time.sleep,
    retry_after=None,
    model: str | None = None,
) -> tuple[int, float]:
    """One sync retry step: sleep this failure's backoff and return
    ``(next attempt #, total sleep so far)``; on budget exhaustion emit the
    ``llm-retry-exhausted`` record and re-raise."""
    attempt, slept, delay = _next_retry(kind, exc, attempt, slept, cfg, retry_after, model)
    sleep(delay)
    return attempt, slept


def _next_retry(
    kind: str,
    exc,
    attempt: int,
    slept: float,
    cfg: dict,
    retry_after=None,
    model: str | None = None,
) -> tuple[int, float, float]:
    """Resolve this failure into ``(next attempt #, updated sleep total, delay)``.

    Raises the provider exception once the class's budget is exhausted — after
    emitting the ``llm-retry-exhausted`` record, so a provider outage lands in
    the logs with its class/model/code instead of surfacing only as a job
    ``error_message`` (job 12's 429s never reached the log at all).
    """
    budget = _retry_budget(kind, cfg)
    if attempt >= budget:
        logger.error(
            "llm-retry-exhausted class=%s model=%s error=%s attempts=%d slept=%.1fs budget=%d cap=%.1fs",
            kind, model or "?", _error_detail(exc), attempt, slept, budget, cfg["backoff_cap"],
        )
        raise exc
    delay = _backoff_delay(attempt + 1, cfg, kind, retry_after)
    logger.info(
        "llm classified-retry: %s on attempt %d/%d, sleeping %.1fs: %s",
        kind, attempt + 1, budget, delay, type(exc).__name__,
    )
    return attempt + 1, slept + delay, delay


class ClassifiedRetryChatOpenAI(ChatOpenAI):
    # Breaker key = the model string AS CONFIGURED (``litellm/standardcompute``,
    # prefix intact) — NOT ``model_name``, which is the post-strip string sent
    # to the server. ``effective_model`` looks up the configured string, so
    # recording under anything else makes record/lookup diverge silently (the
    # critique round's key-coherence finding). Set by ``get_llm``.
    _breaker_name: str | None = PrivateAttr(default=None)
    # [wave-52 candidate 6] Per-instance retry-ladder override (merged over
    # _retry_settings() by _effective_retry_cfg). Set via get_llm(retry_cfg=...)
    # for the code_writer's stretched transient ladder; None elsewhere.
    _retry_cfg_override: dict | None = PrivateAttr(default=None)
    """``ChatOpenAI`` with classified, bounded, jittered per-call retry.

    Overrides of ``_generate``/``_agenerate`` (the methods langchain routes
    ``invoke``/``ainvoke`` to) AND ``_stream``/``_astream`` (the lane
    ``streaming=True`` models are routed through instead — without which the
    retry was dead code for every ``litellm/`` code_writer call, job 84)
    survive ``bind_tools`` (which returns a ``RunnableBinding`` that delegates
    to the underlying model's methods), so the retry applies to every LLM call
    the react loop makes. The base ``max_retries`` MUST be 0 — the SDK's own
    retry is blind + unbounded in effect, which is what this class replaces.

    Also the breaker's observation point: the four overrides intercept every
    outcome and record under ``self.model_name`` (the configured string,
    prefix intact). The old CircuitBreakerCallback never worked on
    langchain-core 1.5.1+ — callbacks don't receive the ``serialized`` payload —
    so recording moved here (record/lookup keys identical by construction).
    """

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:  # type: ignore[override]
        cfg = _effective_retry_cfg(self)
        # Bind the parent method OUTSIDE the lambda: zero-arg super() inside a
        # lambda doesn't get the __class__ closure cell (RuntimeError: super(): no
        # arguments). Explicit super() + a local binding is robust.
        _super_generate = super()._generate
        _t0 = time.monotonic()
        try:
            result = _retry_classified_sync(
                lambda: _super_generate(messages, stop=stop, run_manager=run_manager, **kwargs),
                cfg,
                # The configured model string goes into the exhaustion record so
                # a provider outage is attributable from the log line alone.
                model=self._breaker_key(),
            )
        except Exception as exc:
            self._record_breaker(exc)
            raise
        record_success(self._breaker_key())
        # [wave-69 P0] one [LLM-CACHE] line per billed completion.
        try:
            _msg = result.generations[-1].message if result.generations else None
            _u = getattr(_msg, "usage_metadata", None)
            if isinstance(_u, dict) and _u:
                _details = _u.get("input_token_details") or {}
                _log_cache_line(
                    self._breaker_key(),
                    time.monotonic() - _t0,
                    {
                        "in": int(_u.get("input_tokens") or 0),
                        "out": int(_u.get("output_tokens") or 0),
                        "cache_read": int((_details or {}).get("cache_read") or 0),
                        "provider": _provider_tag(_msg),
                    },
                )
        except Exception:
            pass
        return result

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:  # type: ignore[override]
        cfg = _effective_retry_cfg(self)
        _super_agenerate = super()._agenerate

        async def _call():
            return await _super_agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)

        _t0 = time.monotonic()
        try:
            result = await _retry_classified_async(_call, cfg, model=self._breaker_key())
        except Exception as exc:
            self._record_breaker(exc)
            raise
        record_success(self._breaker_key())
        # [wave-69 P0] mirror of the _generate telemetry.
        try:
            _msg = result.generations[-1].message if result.generations else None
            _u = getattr(_msg, "usage_metadata", None)
            if isinstance(_u, dict) and _u:
                _details = _u.get("input_token_details") or {}
                _log_cache_line(
                    self._breaker_key(),
                    time.monotonic() - _t0,
                    {
                        "in": int(_u.get("input_tokens") or 0),
                        "out": int(_u.get("output_tokens") or 0),
                        "cache_read": int((_details or {}).get("cache_read") or 0),
                        "provider": _provider_tag(_msg),
                    },
                )
        except Exception:
            pass
        return result

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
        # [job-84 chemistwarehouse] With ``streaming=True`` (every litellm
        # model — get_llm sets it to dodge the proxy's ~60s non-stream 504)
        # langchain routes invoke() through ``_stream``, NOT ``_generate``:
        # the retry override above was dead code for code_writer, and the
        # first mid-stream transport death failed the whole phase. Retry wraps
        # the FULL consumption — a stream that dies mid-flight raises from
        # iteration, not from the call — then replays the buffered chunks.
        cfg = _effective_retry_cfg(self)
        _super_stream = super()._stream
        _t0 = time.monotonic()
        try:
            chunks = _retry_classified_sync(
                lambda: _consume_with_no_chunk_deadline(
                    _super_stream(messages, stop=stop, run_manager=run_manager, **kwargs),
                    _no_chunk_timeout(self),
                    model_tag=self._breaker_key(),
                    telemetry_job=_writer_stream_job(),
                ),
                cfg,
                model=self._breaker_key(),
            )
        except Exception as exc:
            self._record_breaker(exc)
            raise
        record_success(self._breaker_key())
        # [wave-69 P0] one [LLM-CACHE] line per billed completion — AFTER
        # record_success, OUTSIDE the retry lambda (one line = one billed
        # completion; failed retry attempts report no usage and stay
        # invisible here — bounded via spend reconciliation instead).
        _log_cache_line(self._breaker_key(), time.monotonic() - _t0,
                        _usage_from_chunks(chunks))
        yield from chunks

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
        # Async counterpart of ``_stream`` (LLM_ASYNC_EXECUTION path).
        cfg = _effective_retry_cfg(self)
        _super_astream = super()._astream
        _t0 = time.monotonic()

        async def _consume():
            # Async twin of the sync no-chunk watchdog: per-chunk wait_for —
            # unlike the sync lane, async cancellation is clean here (the
            # pending __anext__ is actually cancelled on timeout).
            timeout = _no_chunk_timeout(self)
            if timeout <= 0:
                return [
                    chunk
                    async for chunk in _super_astream(
                        messages, stop=stop, run_manager=run_manager, **kwargs
                    )
                ]
            chunks = []
            aiter = _super_astream(
                messages, stop=stop, run_manager=run_manager, **kwargs
            ).__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=timeout)
                except StopAsyncIteration:
                    return chunks
                except asyncio.TimeoutError as exc:
                    raise LLMNoChunkTimeout(
                        f"no chunk for {timeout:.0f}s (LLM_NO_CHUNK_TIMEOUT) — "
                        "abandoning stream attempt; classified retry handles it"
                    ) from exc
                chunks.append(chunk)

        try:
            chunks = await _retry_classified_async(_consume, cfg, model=self._breaker_key())
        except Exception as exc:
            self._record_breaker(exc)
            raise
        record_success(self._breaker_key())
        # [wave-69 P0] async mirror of the _stream telemetry.
        _log_cache_line(self._breaker_key(), time.monotonic() - _t0,
                        _usage_from_chunks(chunks))
        for chunk in chunks:
            yield chunk

    def _breaker_key(self) -> str:
        """Configured model string (prefix intact); falls back to model_name
        when get_llm didn't set the private attr (direct construction)."""
        return self._breaker_name or self.model_name

    def _record_breaker(self, exc: BaseException) -> None:
        """record_failure for health-class errors only (timeout/connection/5xx).
        Caller bugs (auth/bad-request) are config problems, not model health."""
        if isinstance(exc, _CALLER_BUG_ERRORS):
            return
        try:
            record_failure(self._breaker_key())
        except Exception:
            pass  # breaker bookkeeping must never mask the real exception


def _classified_retry_enabled() -> bool:
    try:
        return bool(getattr(settings, "LLM_CLASSIFIED_RETRY", True))
    except Exception:
        return True


def get_llm(
    model: str | None = None,
    temperature: float = 0.3,
    timeout: int | None = None,
    retry_cfg: dict | None = None,
    streaming: bool | None = None,
    max_tokens: int | None = None,
) -> ChatOpenAI:
    """Create a ChatOpenAI instance configured for the Z.AI API (or the LiteLLM
    proxy for ``litellm/``-prefixed models — see ``_provider_for``).

    The per-model circuit breaker (llm_breaker) is consulted here: if the
    requested model is tripped (N consecutive failures), the fallback model is
    used instead. Phase 2 adds classified per-call retry (max_retries=0 on the
    SDK; ``ClassifiedRetryChatOpenAI`` adds the classified layer) unless the
    ``LLM_CLASSIFIED_RETRY`` kill-switch is off. Pass ``timeout`` (seconds) to
    override the default ``LLM_REQUEST_TIMEOUT`` for short-lived calls (e.g.
    field discovery).

    Pass ``streaming=True`` to force SSE streaming for a specific lane
    (``None`` keeps the default: litellm-routed models only). [wave-58
    guardian change 4] the code_writer lane passes True — a non-streaming
    writer call burns its whole per-call budget in dead air before the first
    byte (RCA A7: CODE_WRITER_LLM_TIMEOUT=1500 against a window with less
    than that left, no chunk heartbeat, no watchdog), while a streamed call
    surfaces a first chunk in seconds and lets the no-chunk watchdog work.

    LiteLLM-prefixed models get ``streaming=True``: the proxy's gateway 504s a
    non-streaming request whose generation exceeds ~60s (measured), and the
    reasoning model routinely exceeds that on codegen. Streaming keeps bytes
    flowing — measured: non-stream 504 at 62s vs stream first-chunk 5.5s /
    full 11K chars over 119s. langchain's react loop consumes streamed chunks
    and assembles the final AIMessage identically, so behavior is unchanged.
    """
    requested = model or getattr(settings, "ZAI_MAIN_MODEL", "glm-5-turbo")
    # Config-error guard: a litellm/-prefixed model with routing unavailable
    # (disabled flag or missing key) must NOT silently fall through to Z.AI with
    # the UNSTRIPPED name — Z.AI 400s it ("modelCode: does not exist", caller-bug
    # class, no retry) and every LLM call dies instantly with zero diagnostics
    # (Railway job 6: 3 code_writer cycles, no tool calls, no draft). The prefix
    # is an explicit routing instruction; if it can't be honored, say so loudly.
    if requested.startswith(_litellm_prefixes()) and not _is_litellm_model(requested):
        raise RuntimeError(
            f"model '{requested}' requests the LiteLLM proxy but routing is "
            "unavailable (LITELLM_ENABLED=false or LITELLM_API_KEY missing/empty). "
            "Set LITELLM_API_KEY on the worker, or unset the prefix in "
            "CODE_WRITER_MODEL to return to Z.AI."
        )
    # ORDER IS LOAD-BEARING: breaker swap first (a litellm model falls back to
    # LITELLM_FALLBACK_MODEL, or to Z.AI direct when that's unset — [T3.13g]),
    # THEN resolve the provider from the swapped name, so base_url follows the
    # actual model.
    effective = effective_model(requested, fallback=_litellm_fallback(requested))
    base_url, api_key, model_name = _provider_for(effective)
    # [wave-58] a lane may force streaming (code_writer); None keeps the
    # litellm-only default (LiteLLM proxy: gateway 504s non-streaming gens
    # > ~60s, measured).
    streams = _is_litellm_model(effective) if streaming is None else bool(streaming)
    base_kwargs = dict(
        openai_api_base=base_url,
        openai_api_key=api_key,
        model=model_name,
        temperature=temperature,
        # Per-call HTTP timeout — the primary hang guard (a stuck request dies
        # here rather than hanging indefinitely).
        timeout=timeout if timeout is not None else getattr(settings, "LLM_REQUEST_TIMEOUT", 600),
        streaming=streams,
        # [wave-96 P1] langchain-openai ships an ASYNC-ONLY per-chunk watchdog
        # (stream_chunk_timeout, default 120s on genuine content silence —
        # keepalives don't reset it) that is TIGHTER than our own no-chunk
        # guard (LLM_NO_CHUNK_TIMEOUT=240s global / 300s writer lane; measured
        # writer first-chunk p95 141.3s). Dormant today (worker graph streams
        # sync; the field actuates only in _astream), but left alone it would
        # silently become the chunk-timing owner if any lane ever goes async.
        # None = our watchdog stays the single owner. tests/
        # test_wave96_llm_bumps.py pins it.
        stream_chunk_timeout=None,
    )
    # [wave-68] usage chunks on streamed lanes. langchain-openai auto-requests
    # stream_options.include_usage ONLY when no custom base_url is set — and we
    # always set one, so without this no streamed call carries usage_metadata
    # (all litellm lanes + the writer lane stream). LLM_STREAM_USAGE=0 is the
    # parachute for a provider that 400s on stream_options.
    if streams and getattr(settings, "LLM_STREAM_USAGE", True):
        base_kwargs["stream_usage"] = True
    # [wave-68 D4] explicit generation cap (admin Test action floor 1024 —
    # measured on glm-5.3-flash: a 64-token budget was consumed entirely by
    # reasoning). None = unset (react agents never cap: drowning risk).
    if max_tokens is not None:
        base_kwargs["max_tokens"] = max_tokens
    if _classified_retry_enabled():
        # Phase 2: max_retries=0 (no blind SDK retry) + classified retry layer.
        llm = ClassifiedRetryChatOpenAI(max_retries=0, **base_kwargs)
        # Breaker key = configured string (prefix intact), not the stripped name
        # sent to the server — keeps record/lookup coherent across the swap.
        llm._breaker_name = requested
        # [wave-52 candidate 6] per-agent ladder override (code_writer stretch).
        if retry_cfg:
            llm._retry_cfg_override = dict(retry_cfg)
        # [wave-68 D6.1] model identity for the [MODEL] telemetry row:
        # requested = the configured string; effective = post-breaker-swap,
        # prefixed form stripped iff the litellm provider is in play.
        llm._model_identity = {"requested": requested, "effective": effective}
        return llm
    # Kill-switch off → pre-Phase-2 behavior (blind SDK retry). Breaker not
    # recorded on this path (no retry-layer interception).
    llm = ChatOpenAI(max_retries=getattr(settings, "LLM_MAX_RETRIES", 5), **base_kwargs)
    llm._model_identity = {"requested": requested, "effective": effective}
    return llm


def get_main_llm(
    temperature: float = 0.3, streaming: bool | None = None
) -> ChatOpenAI:
    """Return the main model (glm-5-turbo) for subagent reasoning."""
    return get_llm(
        model=getattr(settings, "ZAI_MAIN_MODEL", "glm-5-turbo"),
        temperature=temperature,
        streaming=streaming,
    )


def get_small_llm(temperature: float = 0.3, timeout: int | None = None) -> ChatOpenAI:
    """Return the small / fast model for quick decisions.

    [wave-68] resolves the ``utility-small`` config row (url judge, captcha
    classifier, field discovery, nav traversal). The field-map adapter has
    its own key + 20s latency contract — ``get_field_map_llm``.
    """
    _model, _source = resolve_agent_model("utility-small")
    return get_llm(
        model=_model,
        temperature=temperature,
        timeout=timeout,
    )


def get_field_map_llm(temperature: float = 0.0, timeout: int | None = 20) -> ChatOpenAI:
    """[wave-68] The field-map adapter's client — its own config key because
    this leg is a designed ONE-SHOT with a ~20s budget (returns {} on any
    failure; resolver falls through to fuzzy/verbatim). A slow proxy model
    here silently degrades field mapping, so the key stays split from
    ``utility-small``."""
    _model, _source = resolve_agent_model("field-map")
    return get_llm(
        model=_model,
        temperature=temperature,
        timeout=timeout,
    )


# [wave-68] env source per configurable consumer. Mirrors the pre-existing
# seams exactly: code-writer rode CODE_WRITER_MODEL via AGENT_MODEL_SETTINGS
# (subagents.py:87-89); the get_small_llm consumers rode ZAI_SMALL_MODEL;
# every react agent rode ZAI_MAIN_MODEL.
_ENV_MODEL_SETTINGS = {
    "code-writer": "CODE_WRITER_MODEL",
    "field-map": "ZAI_SMALL_MODEL",
    "utility-small": "ZAI_SMALL_MODEL",
}


def resolve_agent_model(agent_key: str) -> tuple[str, str]:
    """Resolve the model for a configurable consumer → ``(model, source)``.

    DB read at AGENT-BUILD time (fresh per node-run — agents are constructed
    per run, so an admin flip is effective at the next phase). Never raises:
    a DB failure degrades to env with a WARNING. No caching (the read is one
    indexed row per agent build; ``django.core.cache`` is LocMem per-process
    and can't carry cross-process config — wave-68-bonus bug class).

    NOTE: only DB values are litellm-guarded. An env fallback that is itself
    litellm-prefixed with routing unavailable still raises at ``get_llm`` —
    today's behavior, unchanged.
    """
    if getattr(settings, "AGENT_MODEL_CONFIG_ENABLED", True):
        row_model = None
        try:
            # function-level import (this module must stay importable before
            # the app registry is populated — same contract as subagents.py).
            from scraper.models import AgentModelConfig

            row_model = (
                AgentModelConfig.objects
                .filter(agent=agent_key, enabled=True)
                .values_list("model", flat=True)
                .first()
            )
        except Exception:
            logger.warning(
                "[MODEL-CONFIG] %s: config row read failed (%s); falling "
                "back to env", agent_key, sys.exc_info()[0].__name__,
            )
            row_model = None
        value = (row_model or "").strip()
        if value:
            prefixed = value.startswith(_litellm_prefixes())
            if prefixed and not _is_litellm_model(value):
                # A litellm row with routing unavailable must not reach
                # get_llm's hard raise at build time — degrade to env and
                # tell the operator why their flip isn't taking effect.
                logger.warning(
                    "[MODEL-CONFIG] %s: row model '%s' requests the LiteLLM "
                    "proxy but routing is unavailable (LITELLM_ENABLED/"
                    "LITELLM_API_KEY); falling back to env", agent_key, value,
                )
            else:
                return value, "admin"
    env_attr = _ENV_MODEL_SETTINGS.get(agent_key, "ZAI_MAIN_MODEL")
    env_value = (getattr(settings, env_attr, "") or "").strip()
    if env_value:
        return env_value, "env"
    return "glm-5-turbo", "env"  # mirrors today's ""-coercion default
