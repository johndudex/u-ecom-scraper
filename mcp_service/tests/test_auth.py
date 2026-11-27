"""DjangoTokenVerifier — fail-closed matrix (contract §7) + claims mapping.

Two backends:
* UNIT: httpx.MockTransport drives every matrix cell deterministically —
  non-200s, non-JSON, transport errors, malformed active bodies, the
  negative cache, and the concurrency gate. The ACTIVE-path mapping is
  asserted here too (no real token fixture exists or is needed).
* LIVE seam: the django container's /api/mcp/introspect/ (DJANGO_BASE_URL)
  for the two fail-closed cases that need no fixtures — wrong service secret
  (403) and a junk token (200 {"active": false}).
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from mcp_service.auth import DjangoTokenVerifier
from mcp_service.tests.helpers import seam_secret

ACTIVE_BODY = {
    "active": True,
    "token_id": 42,
    "client_id": "partner-label",
    "enabled_tools": ["check_site", "list_jobs"],
    "upstream_api_key": "paired-raw-api-key",
    "expires_at": "2026-12-31T00:00:00Z",
}


def make_verifier(handler, **overrides) -> DjangoTokenVerifier:
    params: dict = {
        "base_url": "http://django-test:8000",
        "service_secret": "unit-service-secret",
        "transport": httpx.MockTransport(handler),
    }
    params.update(overrides)
    return DjangoTokenVerifier(**params)


# --- UNIT: active-path mapping (contract §3 -> AccessToken claims) ---------


async def test_active_body_maps_to_access_token() -> None:
    verifier = make_verifier(lambda req: httpx.Response(200, json=ACTIVE_BODY))
    access = await verifier.verify_token("raw-token-value")
    assert access is not None
    assert access.token == "raw-token-value"
    assert access.client_id == "partner-label"
    assert access.scopes == ["mcp"]
    assert access.claims["token_id"] == 42
    assert access.claims["enabled_tools"] == ["check_site", "list_jobs"]
    assert access.claims["upstream_api_key"] == "paired-raw-api-key"
    assert access.claims["expires_at"] == "2026-12-31T00:00:00Z"


async def test_request_shape_is_pinned_to_contract() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["content_type"] = request.headers.get("content-type", "")
        seen["secret"] = request.headers.get("X-MCP-Service-Secret", "")
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"active": False})

    verifier = make_verifier(handler)
    assert await verifier.verify_token("abc-token") is None  # inactive -> None

    assert seen["url"] == "http://django-test:8000/api/mcp/introspect/"
    assert seen["content_type"] == "application/x-www-form-urlencoded"
    assert seen["body"] == "token=abc-token"
    assert seen["secret"] == "unit-service-secret"


# --- UNIT: fail-closed matrix — EVERYTHING except 200+active:true -> None --


@pytest.mark.parametrize("status", [301, 302, 400, 403, 404, 500, 502, 503])
async def test_any_non_200_fails_closed(status: int) -> None:
    # Contract §7: 404 pre-migrate, 301 slash-drift, 302 login-redirect, 5xx —
    # every one collapses to None (-> identical 401 upstream).
    verifier = make_verifier(lambda req: httpx.Response(status, json={"active": True}))
    assert await verifier.verify_token("raw-token-value") is None


async def test_inactive_body_fails_closed() -> None:
    verifier = make_verifier(lambda req: httpx.Response(200, json={"active": False}))
    assert await verifier.verify_token("raw-token-value") is None


async def test_non_json_body_fails_closed() -> None:
    verifier = make_verifier(
        lambda req: httpx.Response(200, text="<html>maintenance</html>")
    )
    assert await verifier.verify_token("raw-token-value") is None


async def test_transport_error_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    verifier = make_verifier(handler)
    assert await verifier.verify_token("raw-token-value") is None


async def test_malformed_active_body_fails_closed() -> None:
    # active:true but the required keys are missing/garbled -> None, never a
    # half-mapped token.
    bad_bodies = [
        {"active": True},  # no client_id/token_id
        {"active": "true"},  # active is a string, not the literal True
        ["active"],  # not even an object
        None,
    ]
    for body in bad_bodies:
        verifier = make_verifier(
            lambda req, body=body: httpx.Response(200, json=body)
        )
        assert await verifier.verify_token("raw-token-value") is None


async def test_empty_token_short_circuits_to_none() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"active": False})

    verifier = make_verifier(handler)
    assert await verifier.verify_token("") is None
    assert calls == []  # no seam round trip for an empty bearer


# --- UNIT: negative cache (§8d) — invalid hashes ONLY, never a positive ----


async def test_negative_cache_suppresses_repeat_introspection() -> None:
    hits: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(1)
        return httpx.Response(200, json={"active": False})

    verifier = make_verifier(handler)
    assert await verifier.verify_token("junk") is None
    assert await verifier.verify_token("junk") is None
    assert len(hits) == 1  # second call served from the <=5s negative cache


async def test_negative_cache_never_caches_positives() -> None:
    hits: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(1)
        return httpx.Response(200, json=ACTIVE_BODY)

    verifier = make_verifier(handler)
    first = await verifier.verify_token("raw-token-value")
    second = await verifier.verify_token("raw-token-value")
    assert first is not None and second is not None
    assert len(hits) == 2  # every positive re-introspected: instant revocation


async def test_negative_cache_does_not_swallow_operational_failures() -> None:
    # A non-200/timeout is NOT a definitive inactive verdict — it must not be
    # cached, so recovery is instant once the seam is healthy again.
    responses: list[httpx.Response] = [
        httpx.Response(503),  # Django mid-deploy
        httpx.Response(200, json=ACTIVE_BODY),  # then healthy
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    verifier = make_verifier(handler)
    assert await verifier.verify_token("raw-token-value") is None
    assert await verifier.verify_token("raw-token-value") is not None


# --- UNIT: concurrency gate (§8b) — over the limit -> immediate None -------


async def test_saturated_gate_fails_closed_immediately() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(200, json={"active": False})

    verifier = make_verifier(handler, max_concurrency=1)
    first = asyncio.create_task(verifier.verify_token("tok-1"))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    loop_started = time.monotonic()
    second = await verifier.verify_token("tok-2")  # must NOT queue behind tok-1
    elapsed = time.monotonic() - loop_started

    assert second is None
    assert elapsed < 0.5, "over-limit introspection must fail closed immediately"

    release.set()
    assert await first is None
    await verifier.aclose()


# --- LIVE seam (django container) — fail-closed cases that need no fixture --


async def test_live_junk_token_returns_none() -> None:
    verifier = DjangoTokenVerifier(
        base_url=os.environ.get("DJANGO_BASE_URL", "http://django:8000"),
        service_secret=seam_secret(),
    )
    try:
        assert await verifier.verify_token("w4-junk-token-not-a-real-token") is None
    finally:
        await verifier.aclose()


async def test_live_wrong_service_secret_returns_none() -> None:
    verifier = DjangoTokenVerifier(
        base_url=os.environ.get("DJANGO_BASE_URL", "http://django:8000"),
        service_secret="definitely-the-wrong-service-secret",
    )
    try:
        # Live seam answers 403 {"error": "forbidden"} -> fail-closed None.
        assert await verifier.verify_token("w4-junk-token-not-a-real-token") is None
    finally:
        await verifier.aclose()


async def test_live_probe_upstream_reports_healthy_seam() -> None:
    # /health's upstream probe: junk-token introspect expecting 200
    # {"active": false} — the LIVE seam must answer exactly that.
    verifier = DjangoTokenVerifier(
        base_url=os.environ.get("DJANGO_BASE_URL", "http://django:8000"),
        service_secret=seam_secret(),
    )
    try:
        assert await verifier.probe_upstream() is True
    finally:
        await verifier.aclose()
