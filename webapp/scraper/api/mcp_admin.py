"""MCP admin plane — operator-key auth + view guard (scratch/mcp_admin_api/
plan.md §2; W1).

The management surface mounts at ``/api/mcp/admin/*`` (W2 adds the handlers,
their ``urlpatterns``, and the mount in ``scraper/urls.py`` — the app urlconf;
the PARTNER urlconf ``scraper/api/urls.py`` is a guardian MUST-NOT). This W1
module provides the auth plane W2's handlers are wrapped in:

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

ZERO-LOG DISCIPLINE (security F9): the Authorization header carries the raw
``opk_`` — this module logs NOTHING on any raw-carrying path except ONE
ERROR line per 500 carrying trace_id + method + path ONLY (never headers,
never exc_info — a traceback is more surface than the pin allows).
"""
from __future__ import annotations

import functools
import logging
import time

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from ..models import OperatorKey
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


def validation_failed_admin(message: str) -> errors.ApiError:
    return errors.ApiError(422, "validation_failed", message)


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
