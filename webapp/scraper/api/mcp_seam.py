"""MCP service seam — the two Django-side endpoints (W3).

Normative wire shapes: ``scratch/mcp/plan_contract.md`` (§1 auth, §2 paths,
§3 introspect, §5 usage, §7 status table) — this module restates nothing and
invents nothing. Mounted in ``scraper/urls.py`` (the APP urlconf), never
``scraper/api/urls.py``: the partner urlconf is a guardian MUST-NOT.

LOG DISCIPLINE (contract §7, security B1): this module logs NOTHING on the
request path. The introspect body carries a raw MCP token and its response
carries the decrypted upstream ApiKey — both flow through this code, so
there is not a single logger call here; test 31 pins that discipline
against future "helpful" additions.

Auth model (contract §1): ``X-MCP-Service-Secret`` — deliberately NOT
``Authorization: Bearer`` so the seam secret can never be confused with an
MCP bearer token. Constant-time compare, FAIL-CLOSED on an unset setting
(empty never compares equal), and the internal-only source guard
(``MCP_SEAM_ALLOWED_CIDRS``). Any seam refusal is the ONE generic
``403 {"error": "forbidden"}`` — 401 is reserved for the MCP client-facing
layer, which never lives here.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
from datetime import timezone as dt_timezone
from functools import lru_cache

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from ..mcp_pairing import InvalidToken, PairingKeyNotConfigured, decrypt_paired_secret
from ..mcp_skills import SKILLS_MANIFEST
from ..models import McpToken, McpToolCall

SEAM_SECRET_HEADER = "X-MCP-Service-Secret"
# Mirrors api/auth.py:39 — a throttled stamp keeps introspection write-free
# in the steady state (contract §3: nobody "optimizes" it into the hot path).
LAST_USED_THROTTLE_SECONDS = 300
# Contract §5: batch cap 500 → 413, zero rows written.
USAGE_BATCH_CAP = 500
# Closed row field set (contract §5) — drift-guarded by the seam tests.
USAGE_ROW_FIELDS = ("token_id", "tool", "ok", "error_class", "latency_ms", "call_id")


def _seam_forbidden() -> JsonResponse:
    """The ONE seam refusal — byte-identical for wrong secret, missing
    secret, and disallowed source (no correct-guess oracle, contract §7)."""
    return JsonResponse({"error": "forbidden"}, status=403)


@lru_cache(maxsize=8)
def _allowed_networks(cidrs: str) -> tuple:
    """Parse the CIDR setting into networks. An unparseable entry is
    skipped — that NARROWS the guard (fail-closed direction), never widens
    it; a fully unparseable setting yields no networks = deny-all."""
    networks = []
    for part in str(cidrs or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _source_allowed(request: HttpRequest) -> bool:
    # REMOTE_ADDR only, deliberately NOT X-Forwarded-For: behind the compose
    # proxies XFF is client-supplied and trivially spoofable, which would
    # turn the internal-only guard into a header-writing exercise. An
    # unparseable/missing REMOTE_ADDR denies.
    remote = (request.META.get("REMOTE_ADDR") or "").strip()
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return False
    # v4-mapped v6 (::ffff:10.1.2.3) must match the v4 private entries —
    # stock ipaddress never cross-matches a mapped address into a v4
    # network, which silently denied peers behind v6-forwarding platforms
    # [deploy 2026-11-28]. Unwrapping is safe: the underlying v4 still has
    # to clear the SAME private ranges, so public v4 stays refused.
    if addr.version == 6:
        mapped = addr.ipv4_mapped  # None for native v6 (mesh ULA etc.)
        if mapped is not None:
            addr = mapped
    allowed = _allowed_networks(
        str(getattr(settings, "MCP_SEAM_ALLOWED_CIDRS", "") or "")
    )
    return any(addr in network for network in allowed)


def _seam_authorized(request: HttpRequest) -> bool:
    """Constant-time seam-secret check, fail-closed on an unset setting:
    an empty MCP_SERVICE_SECRET never compares equal to anything."""
    expected = str(getattr(settings, "MCP_SERVICE_SECRET", "") or "")
    if not expected:
        return False
    provided = request.headers.get(SEAM_SECRET_HEADER, "")
    if not provided:
        return False
    try:
        # compare_digest rejects non-ASCII str with TypeError — treat that
        # as a refusal rather than a 500.
        return secrets.compare_digest(provided, expected)
    except TypeError:
        return False


def _seam_guard(request: HttpRequest) -> JsonResponse | None:
    """Shared auth+source gate for both endpoints. Returns the 403 response
    when the caller is not the MCP service on the internal network."""
    if not _seam_authorized(request) or not _source_allowed(request):
        return _seam_forbidden()
    return None


def _iso_utc(dt) -> str:
    """UTC ISO-8601 in the contract §3 Z form (``2026-12-31T00:00:00Z``)."""
    # datetime.timezone.utc, not the timezone.utc alias removed in Django 5.
    value = dt.astimezone(dt_timezone.utc) if timezone.is_aware(dt) else dt
    return value.isoformat().replace("+00:00", "Z")


def _inactive() -> dict:
    # EXACTLY this dict — byte-identical for unknown/revoked/expired/
    # inactive-owner/undecryptable. No reason fields, no
    # `revoked`, no `scope`: one spelling of one fact (contract §3).
    return {"active": False}


def _introspect_token(raw: str):
    """Resolve a raw token to a fully-active McpToken, or None.

    Active requires (contract §3/§4): hash hit AND not revoked AND not
    expired AND a paired ApiKey exists AND its owner is not inactive AND
    the paired key itself is not revoked — the upstream auth-state
    machine (api/auth.py) would 403 such pairings on every call, so
    introspection refuses early, byte-identically.

    [wave-87] An ADMIN (superuser)-owned pairing introspects like any
    key — an admin's key is admin-read by design, so there is no
    superuser-owner refusal to mirror anymore.
    """
    if not raw:
        return None
    token = (
        McpToken.objects.select_related("api_key", "api_key__user")
        .filter(key_hash=McpToken.hash_key(raw))
        .first()
    )
    if token is None or not token.is_active:  # revoked / expired
        return None
    api_key = token.api_key
    if api_key is None or api_key.revoked_at is not None:
        return None
    owner = api_key.user
    if not owner.is_active:
        return None
    return token


@csrf_exempt
@require_POST
def introspect(request: HttpRequest) -> JsonResponse:
    """``POST /api/mcp/introspect/`` — RFC-7662 form-encoded
    ``token=<raw>``, ALWAYS 200, activeness in the body (contract §3)."""
    refusal = _seam_guard(request)
    if refusal is not None:
        return refusal

    raw = request.POST.get("token", "")
    token = _introspect_token(raw)
    if token is None:
        return JsonResponse(_inactive())

    try:
        # The ONLY consumer of paired_key_secret: the decrypted raw goes
        # into this response body alone (service-secret gated, internal
        # network only) — never a log, never the admin.
        upstream_api_key = decrypt_paired_secret(token.paired_key_secret)
    except (InvalidToken, PairingKeyNotConfigured, ValueError, TypeError):
        # Tampered cipher or rotated pairing key — fail closed, and collapse
        # into the byte-identical inactive body (no oracle on WHY).
        return JsonResponse(_inactive())

    # Throttled last_used_at stamp — one UPDATE per 300s per token.
    now = timezone.now()
    if (
        not token.last_used_at
        or (now - token.last_used_at).total_seconds() > LAST_USED_THROTTLE_SECONDS
    ):
        McpToken.objects.filter(pk=token.pk).update(last_used_at=now)

    return JsonResponse(
        {
            "active": True,
            "token_id": token.pk,
            "client_id": token.name or token.prefix,
            "enabled_tools": sorted(
                token.enabled_tools.filter(is_active=True).values_list(
                    "name", flat=True
                )
            ),
            # [mcp-skills W2, contract §3 amendment] 7th key: sorted ∩
            # frozen manifest — stale names drop silently (the same
            # degradation stale enabled_tools names have service-side).
            # The service maps it verbatim into claims; the provider
            # intersects again with the served filesystem. Absent on
            # pre-amendment bodies -> [] -> zero skills (fail-closed).
            "enabled_skills": sorted(
                set(token.enabled_skills or []) & set(SKILLS_MANIFEST)
            ),
            "upstream_api_key": upstream_api_key,
            "expires_at": _iso_utc(token.expires_at) if token.expires_at else None,
        }
    )


def _clean_usage_row(row) -> dict | None:
    """Validate one batch row against the CLOSED field set (contract §5).

    Returns McpToolCall kwargs, or None (row dropped + counted — never a
    500, never retried into a storm). Unknown extra keys are IGNORED, not
    rejected: only the closed set below is ever persisted, so nothing a
    client appends can leak into storage. ``tool`` is a free string
    snapshot — ``__list__`` and since-deactivated names are first-class.
    """
    if not isinstance(row, dict):
        return None
    token_id = row.get("token_id")
    if isinstance(token_id, bool) or not isinstance(token_id, int):
        return None
    tool = row.get("tool")
    if not isinstance(tool, str) or not tool or len(tool) > 64:
        return None
    ok = row.get("ok")
    if not isinstance(ok, bool):
        return None
    error_class = row.get("error_class") or ""
    if not isinstance(error_class, str) or len(error_class) > 64:
        return None
    latency_ms = row.get("latency_ms")
    if latency_ms is not None and (
        isinstance(latency_ms, bool) or not isinstance(latency_ms, int)
    ):
        return None
    call_id = row.get("call_id") or ""
    if not isinstance(call_id, str) or len(call_id) > 128:
        return None
    return {
        "token_id": token_id,
        "tool": tool,
        "ok": ok,
        "error_class": error_class,
        "latency_ms": latency_ms,
        "call_id": call_id,
    }


@csrf_exempt
@require_POST
def usage(request: HttpRequest) -> JsonResponse:
    """``POST /api/mcp/usage/`` — batched JSON usage write-back into
    McpToolCall (contract §5). Server-side created_at only; bulk_create;
    unknown token_id / malformed rows are dropped and counted."""
    refusal = _seam_guard(request)
    if refusal is not None:
        return refusal

    try:
        body = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid_body"}, status=400)
    if not isinstance(body, dict) or not isinstance(body.get("calls"), list):
        return JsonResponse({"error": "invalid_body"}, status=400)

    calls = body["calls"]
    if len(calls) > USAGE_BATCH_CAP:
        # Abuse bound: refuse the WHOLE batch, write zero rows.
        return JsonResponse({"error": "batch_too_large"}, status=413)

    cleaned = [row for row in (_clean_usage_row(c) for c in calls) if row]
    known_ids = set(
        McpToken.objects.filter(
            id__in={row["token_id"] for row in cleaned}
        ).values_list("id", flat=True)
    )
    rows = [row for row in cleaned if row["token_id"] in known_ids]

    if rows:
        McpToolCall.objects.bulk_create(McpToolCall(**row) for row in rows)

    return JsonResponse({"accepted": len(rows), "dropped": len(calls) - len(rows)})
