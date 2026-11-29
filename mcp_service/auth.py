"""DjangoTokenVerifier — bearer-token introspection against the django seam.

Wire contract: ``scratch/mcp/plan_contract.md`` §3 (request/response shapes)
and §7 (fail-closed matrix). Verified against the installed fastmcp 4.2.6 /
mcp 2.3.0 sources:

* ``fastmcp.server.auth.TokenVerifier`` — subclass hook is
  ``async verify_token(token) -> AccessToken | None``;
* ``fastmcp.server.auth.AccessToken`` (pydantic) — ``token``, ``client_id``,
  ``scopes``, ``expires_at`` (unix int — we leave it unset; expiry is
  enforced by the introspecting side, which collapses expired tokens to
  ``{"active": false}``), plus the free-form ``claims`` dict.

Fail-closed policy (contract §7): the ONE success condition is
``resp.status_code == 200 and body.get("active") is True`` — every other
outcome (any non-200, non-JSON, transport error, timeout, malformed active
body) returns ``None`` so the framework 401 is byte-identical for all
refusal causes. ``verify_token`` NEVER raises.

Anti-amplification (contract §8): introspection runs behind a non-blocking
concurrency gate (<= 32 in flight; over -> immediate fail-closed return,
never a queue), and ONLY definitive ``200 {"active": false}`` verdicts enter
the <= 5 s negative cache keyed on sha256(raw). Positives are NEVER cached
(instant revocation); operational failures (non-200/timeout) are never
cached either, so recovery is instant once the seam is healthy.

LOG DISCIPLINE: no logger calls in this module, ever — the request body
carries the raw MCP token and the response carries the decrypted upstream
ApiKey (mirrors webapp/scraper/api/mcp_seam.py).
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx
from fastmcp.server.auth import AccessToken, TokenVerifier

from . import config

# Bound the negative cache: an attacker spraying unique junk tokens must not
# grow it without limit. Expired entries drop first, then the whole table.
NEGATIVE_CACHE_MAX_ENTRIES = 4096


class _NonBlockingConcurrencyGate:
    """try-acquire semaphore with no awaiting.

    ``asyncio`` offers no ``Semaphore.acquire_nowait``, and a zero-timeout
    ``wait_for`` does not run the coroutine's first step — so the gate is a
    plain counter: the check-and-increment pair contains no ``await``, which
    makes it atomic within one event loop. Semantics match contract §8b:
    at most ``limit`` introspections in flight; over the limit -> immediate
    refusal, never a queue.
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._in_flight = 0

    def try_acquire(self) -> bool:
        if self._in_flight >= self._limit:
            return False
        self._in_flight += 1
        return True

    def release(self) -> None:
        if self._in_flight > 0:
            self._in_flight -= 1


class DjangoTokenVerifier(TokenVerifier):
    """Validates MCP bearer tokens via ``POST /api/mcp/introspect/``."""

    def __init__(
        self,
        base_url: str,
        service_secret: str,
        timeout_s: float = config.INTROSPECT_TIMEOUT_CEILING_S,
        max_concurrency: int = 32,
        negative_cache_ttl_s: float = config.NEGATIVE_CACHE_TTL_CEILING_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__()
        self._introspect_url = base_url.rstrip("/") + config.INTROSPECT_PATH
        self._service_secret = service_secret
        self._gate = _NonBlockingConcurrencyGate(max_concurrency)
        self._negative_cache_ttl_s = float(negative_cache_ttl_s)
        # sha256(hex) of invalid tokens -> monotonic expiry. ONLY inactive
        # verdicts (contract §3/§8d) — never a positive, never an operational
        # failure.
        self._negative_cache: dict[str, float] = {}
        # One shared client for the process lifetime: connection pooling +
        # the pinned no-redirect behavior. follow_redirects=False is the
        # contract §2 rule — a redirect means the path drifted, which must
        # fail loud (non-200 -> fail-closed None), never be silently followed.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_s)),
            follow_redirects=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- internals ---------------------------------------------------------

    def _cache_negative(self, key: str, now: float) -> None:
        self._negative_cache[key] = now + self._negative_cache_ttl_s
        if len(self._negative_cache) > NEGATIVE_CACHE_MAX_ENTRIES:
            live = {
                k: exp
                for k, exp in self._negative_cache.items()
                if exp > now
            }
            self._negative_cache = (
                live if len(live) <= NEGATIVE_CACHE_MAX_ENTRIES // 2 else {}
            )

    def _seam_headers(self) -> dict[str, str]:
        return {config.SEAM_SECRET_HEADER: self._service_secret}

    async def _post_introspect(self, token: str) -> httpx.Response:
        # RFC-7662 form-encoded body (contract §3): token=<raw>
        return await self._client.post(
            self._introspect_url,
            data={"token": token},
            headers=self._seam_headers(),
        )

    def _map_active_body(self, token: str, body: Any) -> AccessToken | None:
        """Contract §3 active body -> AccessToken, or None on a malformed one."""
        if not isinstance(body, dict):
            return None
        try:
            client_id = body["client_id"]
            if not isinstance(client_id, str) or not client_id:
                return None
            return AccessToken(
                token=token,
                client_id=client_id,
                scopes=["mcp"],
                claims={
                    "token_id": body["token_id"],
                    "enabled_tools": list(body.get("enabled_tools") or []),
                    # [mcp-skills W2, contract §3 amendment] 7th key, mapped
                    # verbatim like enabled_tools; absent on pre-amendment
                    # seam bodies -> [] -> provider fail-closed (deploy-skew
                    # safe in BOTH directions: an old service simply ignores
                    # the extra key).
                    "enabled_skills": list(body.get("enabled_skills") or []),
                    "upstream_api_key": body.get("upstream_api_key"),
                    "expires_at": body.get("expires_at"),
                },
            )
        except (KeyError, TypeError, ValueError):
            return None

    # --- TokenVerifier hook --------------------------------------------------

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token:
            return None

        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        expiry = self._negative_cache.get(key)
        if expiry is not None and expiry > now:
            return None  # recent definitive inactive verdict (§8d)

        if not self._gate.try_acquire():
            return None  # over the in-flight limit: immediate fail-closed (§8b)

        try:
            try:
                resp = await self._post_introspect(token)
            except httpx.HTTPError:
                # Unreachable / timeout / protocol error — operational
                # failure, NOT cached (recovery must be instant).
                return None
        finally:
            self._gate.release()

        if resp.status_code != 200:
            # 404 pre-migrate, 301 slash-drift, 302 login-redirect, 403, 5xx
            # — all collapse to the same fail-closed None (contract §7).
            return None

        try:
            body = resp.json()
        except ValueError:
            return None  # non-JSON body — fail closed

        if not isinstance(body, dict) or body.get("active") is not True:
            # Definitive inactive verdict -> negative cache (<= 5 s, §8d).
            self._cache_negative(key, time.monotonic())
            return None

        return self._map_active_body(token, body)

    # --- /health upstream probe ----------------------------------------------

    async def probe_upstream(self) -> bool:
        """Cheap seam reachability check for /health: introspect a fixed JUNK
        token and expect exactly ``200 {"active": false}``. Bypasses the
        negative cache and the concurrency gate (a saturated gate is not an
        upstream outage). Never raises."""
        try:
            resp = await self._client.post(
                self._introspect_url,
                data={"token": config.HEALTH_PROBE_TOKEN},
                headers=self._seam_headers(),
            )
        except httpx.HTTPError:
            return False
        if resp.status_code != 200:
            return False
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("active") is False
