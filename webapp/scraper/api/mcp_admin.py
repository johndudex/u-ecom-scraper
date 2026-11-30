"""MCP admin plane — operator-key auth + view guard + the 13 REST handlers
(scratch/mcp_admin_api/plan.md §2-§3; W1 auth plane, W2 endpoints).

The management surface mounts at ``/api/mcp/admin/*`` (mounted in
``scraper/urls.py`` — the app urlconf; the PARTNER urlconf
``scraper/api/urls.py`` is a guardian MUST-NOT). W1's auth plane (below):
- ``resolve_operator_key(request)`` — Bearer-only verification, house
  hash-lookup semantics (mirrors ``api/auth.py:resolve_api_key``):
  missing/non-Bearer/empty → 401; hash miss → 401 BYTE-IDENTICAL to missing
  (one constant body — no oracle; a ``pk_``/``mcp_`` presentation is just a
  miss in the operator table); revoked → 403; owner inactive → 403; staff
  scope whose owner lost ``is_staff`` → 403; self scope with superuser owner
  → 403 (§1.1: such a key could only ever mint-refuse — refuse at source).
  ``X-API-Key`` is NEVER read here. No prefix parsing or format sniffing
  before the hash (a format check would ADD an oracle, not remove one).
- ``operator_view(methods, scope_required=None, superuser=False)`` — the
  guard pipeline: csrf_exempt OUTERMOST (bearer auth, no cookies — no session
  fallback ever) → require_http_methods → resolve → scope/superuser gates →
  global per-key rate limit → handler → ApiError envelope.
- Local admin-worded error factories (partner ``errors.py`` is untouched;
  the envelope {code, message, details?} is reused).
- Dedicated mint/resync budgets (the discovery pattern, ``ratelimit.py:49``)
  with namespaced keys that never collide with partner buckets.

W2 handlers (plan §3, normative row-by-row): POST/GET ``tokens/``, GET/PATCH
``tokens/<id>/``, POST ``tokens/<id>/revoke``, GET ``tools/``, GET/PATCH
``tools/<id>/``, POST ``tools/<id>/deactivate|activate``, POST
``tools/resync``, GET ``usage/``, GET ``audit/``. NO DELETE ROUTE anywhere
(revoke is the lifecycle — parity with the admin's ``has_delete_permission →
False``). Lists reuse the house envelope {<rows>, page, page_size,
total_items, total_pages}; errors reuse {code, message, details?}.

ZERO-LOG DISCIPLINE (security F9): the Authorization header carries the raw
``opk_`` — this module logs NOTHING on any raw-carrying path except ONE
ERROR line per 500 carrying trace_id + method + path ONLY (never headers,
never exc_info — a traceback is more surface than the pin allows).
"""
from __future__ import annotations

import functools
import json
import logging
import re
import secrets
import time
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpRequest, JsonResponse
from django.urls import path
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .. import mcp_pairing, mcp_usage
from ..mcp_skills import SKILLS_MANIFEST, full_skill_set
from ..models import (
    ApiKey,
    McpAdminAudit,
    McpToken,
    McpTool,
    McpToolCall,
    OperatorKey,
)
from . import errors
from .ratelimit import check_rate_limit

logger = logging.getLogger("scraper.api.mcp_admin")

# Throttled last_used_at stamp (house 300s idiom, api/auth.py:37-40) with the
# plan's per-process dict guard: one stamp per key per 300s per process, and
# the DB stamp is consulted too so a cold process doesn't re-stamp a fresh
# row. Harmless under multi-process gunicorn (n3 — at worst a few extra
# stamps).
LAST_USED_THROTTLE_SECONDS = 300
_last_used_stamps: dict[int, float] = {}

# Dedicated admin-plane budgets (plan §2.2): mint 6 rpm + 1 concurrent per
# key, lock TTL 10s; resync 2 rpm + 1 concurrent, lock TTL 30s. Both TTLs
# exceed their request budgets — a lock never outlives its request.
ADMIN_MINT_RPM = 6
ADMIN_MINT_LOCK_TTL = 10
ADMIN_RESYNC_RPM = 2
ADMIN_RESYNC_LOCK_TTL = 30


# ── error factories (local + admin-worded; errors.py stays untouched) ───────


def unauthorized_admin() -> errors.ApiError:
    """The ONE 401 — deterministic body, raised identically for missing,
    malformed, and unknown credentials (no oracle)."""
    return errors.ApiError(401, "unauthorized", "Missing or invalid operator key.")


def forbidden_admin(reason: str = "Operator key refused.") -> errors.ApiError:
    return errors.ApiError(403, "forbidden", reason)


def token_limit_reached(limit: int) -> errors.ApiError:
    """409 — the /intake/tokens cap code vocabulary (api/tokens.py:105-111)."""
    return errors.ApiError(
        409,
        "token_limit_reached",
        "Active token limit reached for this service user.",
        {"limit": limit},
    )


def pairing_not_configured() -> errors.ApiError:
    """503 — chosen over reusing the partner ``not_ready`` for precision
    (consistency F11); the registry text in the spec records the choice."""
    return errors.ApiError(
        503,
        "pairing_not_configured",
        "MCP pairing is not configured on this deployment.",
    )


def validation_failed_admin(
    message: str, details: dict | None = None
) -> errors.ApiError:
    return errors.ApiError(422, "validation_failed", message, details)


# ── §2.1 Bearer verification ─────────────────────────────────────────────────


def resolve_operator_key(request):
    """Resolve ``Authorization: Bearer <raw opk_…>`` → ``(owner, key)``.

    Reads ONLY the Authorization header. Raises :class:`errors.ApiError`
    (401/403) per the state machine in the module docstring. Success stamps
    ``last_used_at`` (throttled) and returns ``(owner, operator_key)``.
    """
    header = request.headers.get("Authorization", "").strip()
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise unauthorized_admin()
    raw = parts[1].strip()
    if not raw:
        raise unauthorized_admin()
    key = (
        OperatorKey.objects.filter(key_hash=OperatorKey.hash_key(raw))
        .select_related("owner")
        .first()
    )
    if key is None:
        # Byte-identical to the missing-credential 401 (no oracle): a valid
        # partner ApiKey (pk_…) or MCP bearer (mcp_…) presented here is just
        # a miss in the operator table — the same bytes as garbage.
        raise unauthorized_admin()
    if key.revoked_at is not None:
        raise forbidden_admin("Operator key has been revoked.")
    owner = key.owner
    if not owner.is_active:
        raise forbidden_admin("Owning account is inactive.")
    if key.scope == OperatorKey.SCOPE_STAFF and not owner.is_staff:
        # The key outlived its owner's staff bit.
        raise forbidden_admin(
            "Staff-scope operator key requires an active staff account."
        )
    if key.scope == OperatorKey.SCOPE_SELF and owner.is_superuser:
        raise forbidden_admin(
            "Self-scope operator keys cannot belong to superusers."
        )
    _stamp_last_used(key)
    return owner, key


def _stamp_last_used(key) -> None:
    """Throttled 300s last_used_at stamp (per-process dict + DB guard)."""
    now_mono = time.monotonic()
    last = _last_used_stamps.get(key.pk)
    if last is not None and now_mono - last < LAST_USED_THROTTLE_SECONDS:
        return
    db_last = key.last_used_at
    if db_last is not None and (
        timezone.now() - db_last
    ).total_seconds() < LAST_USED_THROTTLE_SECONDS:
        _last_used_stamps[key.pk] = now_mono
        return
    _last_used_stamps[key.pk] = now_mono
    OperatorKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())


# ── §2.2 the guard pipeline ──────────────────────────────────────────────────


def operator_view(methods, scope_required=None, superuser=False):
    """Wrap an admin-plane handler: csrf_exempt → require_http_methods →
    resolve_operator_key → scope/superuser gates → global per-key rate limit
    → handler → ApiError envelope.

    ``scope_required="staff"`` refuses self-scope keys (403) — the §2.3
    staff-only rows; ``scope_required=None`` admits both scopes (tenancy is
    the handler's business). ``superuser=True`` additionally demands
    ``owner.is_superuser`` (the resync row — parity with the admin action's
    superuser gate). On success the handler finds the resolved principal on
    ``request.mcp_admin_owner`` / ``request.mcp_admin_key``.

    W2 mounts handlers with this guard; the rate-limit identity is the
    unique key_hash prefix (``"mcpadmin:"`` namespace — never the partner
    buckets), per api/views.py:29-41.
    """

    def decorator(fn):
        @csrf_exempt
        @require_http_methods(methods)
        @functools.wraps(fn)
        def wrapped(request, *args, **kwargs):
            try:
                owner, op_key = resolve_operator_key(request)
                if (
                    scope_required is not None
                    and op_key.scope != scope_required
                ):
                    raise forbidden_admin(
                        "This endpoint requires a staff-scope operator key."
                    )
                if superuser and not owner.is_superuser:
                    raise forbidden_admin(
                        "This endpoint requires a superuser operator."
                    )
                retry_after = check_rate_limit(
                    "mcpadmin:" + op_key.key_hash[:16]
                )
                if retry_after is not None:
                    resp = JsonResponse(
                        errors.rate_limited("10 req/s (burst 30)").body(),
                        status=429,
                    )
                    resp["Retry-After"] = str(retry_after)
                    return resp
                request.mcp_admin_owner = owner
                request.mcp_admin_key = op_key
                return fn(request, *args, **kwargs)
            except errors.ApiError as e:
                resp = JsonResponse(e.body(), status=e.status)
                if e.status == 429:
                    # Honor a limit-specific wait when the raiser knows it
                    # (mint/resync budgets in W2) — api_view's lesson.
                    resp["Retry-After"] = str(e.details.get("retry_after", 1))
                return resp
            except Exception:
                # The ONE permitted log line on this plane: trace_id +
                # method + path ONLY. No exc_info (a traceback is more
                # surface than the pin allows) and NEVER a header — the
                # Authorization header carries the raw opk_.
                e = errors.internal_error()
                logger.error(
                    "mcp admin 500 (%s) %s %s",
                    e.details.get("trace_id", ""),
                    request.method,
                    request.path,
                )
                return JsonResponse(e.body(), status=500)

        # W3: record the verb list on the OUTERMOST wrapper so the module's
        # own urlconf can carry it — admin_endpoint_table() (docs drift pin,
        # plan §5.2) derives METHODS from callback.require_methods, and this
        # Django (5.2) does NOT stamp that attribute itself (verified).
        wrapped.require_methods = [m.upper() for m in methods]
        return wrapped

    return decorator


# ── §2.2 dedicated budgets (mint / resync) ───────────────────────────────────


def _conn():
    from scraper.services import _get_redis

    return _get_redis()


def check_mint_rate(key_id: str) -> int | None:
    """POST tokens/ budget (plan §2.2): 6 req/min per key AND 1 concurrent
    mint per key. Returns Retry-After seconds if over either limit (and
    takes the slot lock), else None. Over-budget takes release-the-slot
    semantics (ratelimit.py:68-72) so a queued retry is never blocked by a
    lock held by nobody. Fail-open like every house limiter: limits are
    protection, not auth."""
    try:
        conn = _conn()
        now = time.time()
        minute_key = f"rl:mcpadmin-mint:{key_id}:m:{int(now // 60)}"
        lock_key = f"rl:mcpadmin-mint:{key_id}:lock"
        pipe = conn.pipeline()
        pipe.incr(minute_key)
        pipe.expire(minute_key, 70)
        pipe.set(lock_key, "1", nx=True, ex=ADMIN_MINT_LOCK_TTL)
        count, _, got_lock = pipe.execute()
        if not got_lock:
            return ADMIN_MINT_LOCK_TTL
        if int(count) > ADMIN_MINT_RPM:
            conn.delete(lock_key)
            return 60 - int(now % 60)
        return None
    except Exception:
        return None


def release_mint_slot(key_id: str) -> None:
    """Free the per-key concurrent-mint slot (handler finally-block, W2)."""
    try:
        _conn().delete(f"rl:mcpadmin-mint:{key_id}:lock")
    except Exception:
        pass


def check_resync_rate(key_id: str) -> int | None:
    """POST tools/resync budget (plan §2.2): 2 req/min per key AND 1
    concurrent resync per key (the seed + service fetch are heavy), lock TTL
    30s — a lock never outlives its request. Same release-on-over-budget
    semantics as the mint budget; fail-open."""
    try:
        conn = _conn()
        now = time.time()
        minute_key = f"rl:mcpadmin-resync:{key_id}:m:{int(now // 60)}"
        lock_key = f"rl:mcpadmin-resync:{key_id}:lock"
        pipe = conn.pipeline()
        pipe.incr(minute_key)
        pipe.expire(minute_key, 70)
        pipe.set(lock_key, "1", nx=True, ex=ADMIN_RESYNC_LOCK_TTL)
        count, _, got_lock = pipe.execute()
        if not got_lock:
            return ADMIN_RESYNC_LOCK_TTL
        if int(count) > ADMIN_RESYNC_RPM:
            conn.delete(lock_key)
            return 60 - int(now % 60)
        return None
    except Exception:
        return None


def release_resync_slot(key_id: str) -> None:
    """Free the per-key concurrent-resync slot (handler finally-block, W2)."""
    try:
        _conn().delete(f"rl:mcpadmin-resync:{key_id}:lock")
    except Exception:
        pass


# ═════════════════════════════════════════════════════════════════════════════
# W2 — the 13 endpoints (plan §3). NO DELETE ROUTE anywhere: revoke is the
# lifecycle (parity with admin.py's has_delete_permission → False).
# ═════════════════════════════════════════════════════════════════════════════

# Decision 6: max 3 ACTIVE pairs per service user (active = McpToken.revoked_at
# is null; revoke frees a slot). Enforced INSIDE the mint transaction.
MAX_ACTIVE_TOKEN_PAIRS = 3

# MCP-spec-legal tool names (models.py's RegexValidator).
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

# Client-visible description guard (plan §3 row 8 — a deliberate tightening
# over the admin form, documented): refuse scheme-bearing and hostname-like
# strings. The admin form relies on hand-vetting; the API cannot.
_HOSTISH_RE = re.compile(
    r"(://|localhost"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
    r"|[.-]internal\b|[.-]local\b|railway\.app)",
    re.IGNORECASE,
)

# D8-as-amended: no mcp_/pk_/opk_ raw shape ever lands in an audit detail —
# swept at write time, test-pinned.
_RAW_SHAPE_RE = re.compile(r"(?:mcp_|pk_|opk_)[A-Za-z0-9_-]{43,}")


def _iso(dt) -> str | None:
    """UTC ISO-8601 Z form (house idiom, writers.py:428)."""
    if dt is None:
        return None
    return dt.isoformat().replace("+00:00", "Z")


def _sanitize_detail(text: str) -> str:
    return _RAW_SHAPE_RE.sub("<redacted>", text)


def _audit(request: HttpRequest, action: str, target: str, detail: str = "") -> None:
    """Append one McpAdminAudit row (W0 decision 4). Reads are NEVER audited."""
    McpAdminAudit.objects.create(
        actor=request.mcp_admin_owner,
        operator_key=request.mcp_admin_key,
        operator_prefix=request.mcp_admin_key.prefix,
        action=action,
        target=target[:128],
        detail=_sanitize_detail(detail),
    )


def _json_body(request: HttpRequest) -> dict:
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise validation_failed_admin("Request body must be a JSON object.")
    if not isinstance(data, dict):
        raise validation_failed_admin("Request body must be a JSON object.")
    return data


def _parse_bool(value, default=None):
    """Lenient boolean query param: true/1/yes, false/0/no; else `default`."""
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return default


def _parse_expires(value):
    """Optional ISO-8601 expiry or null → aware datetime / None (422 on junk)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise validation_failed_admin(
            "expires_at must be an ISO-8601 timestamp or null."
        )
    dt = parse_datetime(value)
    if dt is None:
        raise validation_failed_admin(
            "expires_at must be an ISO-8601 timestamp or null."
        )
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _paginate(request, qs):
    """House list envelope pagination (mirrors api/readers.py:280-298):
    page 1-based, page_size 1..100 default 20; bad values → 422
    invalid_page_size; over-range page → 422 invalid_page."""
    try:
        page = max(1, int(request.GET.get("page", 1)))
        page_size = int(request.GET.get("page_size", 20))
        if not 1 <= page_size <= 100:
            raise ValueError
    except (TypeError, ValueError):
        raise errors.ApiError(
            422, "invalid_page_size", "page must be >= 1 and page_size in [1, 100]."
        )
    paginator = Paginator(qs, page_size)
    if page > paginator.num_pages and paginator.num_pages > 0:
        raise errors.ApiError(
            422, "invalid_page", f"page must be <= {paginator.num_pages}."
        )
    return paginator.page(page).object_list, page, page_size, paginator


def _list_response(request, qs, key: str, serialize) -> JsonResponse:
    rows, page, page_size, paginator = _paginate(request, qs)
    return JsonResponse(
        {
            key: [serialize(row) for row in rows],
            "page": page,
            "page_size": page_size,
            "total_items": paginator.count,
            "total_pages": paginator.num_pages,
        }
    )


def _is_staff_key(request) -> bool:
    return request.mcp_admin_key.scope == OperatorKey.SCOPE_STAFF


# ── tokens: serialization + tenancy helper ───────────────────────────────────


def _token_queryset():
    return (
        McpToken.objects.select_related(
            "api_key", "api_key__user", "created_by"
        ).annotate(tool_count=Count("enabled_tools"))
    )


def _token_row(token, staff: bool) -> dict:
    """Row fields (plan §3 row 2). NEVER key_hash/paired_key_secret/api_key
    id; created_by is STAFF-ONLY (consistency F2 + security F10)."""
    tool_count = getattr(token, "tool_count", None)
    if tool_count is None:  # annotation lost after refresh_from_db
        tool_count = token.enabled_tools.count()
    row = {
        "id": token.pk,
        "prefix": token.prefix,
        "name": token.name,
        "service_user": token.api_key.user_id,
        "tool_count": tool_count,
        "created_at": _iso(token.created_at),
        "expires_at": _iso(token.expires_at),
        "last_used_at": _iso(token.last_used_at),
        "revoked_at": _iso(token.revoked_at),
        "is_active": token.is_active,
    }
    if staff:
        row["created_by"] = token.created_by_id
    return row


def _token_detail_response(request, token) -> JsonResponse:
    staff = _is_staff_key(request)
    body = _token_row(token, staff)
    body["enabled_tools"] = sorted(
        token.enabled_tools.values_list("name", flat=True)
    )
    # [mcp-skills W2] Detail (and therefore PATCH, which returns this
    # builder) carries the EFFECTIVE set — sorted ∩ manifest, the same
    # projection the seam emits; list rows stay without the key (§2 scoping).
    body["enabled_skills"] = sorted(
        set(token.enabled_skills or []) & set(SKILLS_MANIFEST)
    )
    return JsonResponse(body)


def _get_token(request, token_id: int) -> McpToken:
    """Tenancy (decision 7): self scope = token.api_key.user == owner. The
    foreign-owned-id 404 body is BYTE-EQUAL to the nonexistent-id 404 — one
    queryset filter, one error construction (security F5)."""
    qs = _token_queryset()
    if not _is_staff_key(request):
        qs = qs.filter(pk=token_id, api_key__user=request.mcp_admin_owner)
    else:
        qs = qs.filter(pk=token_id)
    token = qs.first()
    if token is None:
        raise errors.not_found("Token")
    return token


def _resolve_enabled_tools(body: dict):
    """enabled_tools names → McpTool rows. Returns (rows, explicit) where
    explicit=False means "omitted → pre-check enabled_by_default=True rows"
    (parity admin.py:586-597). Unknown names → 422 listing offenders."""
    names = body.get("enabled_tools")
    if names is None:
        return None, False
    if not isinstance(names, list) or any(
        not isinstance(n, str) for n in names
    ):
        raise validation_failed_admin("enabled_tools must be a list of tool names.")
    tools = list(McpTool.objects.filter(name__in=names))
    unknown = sorted(set(names) - {t.name for t in tools})
    if unknown:
        raise validation_failed_admin(
            "Unknown tool name(s): " + ", ".join(unknown),
            {"unknown_tools": unknown},
        )
    return tools, True


def _resolve_enabled_skills(body: dict):
    """enabled_skills names → validated list. Returns (names, explicit) where
    explicit=False means "omitted → default-all" (the W0 b1 default-ON mint
    posture). Unknown names → 422 listing offenders — the exact
    ``_resolve_enabled_tools`` idiom (consistency F7); silent storage would
    persist names the frozen manifest rejects into invisible state."""
    names = body.get("enabled_skills")
    if names is None:
        return None, False
    if not isinstance(names, list) or any(
        not isinstance(n, str) for n in names
    ):
        raise validation_failed_admin(
            "enabled_skills must be a list of skill names."
        )
    unknown = sorted(set(names) - set(SKILLS_MANIFEST))
    if unknown:
        raise validation_failed_admin(
            "Unknown skill name(s): " + ", ".join(unknown),
            {"unknown_skills": unknown},
        )
    return sorted(set(names)), True


def _parse_name(body: dict) -> str:
    name = body.get("name", "")
    if name is None:
        name = ""
    if not isinstance(name, str) or len(name) > 100:
        raise validation_failed_admin("name must be a string of at most 100 chars.")
    return name


# ── endpoint 1: POST tokens/ (mint) — plan §3 row 1 ──────────────────────────


@operator_view(["POST"])
def token_mint(request: HttpRequest) -> JsonResponse:
    """Mint a paired (ApiKey + McpToken) under the service user — the admin
    save_model mechanic (admin.py:599-626) behind bearer auth.

    Single transaction.atomic() = ApiKey + McpToken + McpTokenTool rows +
    McpAdminAudit row; any failure rolls back ALL FOUR (security F3).
    Pairing is asserted + encrypted BEFORE any create (fail-closed 503).
    Scope-dependent raws (decision 5): self carries ONLY raw_token; staff
    carries both. Cap (decision 6): max 3 active pairs per service user,
    race-safe via select_for_update INSIDE the transaction. Non-idempotent
    (W0 decision 3). Post-commit response failure → compensating revoke."""
    op_key = request.mcp_admin_key
    staff = op_key.scope == OperatorKey.SCOPE_STAFF

    budget_id = op_key.key_hash[:16]
    retry_after = check_mint_rate(budget_id)
    if retry_after is not None:
        raise errors.ApiError(
            429,
            "rate_limited",
            "Mint budget exceeded (6/min, 1 concurrent).",
            {"retry_after": retry_after, "limit": "6 req/min + 1 concurrent"},
        )
    try:
        return _mint(request, staff)
    finally:
        release_mint_slot(budget_id)


def _mint(request: HttpRequest, staff: bool):
    owner = request.mcp_admin_owner
    body = _json_body(request)
    name = _parse_name(body)
    expires_at = _parse_expires(body.get("expires_at"))
    tools, _explicit = _resolve_enabled_tools(body)
    skills, _skills_explicit = _resolve_enabled_skills(body)

    # service_user: FORCED to owner for self (foreign → 403 — the caller is
    # authenticated, no oracle concern); REQUIRED for staff (consistency F6)
    # and validated to an active non-superuser account (parity admin.py:469-476).
    requested = body.get("service_user")
    if staff:
        if requested is None:
            raise validation_failed_admin(
                "service_user is required for staff-scope mints."
            )
        if isinstance(requested, bool) or not isinstance(requested, int):
            raise validation_failed_admin("service_user must be a user id.")
        service_user = (
            get_user_model().objects.filter(pk=requested).first()
        )
        if service_user is None:
            raise validation_failed_admin("service_user does not exist.")
        if service_user.is_superuser or not service_user.is_active:
            raise validation_failed_admin(
                "Superuser- or inactive-owned paired keys are refused at mint "
                "— pick an active non-superuser service account."
            )
    else:
        if requested is not None:
            if isinstance(requested, bool) or not isinstance(requested, int):
                raise validation_failed_admin("service_user must be a user id.")
            if requested != owner.pk:
                raise forbidden_admin(
                    "Self-scope mints are created under the operator's own "
                    "service account."
                )
        service_user = owner

    # Fail-closed pairing BEFORE any create (plan §3 row 1 / mcp_pairing).
    try:
        mcp_pairing.assert_configured()
        raw_api_key = "pk_" + secrets.token_urlsafe(32)
        raw_token = "mcp_" + secrets.token_urlsafe(32)
        cipher = mcp_pairing.encrypt_paired_key(raw_api_key)
    except mcp_pairing.PairingKeyNotConfigured:
        raise pairing_not_configured()

    with transaction.atomic():
        # Race-safe cap (decision 6): lock the service-user row so concurrent
        # mints serialize, THEN count active pairs.
        get_user_model().objects.select_for_update().get(pk=service_user.pk)
        active = McpToken.objects.filter(
            api_key__user=service_user, revoked_at__isnull=True
        ).count()
        if active >= MAX_ACTIVE_TOKEN_PAIRS:
            raise token_limit_reached(MAX_ACTIVE_TOKEN_PAIRS)

        api_key = ApiKey.objects.create(
            user=service_user,
            prefix=raw_api_key[:8],
            key_hash=ApiKey.hash_key(raw_api_key),
            label=f"mcp-pairing: {name or '(unnamed)'}",  # consistency F5
        )
        token = McpToken.objects.create(
            name=name,
            prefix=raw_token[:8],
            key_hash=McpToken.hash_key(raw_token),
            api_key=api_key,
            paired_key_secret=cipher,
            created_by=owner,
            expires_at=expires_at,
            # [mcp-skills W2] default-ON: omitted → the full frozen manifest
            # (W0 decision 1); explicit list validated by _resolve_enabled_skills.
            enabled_skills=skills if skills is not None else full_skill_set(),
        )
        if tools is None:
            token.enabled_tools.set(
                McpTool.objects.filter(enabled_by_default=True)
            )
        else:
            token.enabled_tools.set(tools)
        _audit(
            request,
            McpAdminAudit.ACTION_MINT_TOKEN,
            f"mcp_token:{token.pk}",
            f"name={name or '(unnamed)'}; "
            f"enabled_tools={token.enabled_tools.count()}; "
            f"enabled_skills={len(token.enabled_skills)}",
        )

    payload = {
        "id": token.pk,
        "prefix": token.prefix,
        "name": name,
        "service_user": service_user.pk,
        "expires_at": _iso(token.expires_at),
        "enabled_tools": sorted(
            token.enabled_tools.values_list("name", flat=True)
        ),
        # [mcp-skills W2, consistency F7] mint parity: the 201 body echoes
        # the effective set (LIST rows deliberately do NOT carry it — §2
        # scoping keeps _ROW_KEYS_* pins green).
        "enabled_skills": sorted(set(token.enabled_skills) & set(SKILLS_MANIFEST)),
        "raw_token": raw_token,
        "note": (
            "Store this token now — it is shown ONCE and cannot be recovered. "
            "The paired key is forwarded by the service — not needed by clients."
        ),
    }
    if staff:
        payload["raw_paired_key"] = raw_api_key
        payload["note"] = (
            "Store both credentials now — they are shown ONCE and cannot be "
            "recovered. The paired key is forwarded by the service."
        )

    # Post-commit compensating revoke (security F3): if ANYTHING fails after
    # commit and before the 201 goes out, revoke the just-created pair — a
    # live pair whose raws were never delivered must not exist.
    try:
        response = JsonResponse(payload, status=201)
    except Exception:
        _compensating_revoke(request, token)
        raise errors.ApiError(
            503,
            "internal_error",
            "Mint committed but the credentials could not be delivered; "
            "the created pair was revoked.",
        )
    response["Cache-Control"] = "no-store"
    return response


def _revoke_pair(token: McpToken) -> None:
    """Paired revoke (A8 parity, admin.py:652-669): McpToken.revoked_at AND
    the paired ApiKey.revoked_at (if not already). Frees the cap slot; the
    next introspect collapses — zero grace."""
    now = timezone.now()
    if token.revoked_at is None:
        McpToken.objects.filter(pk=token.pk).update(revoked_at=now)
        token.refresh_from_db()
    paired = token.api_key
    if paired is not None and paired.revoked_at is None:
        ApiKey.objects.filter(pk=paired.pk).update(revoked_at=now)


def _compensating_revoke(request: HttpRequest, token: McpToken) -> None:
    try:
        _revoke_pair(token)
        _audit(
            request,
            McpAdminAudit.ACTION_REVOKE_TOKEN,
            f"mcp_token:{token.pk}",
            "compensating: post-commit response failure",
        )
    except Exception:
        # Best-effort by design (security F3); the 503 still goes out. The
        # zero-log discipline forbids logging anything here.
        pass


# ── endpoints 2-5: list / detail / patch / revoke ────────────────────────────


@operator_view(["GET"])
def token_list(request: HttpRequest) -> JsonResponse:
    """GET tokens/ (plan §3 row 2): q over prefix+name (staff ALSO
    created_by__username — A5 parity, consistency F3), include_revoked
    (default true)."""
    staff = _is_staff_key(request)
    qs = _token_queryset().order_by("-created_at", "-id")
    if not staff:
        qs = qs.filter(api_key__user=request.mcp_admin_owner)
    if _parse_bool(request.GET.get("include_revoked"), default=True) is False:
        qs = qs.filter(revoked_at__isnull=True)
    q = request.GET.get("q", "").strip()
    if q:
        cond = Q(prefix__icontains=q) | Q(name__icontains=q)
        if staff:
            cond |= Q(created_by__username__icontains=q)
        qs = qs.filter(cond)
    return _list_response(request, qs, "tokens", lambda t: _token_row(t, staff))


@operator_view(["PATCH"])
def token_patch(request: HttpRequest, token_id: int) -> JsonResponse:
    """PATCH tokens/{id}/ (plan §3 row 4): strict allowlist {name, expires_at,
    enabled_tools}; unknown TOP-LEVEL keys silently ignored (consistency F7);
    unknown enabled_tools NAMES still 422; .set() through McpTokenTool with
    fresh enabled_at stamps."""
    token = _get_token(request, token_id)
    body = _json_body(request)
    changed = []

    if "name" in body:
        token.name = _parse_name(body)
        changed.append("name")
    if "expires_at" in body:
        token.expires_at = _parse_expires(body.get("expires_at"))
        changed.append("expires_at")
    tools, explicit = _resolve_enabled_tools(body)
    if explicit:
        changed.append("enabled_tools")
    # [mcp-skills W2] allowlist gains enabled_skills (unknown TOP-LEVEL keys
    # still silently ignored — consistency F7; unknown NAMES 422 above).
    # JSONField: a plain attribute write inside the same save() as
    # name/expires_at; a skills-only patch saves alone.
    skills, skills_explicit = _resolve_enabled_skills(body)
    if skills_explicit:
        changed.append("enabled_skills")
        token.enabled_skills = skills

    if "name" in changed or "expires_at" in changed or skills_explicit:
        token.save()
    if explicit:
        token.enabled_tools.set(tools)

    if changed:
        _audit(
            request,
            McpAdminAudit.ACTION_PATCH_TOKEN,
            f"mcp_token:{token.pk}",
            "changed: " + ", ".join(changed),
        )
    token.refresh_from_db()
    return _token_detail_response(request, token)


@operator_view(["POST"])
def token_revoke(request: HttpRequest, token_id: int) -> JsonResponse:
    """POST tokens/{id}/revoke (plan §3 row 5): paired revoke, idempotent 200,
    zero grace. NO DELETE ROUTE exists."""
    token = _get_token(request, token_id)
    state_changing = token.revoked_at is None
    _revoke_pair(token)
    token.refresh_from_db()
    paired = token.api_key
    paired_revoked = paired is not None and paired.revoked_at is not None
    if state_changing:
        _audit(
            request,
            McpAdminAudit.ACTION_REVOKE_TOKEN,
            f"mcp_token:{token.pk}",
            "revoked token + paired ApiKey",
        )
    return JsonResponse(
        {
            "id": token.pk,
            "revoked": True,
            "paired_api_key_revoked": paired_revoked,
        }
    )


# ── endpoints 6-11: the tool catalog ─────────────────────────────────────────


def _tool_row(tool: McpTool, staff: bool) -> dict:
    """Staff: full row. Self: name/description/is_mutating/enabled_by_default/
    is_active ONLY — route/operation_id/source stay internal (security F4)."""
    if not staff:
        return {
            "name": tool.name,
            "description": tool.description,
            "is_mutating": tool.is_mutating,
            "enabled_by_default": tool.enabled_by_default,
            "is_active": tool.is_active,
        }
    return {
        "id": tool.pk,
        "name": tool.name,
        "operation_id": tool.operation_id,
        "route": tool.route,
        "description": tool.description,
        "is_mutating": tool.is_mutating,
        "enabled_by_default": tool.enabled_by_default,
        "is_active": tool.is_active,
        "source": tool.source,
        "created_at": _iso(tool.created_at),
        "updated_at": _iso(tool.updated_at),
    }


def _get_tool(tool_id: int) -> McpTool:
    tool = McpTool.objects.filter(pk=tool_id).first()
    if tool is None:
        raise errors.not_found("Tool")
    return tool


@operator_view(["GET"])
def tools_list(request: HttpRequest) -> JsonResponse:
    """GET tools/ (plan §3 row 6). Staff filters source/is_mutating/
    enabled_by_default/is_active + q over name/route/operation_id; SELF: q
    matches name ONLY and `source` is refused outright (422) — the
    hidden-field oracle stays closed (security F4)."""
    staff = _is_staff_key(request)
    params = request.GET
    if not staff and params.get("source") is not None:
        raise validation_failed_admin(
            "The source filter is not available on this scope."
        )
    qs = McpTool.objects.all()
    for field in ("is_mutating", "enabled_by_default", "is_active"):
        value = _parse_bool(params.get(field))
        if value is not None:
            qs = qs.filter(**{field: value})
    if staff:
        source = (params.get("source") or "").strip()
        if source:
            qs = qs.filter(source=source)
    q = (params.get("q") or "").strip()
    if q:
        if staff:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(route__icontains=q)
                | Q(operation_id__icontains=q)
            )
        else:
            qs = qs.filter(name__icontains=q)
    qs = qs.order_by("source", "name")
    return _list_response(request, qs, "tools", lambda t: _tool_row(t, staff))


@operator_view(["PATCH"], scope_required="staff")
def tool_patch(request: HttpRequest, tool_id: int) -> JsonResponse:
    """PATCH tools/{id}/ (plan §3 row 8, staff only): allowlist {name,
    operation_id, route, description, is_mutating, enabled_by_default,
    source}; unknown keys ignored. Unique + MCP-legal name; description is
    CLIENT-VISIBLE → scheme/hostname guard (a documented tightening over the
    admin form). Audit row with a sanitized before/after summary."""
    tool = _get_tool(tool_id)
    body = _json_body(request)
    before = {
        field: getattr(tool, field)
        for field in (
            "name", "operation_id", "route", "description", "is_mutating",
            "enabled_by_default", "source",
        )
    }
    changed = {}

    if "name" in body:
        name = body["name"]
        if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
            raise validation_failed_admin(
                "Tool names must be MCP-spec legal: [a-zA-Z0-9_-] only."
            )
        if McpTool.objects.exclude(pk=tool.pk).filter(name=name).exists():
            raise validation_failed_admin(f"A tool named {name} already exists.")
        changed["name"] = name
    if "operation_id" in body:
        value = body["operation_id"]
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value) > 64:
            raise validation_failed_admin(
                "operation_id must be a string of at most 64 chars."
            )
        changed["operation_id"] = value
    if "route" in body:
        value = body["route"]
        if not isinstance(value, str) or not value or len(value) > 200:
            raise validation_failed_admin(
                "route must be a non-empty string of at most 200 chars."
            )
        changed["route"] = value
    if "description" in body:
        value = body["description"]
        if not isinstance(value, str):
            raise validation_failed_admin("description must be a string.")
        if _HOSTISH_RE.search(value):
            raise validation_failed_admin(
                "descriptions are client-visible: no URLs, schemes, or "
                "hostnames."
            )
        changed["description"] = value
    for field in ("is_mutating", "enabled_by_default"):
        if field in body:
            value = body[field]
            if not isinstance(value, bool):
                raise validation_failed_admin(f"{field} must be a boolean.")
            changed[field] = value
    if "source" in body:
        value = body["source"]
        if value not in (McpTool.SOURCE_PARTNER, McpTool.SOURCE_APP):
            raise validation_failed_admin(
                "source must be one of: partner, app."
            )
        changed["source"] = value

    for field, value in changed.items():
        setattr(tool, field, value)
    tool.save()
    summary = "; ".join(
        f"{field}: {before[field]!r}→{getattr(tool, field)!r}"
        for field in sorted(changed)
    )
    _audit(
        request,
        McpAdminAudit.ACTION_PATCH_TOOL,
        f"mcp_tool:{tool.name}",
        summary,
    )
    return JsonResponse(_tool_row(tool, staff=True))


def _set_tool_active(request: HttpRequest, tool_id: int, active: bool):
    tool = _get_tool(tool_id)
    if tool.is_active != active:
        tool.is_active = active
        tool.save(update_fields=["is_active"])
        _audit(
            request,
            McpAdminAudit.ACTION_DEACTIVATE_TOOL
            if not active
            else McpAdminAudit.ACTION_ACTIVATE_TOOL,
            f"mcp_tool:{tool.name}",
            f"is_active {not active}→{active}",
        )
    return JsonResponse({"id": tool.pk, "is_active": tool.is_active})


@operator_view(["POST"], scope_required="staff")
def tool_deactivate(request: HttpRequest, tool_id: int) -> JsonResponse:
    """POST tools/{id}/deactivate (plan §3 row 9): the GLOBAL kill switch —
    introspection excludes the tool for EVERY token instantly
    (api/mcp_seam.py:200-205 filters is_active=True)."""
    return _set_tool_active(request, tool_id, False)


@operator_view(["POST"], scope_required="staff")
def tool_activate(request: HttpRequest, tool_id: int) -> JsonResponse:
    """POST tools/{id}/activate (plan §3 row 10): un-kill."""
    return _set_tool_active(request, tool_id, True)


@operator_view(["POST"], scope_required="staff", superuser=True)
def tools_resync(request: HttpRequest) -> JsonResponse:
    """POST tools/resync (plan §3 row 11, superuser parity admin.py:399-403):
    call_command("seed_mcp_tools") then REUSE the admin's
    _fetch_served_tool_names (imported, never reimplemented) — best-effort,
    unreachable = note + exception class name only, never 5xx."""
    from django.core.management import call_command

    budget_id = request.mcp_admin_key.key_hash[:16]
    retry_after = check_resync_rate(budget_id)
    if retry_after is not None:
        raise errors.ApiError(
            429,
            "rate_limited",
            "Resync budget exceeded (2/min, 1 concurrent).",
            {"retry_after": retry_after, "limit": "2 req/min + 1 concurrent"},
        )
    try:
        out = StringIO()
        call_command("seed_mcp_tools", stdout=out)
        report = " | ".join(out.getvalue().strip().splitlines())

        from ..admin import _fetch_served_tool_names  # REUSED, not reimplemented

        served, note = _fetch_served_tool_names()
        if served is None:
            service = {
                "checked": False,
                "note": note,
                "served_only": [],
                "db_only": [],
            }
        else:
            db_active = set(
                McpTool.objects.filter(is_active=True, source="partner")
                .values_list("name", flat=True)
            )
            service = {
                "checked": True,
                "note": note,
                "served_only": sorted(served - db_active),
                "db_only": sorted(db_active - served),
            }
        _audit(
            request,
            McpAdminAudit.ACTION_RESYNC_CATALOG,
            "mcp_catalog",
            f"seed: {report}",
        )
        return JsonResponse({"seed_report": report, "service": service})
    finally:
        release_resync_slot(budget_id)


# ── endpoints 12-13: usage + audit reads ─────────────────────────────────────


def _usage_row(call: McpToolCall) -> dict:
    """Closed field set (Section D) — no payload fields exist to leak."""
    return {
        "created_at": _iso(call.created_at),
        "token_id": call.token_id,
        "token_prefix": call.token.prefix,
        "tool": call.tool,
        "ok": call.ok,
        "error_class": call.error_class,
        "latency_ms": call.latency_ms,
        "call_id": call.call_id,
    }


@operator_view(["GET"])
def usage_list(request: HttpRequest) -> JsonResponse:
    """GET usage/ (plan §3 row 12): self = own tokens' rows ONLY; a foreign
    token_id yields an EMPTY page (same envelope, never rows — security F5).
    call_id is EXACT match. Enumeration ping rows ("__list__" and its two
    siblings) are omitted by default; "?include_pings=true" includes them,
    and an explicit ping-name `tool` filter implies pings ("__list__" rows
    stay first-class). Read-only: the seam stays the ONLY writer (405 on any
    write method)."""
    qs = McpToolCall.objects.select_related("token").order_by(
        "-created_at", "-id"
    )
    if not _is_staff_key(request):
        qs = qs.filter(token__api_key__user=request.mcp_admin_owner)

    tool = (request.GET.get("tool") or "").strip()
    if not _parse_bool(request.GET.get("include_pings"), default=False):
        if not (tool and mcp_usage.is_ping_tool(tool)):   # explicit ping-name = intent
            qs = qs.exclude(tool__in=mcp_usage.PING_TOOL_NAMES)
    ok = _parse_bool(request.GET.get("ok"))
    if ok is not None:
        qs = qs.filter(ok=ok)
    if tool:
        qs = qs.filter(tool=tool)
    error_class = (request.GET.get("error_class") or "").strip()
    if error_class:
        qs = qs.filter(error_class=error_class)
    token_id = (request.GET.get("token_id") or "").strip()
    if token_id:
        try:
            qs = qs.filter(token_id=int(token_id))
        except (TypeError, ValueError):
            raise validation_failed_admin("token_id must be an integer.")
    call_id = (request.GET.get("call_id") or "").strip()
    if call_id:
        qs = qs.filter(call_id=call_id)  # EXACT (indexed correlation key)

    return _list_response(request, qs, "calls", _usage_row)


@operator_view(["GET"], scope_required="staff")
def audit_list(request: HttpRequest) -> JsonResponse:
    """GET audit/ (plan §3 row 13, staff only): the append-only read surface
    (W0 decision 4). Reads are NEVER audited; no write routes exist."""
    qs = McpAdminAudit.objects.select_related("actor").order_by(
        "-created_at", "-id"
    )
    action = (request.GET.get("action") or "").strip()
    if action:
        qs = qs.filter(action=action)
    actor = (request.GET.get("actor") or "").strip()
    if actor:
        try:
            qs = qs.filter(actor_id=int(actor))
        except (TypeError, ValueError):
            raise validation_failed_admin("actor must be a user id.")

    def _row(row: McpAdminAudit) -> dict:
        return {
            "created_at": _iso(row.created_at),
            "actor": row.actor_id,
            "operator_prefix": row.operator_prefix,
            "action": row.action,
            "target": row.target,
            "detail": row.detail,
        }

    return _list_response(request, qs, "audit_rows", _row)


# ── routing ──────────────────────────────────────────────────────────────────
# Trailing slashes ALWAYS (the seam block's APPEND_SLASH lesson). The two
# multi-method collections use small csrf_exempt dispatchers at module level —
# "csrf_exempt must sit on the OUTERMOST view Django resolves"
# (api/urls.py:9-10 precedent). Route names follow the api_ style.


@csrf_exempt
@require_http_methods(["GET", "POST"])
def _tokens_collection(request: HttpRequest):
    if request.method == "POST":
        return token_mint(request)
    return token_list(request)


# W3: dual-method dispatchers stamp their verb list for
# admin_endpoint_table() — Django 5.2's require_http_methods stamps nothing
# (see operator_view).
_tokens_collection.require_methods = ["GET", "POST"]


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
def _token_item(request: HttpRequest, token_id: int):
    if request.method == "PATCH":
        return token_patch(request, token_id)
    return _token_detail(request, token_id)


_token_item.require_methods = ["GET", "PATCH"]


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
def _tool_item(request: HttpRequest, tool_id: int):
    if request.method == "PATCH":
        return tool_patch(request, tool_id)
    return _tool_detail(request, tool_id)


_tool_item.require_methods = ["GET", "PATCH"]


@operator_view(["GET"])
def _token_detail(request: HttpRequest, token_id: int) -> JsonResponse:
    """GET tokens/{id}/ (plan §3 row 3): list row + enabled_tools names."""
    token = _get_token(request, token_id)
    return _token_detail_response(request, token)


@operator_view(["GET"])
def _tool_detail(request: HttpRequest, tool_id: int) -> JsonResponse:
    """GET tools/{id}/ (plan §3 row 7): scope-dependent field set."""
    tool = _get_tool(tool_id)
    return JsonResponse(_tool_row(tool, _is_staff_key(request)))


urlpatterns = [
    path("tokens/", _tokens_collection, name="api_mcp_admin_tokens"),
    path("tools/resync", tools_resync, name="api_mcp_admin_tools_resync"),
    path("tokens/<int:token_id>/", _token_item, name="api_mcp_admin_token_item"),
    path(
        "tokens/<int:token_id>/revoke",
        token_revoke,
        name="api_mcp_admin_token_revoke",
    ),
    path("tools/", tools_list, name="api_mcp_admin_tools"),
    path("tools/<int:tool_id>/", _tool_item, name="api_mcp_admin_tool_item"),
    path(
        "tools/<int:tool_id>/deactivate",
        tool_deactivate,
        name="api_mcp_admin_tool_deactivate",
    ),
    path(
        "tools/<int:tool_id>/activate",
        tool_activate,
        name="api_mcp_admin_tool_activate",
    ),
    path("usage/", usage_list, name="api_mcp_admin_usage"),
    path("audit/", audit_list, name="api_mcp_admin_audit"),
]


# ── W3: the urlconf-derived docs endpoint table (plan §5.2, consistency F9) ──

# The /mcp/docs/ endpoint table renders from the module's OWN urlpatterns —
# PATHS from the url patterns composed with the mount prefix, METHODS from
# callback.require_methods (stamped at definition — Django 5.2's
# require_http_methods stamps nothing), scope + description from this dict
# which RAISES on any named route lacking an entry: a route can never
# silently render blank. Descriptions are client-safe (no internals).
ADMIN_ENDPOINT_MOUNT_PREFIX = "/api/mcp/admin"

_ADMIN_ROUTE_META = {
    "api_mcp_admin_tokens": (
        "self | staff",
        "List paired MCP tokens (own for self scope; every token for staff), "
        "or mint a new pair.",
    ),
    "api_mcp_admin_token_item": (
        "self | staff",
        "Fetch one token, or update its name, expiry, and enabled tools.",
    ),
    "api_mcp_admin_token_revoke": (
        "self | staff",
        "Revoke a token AND its paired partner key (idempotent, immediate, "
        "frees a mint slot).",
    ),
    "api_mcp_admin_tools": (
        "self | staff",
        "List catalog tools — reduced fields on self scope.",
    ),
    "api_mcp_admin_tool_item": (
        "self | staff",
        "Fetch one tool, or update its fields (updates are staff-only).",
    ),
    "api_mcp_admin_tool_deactivate": (
        "staff",
        "Globally hide one tool from every token's tool list (the kill "
        "switch).",
    ),
    "api_mcp_admin_tool_activate": (
        "staff",
        "Restore a deactivated tool globally.",
    ),
    "api_mcp_admin_tools_resync": (
        "staff + superuser",
        "Re-derive the tool catalog and compare it with the served list.",
    ),
    "api_mcp_admin_usage": (
        "self | staff",
        "Read tool-call usage rows (own tokens only on self scope).",
    ),
    "api_mcp_admin_audit": (
        "staff",
        "Read the append-only management audit trail.",
    ),
}


def admin_endpoint_table() -> list[dict]:
    """The admin-plane endpoint table for /mcp/docs/ section 6 — built from
    THIS module's urlpatterns (provenance closed: the page and the drift
    test share this one code path, no rotting hand-maintained list).

    Raises KeyError when a named route lacks a scope/description entry or
    a callback lacks its require_methods stamp — fail-closed by design.
    """
    from ..mcp_catalog import normalize_route

    rows = []
    for pattern in urlpatterns:
        name = pattern.name
        if name not in _ADMIN_ROUTE_META:
            raise KeyError(
                f"admin_endpoint_table: route {name!r} has no "
                "scope/description entry — add one (a route must never "
                "render blank)."
            )
        methods = getattr(pattern.callback, "require_methods", None)
        if not methods:
            raise KeyError(
                f"admin_endpoint_table: callback for {name!r} carries no "
                "require_methods stamp."
            )
        scope, description = _ADMIN_ROUTE_META[name]
        rows.append(
            {
                "path": ADMIN_ENDPOINT_MOUNT_PREFIX
                + normalize_route(str(pattern.pattern)),
                "methods": ", ".join(methods),
                "scope": scope,
                "description": description,
            }
        )
    return rows

