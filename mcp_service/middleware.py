"""UsageAuditMiddleware — per-call accounting against the seam (arch §5).

Chain position: FIRST added = OUTERMOST (nothing can short-circuit a call
out of the accounting, including the visibility middleware's denials).
Hooks: ``on_call_tool`` AND ``on_list_tools`` — a tools/list is a row with
``tool="__list__"`` (mandate W4), and failing tools/calls ARE rows (D4).
Pre-auth 401s never reach middleware (the transport rejects first) and are
therefore correctly NOT rows (contract §5).

Ordering is mirror-first (contract §5): for every flushed batch, one JSON
log line per row — with EXACTLY the batch-row field names plus ``ts`` — is
written BEFORE the usage POST is attempted, so dropped rows are always
reconcilable (replay is ``grep | jq -c | curl``; duplicates accepted).

Buffering: rows accumulate and flush on count / interval / shutdown; the
e2e sets ``MCP_USAGE_FLUSH=eager`` so each row is POSTed before its call's
response returns (the D4 equality, no sleeps). Bounded retry: 3 attempts
per batch inside a 30 s ceiling (delays 0.5 s then 4 s — injectable for
tests), then the batch is dropped and counted, and ``dropped > 0`` is
always logged, whether the endpoint reports it or the middleware gives up.
A 413 (batch over the seam cap) drops immediately — retrying an oversized
batch into the same cap would be a storm, and the chunker below keeps
batches under the cap regardless.

LOG DISCIPLINE: the ONLY things ever logged are the closed row field set
(+ ts), integer counters, and the drop notices. No headers, no credential
material, no payloads — the usage POST carries the service secret and rows
carry only token_id/tool/ok/error_class/latency_ms/call_id.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from .upstream import (
    UpstreamHttpError,
    UpstreamTimeoutError,
    UpstreamTooLargeError,
    UpstreamUnavailableError,
)
from .visibility import ToolNotFoundError

# Closed row field set (contract §5) — drift-guarded by test_usage_d4.
USAGE_ROW_FIELDS = ("token_id", "tool", "ok", "error_class", "latency_ms", "call_id")

# Closed error-class vocabulary (contract §5).
TOOL_ERROR = "tool_error"
AUTHZ_DENIED = "authz_denied"
UPSTREAM_ERROR = "upstream_error"
TIMEOUT = "timeout"
INTERNAL = "internal"

# W6: a token-rate-limit rejection is a client-visible failure of the call
# with a known JSON-RPC code — the contract's vocabulary allows appending
# the code ("a JSON-RPC code may be appended, the vocabulary is the
# contract"), so the row says WHICH -32000 rejection it was rather than
# collapsing into the catch-all "internal" (which would misread a policy
# rejection as a server fault).
RATE_LIMITED = "tool_error:-32000"

LIST_TOOL_ROW_NAME = "__list__"

# [mcp-skills W3, contract §5 amendment] Skills/resources row sentinels:
# skills/list → __skills_list__; skills/get and resources/read of a
# skill:// URI → skill:<name> (the URI collapsed to the skill segment —
# attribution at skill granularity, and the longest value,
# "skill:scraper-troubleshooting-and-errors", fits tool's 64 chars);
# resources/list → __resources_list__ (this wave makes it non-empty for the
# first time — it is the enumeration channel any resources-capable client
# can walk, so leaving it unaccounted would be an operator blind spot
# bounded only by the token bucket).
SKILLS_LIST_ROW_NAME = "__skills_list__"
RESOURCES_LIST_ROW_NAME = "__resources_list__"
# [mcp-dashboard W1, cons-F7] Cross-container reciprocity: the Django-side
# READ plane keeps its own copy of these three sentinel names as
# PING_TOOL_NAMES in webapp/scraper/mcp_usage.py (hidden-by-default on
# read surfaces + 7-day purge; the write side here stays verbatim). The
# constants are deliberately NOT shared by import — separate containers,
# separate packages — and cannot drift silently because each side's suite
# pins them (Django: webapp/tests/test_mcp_usage_aggregation.py
# exact-tuple pin; service: mcp_service/tests/test_usage_d4.py sentinel
# pins).
SKILL_URI_PREFIX = "skill://"
# The two extension methods accounted via the generic on_request hook
# (FastMCP has no skills/*-specific hooks): STRICTLY keyed so nothing else
# double-counts and initialize stays unaccounted (named disposition).
SKILLS_METHODS = frozenset({"skills/list", "skills/get"})

MIRROR_LOGGER = "mcp.usage"

_logger = logging.getLogger(MIRROR_LOGGER)

# The mirror line is the DURABLE local record (contract §5: replay is
# `grep | jq | c | curl`) — it must actually reach a sink. With no handler
# configured, Python's lastResort handler prints WARNING+ only and INFO
# mirror lines would silently vanish. Give the logger its own stderr
# handler at INFO (propagate=False — root/uvicorn handlers would duplicate
# it), installed once, before anything records.
if not _logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class UsageAuditMiddleware(Middleware):
    def __init__(
        self,
        *,
        usage_url: str,
        service_secret: str,
        transport: httpx.AsyncBaseTransport | None = None,
        eager: bool = False,
        flush_count: int = 25,
        flush_interval_s: float = 30.0,
        retry_delays: tuple[float, ...] = (0.5, 4.0),
        batch_cap: int = 500,
        usage_timeout_s: float = 10.0,
    ) -> None:
        self._usage_url = usage_url
        self._service_secret = service_secret
        self._eager = bool(eager)
        self._flush_count = max(1, int(flush_count))
        self._flush_interval_s = float(flush_interval_s)
        self._retry_delays = tuple(retry_delays)
        self._batch_cap = max(1, int(batch_cap))
        self._buffer: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._last_flush_monotonic = time.monotonic()
        # Reconciliation counters (mirror log is the durable record).
        self.rows_recorded = 0
        self.rows_accepted = 0
        self.rows_dropped = 0
        self._client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=httpx.Timeout(float(usage_timeout_s)),
        )

    async def aclose(self) -> None:
        """Shutdown: final flush (mirror + POST attempt), then close."""
        try:
            await self._flush_all()
        finally:
            await self._client.aclose()

    # --- hooks ----------------------------------------------------------------

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        started = time.monotonic()
        name = context.message.name
        try:
            result = await call_next(context)
        except Exception as exc:
            await self._record_call(
                name, started, self._classify_exception(name, exc), context
            )
            raise
        if isinstance(result, ToolResult) and result.is_error:
            # Defensive: an error-shaped result that did not raise (the
            # framework converts some error paths into isError results).
            await self._record_call(name, started, TOOL_ERROR, context)
        else:
            await self._record_call(name, started, "", context)
        return result

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        started = time.monotonic()
        try:
            tools = await call_next(context)
        except Exception as exc:
            await self._record_call(
                LIST_TOOL_ROW_NAME,
                started,
                self._classify_exception("", exc),
                context,
            )
            raise
        await self._record_call(LIST_TOOL_ROW_NAME, started, "", context)
        return tools

    # --- [mcp-skills W3] skills/resources hooks (contract §5 amendment) ------

    async def on_request(self, context: MiddlewareContext, call_next):
        """Account ``skills/list`` + ``skills/get`` via method dispatch.

        ``on_request`` fires for EVERY post-auth request (initialize
        included — the rate limiter rides the same property), so the
        dispatch is STRICTLY keyed on the two extension method names:
        everything else passes through untouched (tools/call, tools/list,
        resources/* are accounted by their own specific hooks — keying here
        would double-count; initialize and resources/templates/list stay
        unaccounted, the named dispositions).
        """
        # Extension methods (skills/*) arrive as UNTYPED params dicts — not
        # in the SDK's typed request union — with the method name on the
        # CONTEXT (context.method); typed core models also carry .method.
        # Read both shapes.
        method = getattr(context, "method", None) or _message_field(
            context.message, "method"
        )
        if method not in SKILLS_METHODS:
            return await call_next(context)
        if method == "skills/list":
            row_name = SKILLS_LIST_ROW_NAME
            skill_name = ""
        else:  # skills/get — the row names the SKILL, not the raw URI.
            skill_name = _skill_name_from_uri(
                _message_field(context.message, "uri")
            )
            row_name = f"skill:{skill_name}" if skill_name else SKILLS_LIST_ROW_NAME
        started = time.monotonic()
        try:
            result = await call_next(context)
        except Exception as exc:
            await self._record_call(
                row_name, started, self._classify_skill_exception(skill_name, exc), context
            )
            raise
        await self._record_call(row_name, started, "", context)
        return result

    async def on_read_resource(self, context: MiddlewareContext, call_next):
        """Account ``resources/read`` of ``skill://`` URIs at skill
        granularity (URI collapsed to the skill segment). Non-skill
        resources pass through unaccounted — this server serves none today;
        if one ever appears it joins the templates/list disposition class
        until accounted deliberately."""
        uri = str(getattr(context.message, "uri", "") or "")
        if not uri.startswith(SKILL_URI_PREFIX):
            return await call_next(context)
        skill_name = _skill_name_from_uri(uri)
        row_name = f"skill:{skill_name}" if skill_name else SKILLS_LIST_ROW_NAME
        started = time.monotonic()
        try:
            result = await call_next(context)
        except Exception as exc:
            await self._record_call(
                row_name, started, self._classify_skill_exception(skill_name, exc), context
            )
            raise
        await self._record_call(row_name, started, "", context)
        return result

    async def on_list_resources(self, context: MiddlewareContext, call_next):
        started = time.monotonic()
        try:
            resources = await call_next(context)
        except Exception as exc:
            await self._record_call(
                RESOURCES_LIST_ROW_NAME,
                started,
                self._classify_exception(RESOURCES_LIST_ROW_NAME, exc),
                context,
            )
            raise
        await self._record_call(RESOURCES_LIST_ROW_NAME, started, "", context)
        return resources

    # --- recording --------------------------------------------------------------

    async def record(self, row: dict[str, Any]) -> None:
        """Append one closed-field row; flush when a trigger fires."""
        self._buffer.append(row)
        self.rows_recorded += 1
        now = time.monotonic()
        if (
            self._eager
            or len(self._buffer) >= self._flush_count
            or (self._buffer and now - self._last_flush_monotonic >= self._flush_interval_s)
        ):
            await self._flush_all()

    async def _record_call(
        self,
        tool: str,
        started: float,
        error_class: str,
        context: MiddlewareContext | None = None,
    ) -> None:
        token = get_access_token()
        token_id = None
        if token is not None:
            claims = getattr(token, "claims", None) or {}
            token_id = claims.get("token_id")
        if not isinstance(token_id, int):
            # No attributable token: contract §5 says pre-auth failures are
            # NOT rows. Post-auth this cannot happen; skip rather than forge.
            return
        await self.record(
            {
                "token_id": token_id,
                "tool": str(tool)[:64],
                "ok": error_class == "",
                "error_class": str(error_class or "")[:64],
                "latency_ms": int((time.monotonic() - started) * 1000),
                "call_id": _call_id(context)[:128],
            }
        )

    def _classify_exception(self, name: str, exc: Exception) -> str:
        from fastmcp.server.middleware.rate_limiting import RateLimitError

        if isinstance(exc, RateLimitError):
            # W6 token-bucket rejection (raised inside this middleware's
            # scope by the rate limiter's on_request) — accounted, and
            # distinctly classed (RATE_LIMITED above).
            return RATE_LIMITED
        if isinstance(exc, ToolNotFoundError):
            # Both disabled-tool and unknown-name denials raise this; the
            # served-name test recovers WHICH (authz_denied vs tool_error).
            from .tools import CATALOG_META

            return AUTHZ_DENIED if name in CATALOG_META else TOOL_ERROR
        if isinstance(exc, UpstreamTimeoutError):
            return TIMEOUT
        if isinstance(exc, (UpstreamHttpError, UpstreamUnavailableError)):
            return UPSTREAM_ERROR
        if isinstance(exc, UpstreamTooLargeError):
            return TOOL_ERROR
        if isinstance(exc, ToolError):
            return TOOL_ERROR
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return TIMEOUT
        return INTERNAL

    def _classify_skill_exception(self, skill_name: str, exc: Exception) -> str:
        """The _classify_exception CATALOG_META idiom, SERVED_SKILLS edition
        (plan §4): on the skills surface the framework raises ONE error
        shape for not-found (provider-omission: hidden and fabricated are
        the same path), so the class is recovered from the NAME — a denial
        for a served name is hidden-from-this-token (authz_denied), anything
        else is fabricated (tool_error). Rate-limit rejections keep their
        own class; timeouts on a served name classify as TIMEOUT (the
        served-name rule applies to DENIALS, i.e. not-found errors)."""
        from fastmcp.server.middleware.rate_limiting import RateLimitError

        if isinstance(exc, RateLimitError):
            return RATE_LIMITED
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError, UpstreamTimeoutError)):
            return TIMEOUT
        from .skills_provider import SERVED_SKILLS

        if skill_name in SERVED_SKILLS:
            not_found_shape = getattr(exc, "code", None)
            if not_found_shape is None or int(not_found_shape) == -32602:
                return AUTHZ_DENIED
        return TOOL_ERROR

    # --- flushing -----------------------------------------------------------------

    async def _flush_all(self) -> None:
        if not self._buffer:
            return
        async with self._lock:
            while self._buffer:
                batch = self._buffer[: self._batch_cap]
                del self._buffer[: len(batch)]
                self._last_flush_monotonic = time.monotonic()
                await self._flush_batch(batch)

    async def _flush_batch(self, batch: list[dict[str, Any]]) -> None:
        # MIRROR-FIRST: one JSON line per row, exactly the batch-row field
        # names + ts, written BEFORE any POST attempt (contract §5).
        for row in batch:
            _logger.info(
                json.dumps({**row, "ts": _now_iso()}, separators=(",", ":"))
            )

        payload = json.dumps({"calls": batch}, separators=(",", ":"))
        headers = {"X-MCP-Service-Secret": self._service_secret}

        attempts = 0
        while True:
            attempts += 1
            try:
                response = await self._client.post(
                    self._usage_url, content=payload, headers=headers
                )
            except httpx.HTTPError:
                response = None
            if response is not None and response.status_code == 200:
                self._account_accepted(response, batch)
                return
            if response is not None and response.status_code == 413:
                # Oversized batch: retrying into the same cap is a storm.
                self._drop_batch(batch, reason="seam refused the batch as too large")
                return
            if attempts >= 3:
                self._drop_batch(batch, reason="usage seam unreachable after retries")
                return
            delay = self._retry_delays[min(attempts - 1, len(self._retry_delays) - 1)]
            if delay > 0:
                await asyncio.sleep(delay)

    def _account_accepted(self, response: httpx.Response, batch: list[dict[str, Any]]) -> None:
        accepted = 0
        dropped = 0
        try:
            body = response.json()
            accepted = int(body.get("accepted", 0))
            dropped = int(body.get("dropped", 0))
        except (ValueError, TypeError, AttributeError):
            pass
        self.rows_accepted += accepted
        self.rows_dropped += dropped
        if dropped > 0:
            # Endpoint-side drops (unknown token_id mid-call race, malformed
            # rows): logged, never just a counter (contract §5).
            _logger.warning(
                "usage seam dropped %d row(s) (accepted %d of %d)",
                dropped,
                accepted,
                len(batch),
            )

    def _drop_batch(self, batch: list[dict[str, Any]], *, reason: str) -> None:
        self.rows_dropped += len(batch)
        _logger.warning(
            "dropped %d usage row(s): %s (mirror log lines retain the rows)",
            len(batch),
            reason,
        )


def _message_field(message: object, field: str):
    """Read ``field`` off a request message that is EITHER a typed SDK model
    (core methods) or a plain dict (extension methods — skills/* are not in
    the typed union). None when absent."""
    if isinstance(message, dict):
        return message.get(field)
    return getattr(message, field, None)


def _skill_name_from_uri(uri: object) -> str:
    """``skill://<name>/SKILL.md`` → ``<name>`` (empty when malformed)."""
    text = str(uri or "")
    if not text.startswith(SKILL_URI_PREFIX):
        return ""
    return text[len(SKILL_URI_PREFIX) :].split("/", 1)[0]


def _call_id(context: MiddlewareContext | None) -> str:
    """Request id when an MCP request context is active, else empty."""
    if context is None:
        return ""
    ctx = context.fastmcp_context
    if ctx is not None and ctx.request_context:
        try:
            return str(ctx.request_id or "")
        except Exception:  # noqa: BLE001 — defensive on SDK internals
            return ""
    return ""
