"""Upstream client — tool execution against the partner routes (arch §4.2).

One shared ``httpx.AsyncClient`` per process; every tool call is a plain
HTTP request to ``DJANGO_BASE_URL + /api/v1/...`` carrying the
introspection-delivered upstream key as ``X-API-Key`` (contract §4 — the
service holds it in memory per request and never logs, persists, or echoes
it; nothing in this module even formats it into a message).

Error mapping (contract §7): a non-2xx partner response becomes a ToolError
carrying ONLY the partner envelope's ``code``/``message`` (already
client-safe by spec) — never the URL, never headers, never tracebacks.
Transport failures collapse to two generic client-safe messages. The
exception subclasses carry the contract §5 ``error_class`` so the usage
middleware can account them without re-parsing anything.

Timeouts (arch §4.2): default 30 s; ``discover_fields`` 90 s (render ~25 s
+ LLM ~20 s + slack); the download path 120 s with the streaming-abort
byte cap (binding decision 2).

LOG DISCIPLINE: no logger calls in this module — request headers carry the
upstream key on every call.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastmcp.exceptions import ToolError

from . import config

DEFAULT_TIMEOUT_S = 30.0
DISCOVER_FIELDS_TIMEOUT_S = 90.0
DOWNLOAD_TIMEOUT_S = 120.0


class UpstreamHttpError(ToolError):
    """Partner answered non-2xx; message = envelope code/message ONLY. The
    parsed envelope body (code/message/details) rides as ``.body`` for callers
    that need structure (wave-94 consent guard); text stays the only
    client-visible surface."""

    error_class = "upstream_error"

    def __init__(self, text: str, body: dict | None = None) -> None:
        super().__init__(text)
        self.body = body


class UpstreamUnavailableError(ToolError):
    """Upstream unreachable — generic client-safe message, no transport detail."""

    error_class = "upstream_error"


class UpstreamTimeoutError(ToolError):
    """Upstream request timed out."""

    error_class = "timeout"


class UpstreamTooLargeError(ToolError):
    """Download exceeded the MCP-layer byte cap; message points at paging."""

    error_class = "tool_error"


def _envelope_message(body: Any) -> str | None:
    """``code: message`` from a partner error envelope, or None."""
    if not isinstance(body, dict):
        return None
    code = body.get("code")
    message = body.get("message")
    if isinstance(code, str) and code and isinstance(message, str) and message:
        return f"{code}: {message}"
    return None


class UpstreamClient:
    """HTTP-only proxy to the partner ``/api/v1/*`` routes."""

    def __init__(
        self,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        default_timeout_s: float = DEFAULT_TIMEOUT_S,
        download_cap_bytes: int | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._default_timeout_s = float(default_timeout_s)
        self.download_cap_bytes = (
            config.settings.download_cap_bytes
            if download_cap_bytes is None
            else int(download_cap_bytes)
        )
        # follow_redirects=False (contract §2): a redirect means a seam path
        # drifted, which must fail loud, never be silently followed.
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(self._default_timeout_s),
            follow_redirects=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- request -----------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        api_key: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """One partner call; returns the parsed JSON body (dict).

        Raises the Upstream*Error family on any failure — every message is
        client-safe (contract §7)."""
        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                timeout=(
                    httpx.Timeout(float(timeout_s))
                    if timeout_s is not None
                    else httpx.Timeout(self._default_timeout_s)
                ),
                headers={"X-API-Key": api_key},
            )
        except httpx.TimeoutException:
            raise UpstreamTimeoutError("upstream request timed out") from None
        except httpx.HTTPError:
            raise UpstreamUnavailableError("upstream service unavailable") from None

        if response.status_code < 200 or response.status_code >= 300:
            raise UpstreamHttpError(*self._error_parts(response))

        try:
            body = response.json()
        except ValueError:
            raise UpstreamHttpError("upstream returned an unreadable response") from None
        if not isinstance(body, dict):
            raise UpstreamHttpError("upstream returned an unreadable response")
        return body

    async def download_json(
        self,
        path: str,
        *,
        api_key: str,
        params: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Stream the download route with the byte cap (binding decision 2).

        Bytes are accumulated chunk-by-chunk and the stream is ABORTED the
        moment the cap is exceeded — an oversized body is never buffered in
        full. Over-cap raises UpstreamTooLargeError pointing at
        ``get_job_output`` paging."""
        cap = self.download_cap_bytes
        chunks: list[bytes] = []
        total = 0
        try:
            async with self._client.stream(
                "GET",
                path,
                params=params,
                timeout=(
                    httpx.Timeout(float(timeout_s or DOWNLOAD_TIMEOUT_S))
                ),
                headers={"X-API-Key": api_key},
            ) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    await response.aread()
                    raise UpstreamHttpError(*self._error_parts(response))
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > cap:
                        raise UpstreamTooLargeError(
                            "download exceeds the service size cap; use "
                            "get_job_output to page through the output"
                        )
                    chunks.append(chunk)
        except UpstreamTooLargeError:
            raise
        except httpx.TimeoutException:
            raise UpstreamTimeoutError("upstream request timed out") from None
        except httpx.HTTPError:
            raise UpstreamUnavailableError("upstream service unavailable") from None

        raw = b"".join(chunks)
        try:
            body = json.loads(raw)
        except ValueError:
            raise UpstreamHttpError("upstream returned an unreadable response") from None
        if not isinstance(body, dict):
            raise UpstreamHttpError("upstream returned an unreadable response")
        return body

    # --- internals ----------------------------------------------------------

    def _error_parts(self, response: httpx.Response) -> tuple[str, dict | None]:
        """Client-safe text for a non-2xx partner response: the envelope's
        code/message when present, else a generic refusal. NEVER the URL,
        the status line, headers, or a body that failed to parse. The
        parsed envelope body rides as the second element (None when it is
        not a dict) so callers that need structure (wave-94 consent guard)
        share the single parse instead of consuming ``response.json()``
        twice."""
        try:
            body = response.json()
        except ValueError:
            return "upstream request failed", None
        if not isinstance(body, dict):
            return "upstream request failed", None
        return _envelope_message(body) or "upstream request failed", body
