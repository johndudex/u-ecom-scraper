"""api_view wrapper + the v1 endpoint views (slice 1a-i: read-only).

api_view enforces the whole request pipeline the spec assumes:
csrf-exempt (token auth, no cookies) → X-API-Key resolution → per-key
rate limit → handler → ApiError envelope conversion.
"""
from __future__ import annotations

import functools
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import errors
from .auth import resolve_api_key
from .ratelimit import check_rate_limit

logger = logging.getLogger("scraper.api")


def api_view(methods):
    """Decorate a partner-API handler: auth + rate limit + error envelope."""
    def decorator(fn):
        @csrf_exempt
        @require_http_methods(methods)
        @functools.wraps(fn)
        def wrapped(request, *args, **kwargs):
            try:
                request.api_user, request.api_key = resolve_api_key(request)
                # identity = the UNIQUE key_hash — the display prefix is
                # only 8 chars and would pool every partner into one bucket
                retry_after = check_rate_limit(request.api_key.key_hash[:16])
                if retry_after is not None:
                    resp = JsonResponse(
                        errors.rate_limited("10 req/s (burst 30)").body(), status=429
                    )
                    resp["Retry-After"] = str(retry_after)
                    return resp
                return fn(request, *args, **kwargs)
            except errors.ApiError as e:
                resp = JsonResponse(e.body(), status=e.status)
                if e.status == 429:
                    # Honor a limit-specific wait when the raiser knows it
                    # (discovery window, callback re-enable cooldown) — a
                    # hard-coded "1" made clients hammer real 60s cooldowns.
                    resp["Retry-After"] = str(e.details.get("retry_after", 1))
                return resp
            except Exception:
                logger.exception("api 500 on %s %s", request.method, request.path)
                e = errors.internal_error()
                return JsonResponse(e.body(), status=500)
        return wrapped
    return decorator


def _api_get_job(request, job_id, all_users=False):
    """Tenant-scoped job fetch: own job or 404 (never 403 — no oracle).

    Raises the API's ApiError envelope, not Django's Http404 — the
    partner surface never renders an HTML 404 page.

    [wave-86] Exception to the no-oracle 404: when the caller already
    passed the ``all_users`` gate (param present + truthy + admin-read
    key — see ``_wants_all_users``, which raises 403/422 itself), the
    user filter is dropped and any tenant's job is fetchable. Mutating
    callers never pass ``all_users``.
    """
    from ..models import ScrapeJob
    from . import errors as _e

    scope = {} if all_users else {"user": request.api_user}
    job = ScrapeJob.objects.filter(pk=job_id, **scope).first()
    if job is None:
        raise _e.not_found(f"Job {job_id}")
    return job


# [wave-86] ``all_users`` query-param grammar — closed sets, case-insensitive.
# Falsy values are treated as ABSENT (byte-identical to today, never 403);
# anything outside both sets is a 422; truthy without admin powers is
# the one sanctioned 403 departure from the no-oracle 404.
# [wave-87] admin powers = the key's OWNER is a superuser (admin-read by
# design) OR a legacy admin_read=True grant (migration column stays).
_ALL_USERS_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ALL_USERS_FALSY = frozenset({"0", "false", "no", ""})


def _wants_all_users(request):
    """Parse the ``all_users`` query param and enforce the admin gate.

    [wave-87] OR-rule: returns True only when a param-present+truthy
    request carries a key whose owner is a superuser OR a legacy
    admin_read=True grant. Absent/falsy → False (byte-identical today).
    Unknown value → 422 invalid_request; truthy without either leg → 403
    forbidden (same message/grammar as wave-86). READ surfaces only —
    mutating routes never call this.
    """
    raw = (request.GET.get("all_users") or "").strip().lower()
    if not raw or raw in _ALL_USERS_FALSY:
        return False
    if raw not in _ALL_USERS_TRUTHY:
        raise errors.ApiError(422, "invalid_request", "all_users must be a boolean.")
    if not (
        getattr(request.api_user, "is_superuser", False)
        or getattr(request.api_key, "admin_read", False)
    ):
        raise errors.forbidden("all_users requires an admin-read key.")
    return True
