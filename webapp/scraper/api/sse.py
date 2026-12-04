"""Partner SSE: GET /api/v1/jobs/{id}/events (async_api.yaml jobEventsSse).

Auth: X-API-Key header (non-browser) OR ?token= single-use stream token
(browser EventSource cannot set headers — same limitation as WebSocket).
Tokens: 300s TTL, consumed atomically on first successful auth (Redis
SET EX / GETDEL — B D11's proven pattern).

Framing: every data: frame is one EventEnvelope JSON (the same payloads
callbacks deliver); : ping comment frames keep intermediaries from
idle-killing the stream (spec hard requirement — the gunicorn
WORKER-TIMEOUT storm is documented history).

Budget (fold M9): a GLOBAL Redis counter caps concurrent streams across
internal + partner surfaces — 2 sync workers means 2 streams = 0% HTTP
capacity. Over budget → 503 immediately, never a silent hang.
"""

from __future__ import annotations

import json
import logging
import secrets
import time

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .. import models
from ..services import _get_redis
from . import errors

logger = logging.getLogger("scraper.api")

# Global concurrent-stream budget (internal + partner share the workers).
# 2 gunicorn sync workers: 2 streams = zero remaining HTTP capacity, and
# the healthcheck death-spiral restarts the service. 1 keeps a worker
# alive; Railway can raise via env when the dedicated gateway ships.
import os  # noqa: E402 — deliberate: env-tuned constant sits with its comment

STREAM_BUDGET = int(os.environ.get("PARTNER_STREAM_BUDGET", "1"))
# hard lifetime of one stream; tests shrink this to drain promptly.
# MUST stay below the gunicorn --worker timeout (Dockerfile: 600s): a stream
# that outlives it is reaped mid-request as WORKER TIMEOUT — the documented
# storm — instead of closing cleanly. EventSource clients reconnect.
STREAM_DEADLINE_SECONDS = int(os.environ.get("PARTNER_STREAM_DEADLINE", "540"))
KEEPALIVE_SECONDS = 25  # < 30s silence rule
TOKEN_TTL = 300

TERMINAL = {
    models.ScrapeJob.STATUS_COMPLETED,
    models.ScrapeJob.STATUS_FAILED,
    models.ScrapeJob.STATUS_CANCELLED,
    models.ScrapeJob.STATUS_CAPTCHA_BLOCKED,
    models.ScrapeJob.STATUS_AKAMAI_BLOCKED,
}
# internal status → terminal envelope type (the 4-state projection)
_TERMINAL_EVENT = {
    models.ScrapeJob.STATUS_COMPLETED: "job.scraper_ready",
    models.ScrapeJob.STATUS_FAILED: "job.failed",
    models.ScrapeJob.STATUS_CANCELLED: "job.failed",
    models.ScrapeJob.STATUS_CAPTCHA_BLOCKED: "job.failed",
    models.ScrapeJob.STATUS_AKAMAI_BLOCKED: "job.failed",
}


def mint_stream_token(user) -> str:
    """Single-use, 300s stream token (spec ws-token machinery, reused)."""
    token = secrets.token_urlsafe(24)
    conn = _get_redis()
    conn.set(f"streamtoken:{token}", user.id, ex=TOKEN_TTL)
    return token


def _consume_stream_token(token: str):
    """Atomic single-use consume → user_id or None."""
    try:
        conn = _get_redis()
        user_id = conn.getdel(f"streamtoken:{token}")
        if user_id is None:
            return None
        return int(user_id)
    except Exception:
        return None


def _budget_take() -> bool:
    try:
        conn = _get_redis()
        current = conn.incr("sse:open:global")
        if current > STREAM_BUDGET:
            conn.decr("sse:open:global")
            return False
        return True
    except Exception:
        return True  # Redis down: fail-open on the budget (auth still holds)


def _budget_release() -> None:
    try:
        _get_redis().decr("sse:open:global")
    except Exception:
        pass


@csrf_exempt
def job_events_sse(request, job_id: int):
    """The partner event stream. Not routed through api_view — the wrapper
    wraps JsonResponses; a stream needs its own error handling."""
    # ── auth: header key OR single-use token ──
    api_user = None
    _key = None
    header_key = request.headers.get("X-API-Key", "").strip()
    if header_key:
        from .auth import resolve_api_key

        req_clone = request
        try:
            api_user, _key = resolve_api_key(req_clone)
        except errors.ApiError as e:
            return JsonResponse(e.body(), status=e.status)
        limited = _global_limiter_response(_key.key_hash)
        if limited is not None:
            return limited
    else:
        token = request.GET.get("token", "").strip()
        if not token:
            e = errors.unauthorized()
            return JsonResponse(e.body(), status=e.status)
        user_id = _consume_stream_token(token)
        if user_id is None:
            e = errors.unauthorized()
            return JsonResponse(e.body(), status=e.status)
        from django.contrib.auth.models import User

        api_user = User.objects.filter(pk=user_id, is_active=True).first()
        # [wave-87 two-tier] the old superuser mirror is gone — a stream
        # token minted for an admin authenticates like any user.
        if api_user is None:
            e = errors.forbidden()
            return JsonResponse(e.body(), status=e.status)

    # ── [wave-86] ?all_users gate — same grammar as _wants_all_users ──
    # Absent/falsy = treated absent (byte-identical today); unknown → 422;
    # truthy without admin powers → 403. [wave-87 two-tier] admin powers
    # = the authenticated user is a superuser (stream tokens have no key
    # object; header-key path) OR a legacy admin_read grant on the key.
    # Admin powers + truthy drop the tenant filter below.
    all_users = False
    raw_all = (request.GET.get("all_users") or "").strip().lower()
    if raw_all:
        from .views import _ALL_USERS_FALSY, _ALL_USERS_TRUTHY

        if raw_all not in _ALL_USERS_TRUTHY and raw_all not in _ALL_USERS_FALSY:
            e = errors.ApiError(
                422, "invalid_request", "all_users must be a boolean."
            )
            return JsonResponse(e.body(), status=e.status)
        if raw_all in _ALL_USERS_TRUTHY:
            if not (
                getattr(api_user, "is_superuser", False)
                or (_key is not None and getattr(_key, "admin_read", False))
            ):
                e = errors.forbidden("all_users requires an admin-read key.")
                return JsonResponse(e.body(), status=e.status)
            all_users = True

    # ── tenant scope: own job or 404 ──
    scope = {} if all_users else {"user": api_user}
    job = models.ScrapeJob.objects.filter(pk=job_id, **scope).first()
    if job is None:
        e = errors.not_found(f"Job {job_id}")
        return JsonResponse(e.body(), status=e.status)

    # ── global stream budget ──
    if not _budget_take():
        return JsonResponse(
            {
                "code": "rate_limited",
                "message": "Stream budget exhausted.",
                "details": {"retry_after": 30},
            },
            status=503,
        )

    def _envelope(event_type: str, data: dict, event_id: str) -> str:
        env = {
            "event_id": event_id,
            "type": event_type,
            "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "job_id": job.id,
            "user_id": api_user.id,
            "data": data,
        }
        return f"data: {json.dumps(env, default=str)}\n\n"

    def event_stream():
        from scraper.events import new_event_id

        channel = f"job:{job.id}:envelope"
        pubsub = None
        terminal_seen = False
        try:
            yield ": ping\n\n"  # immediate keepalive (proxy handshake window)
            # open with the current state
            job.refresh_from_db()
            if job.status in TERMINAL:
                yield _envelope(
                    _TERMINAL_EVENT[job.status],
                    {"reason": job.status},
                    new_event_id(),
                )
                return
            yield _envelope(
                "job.inprogress", {"internal_status": job.status}, new_event_id()
            )
            try:
                pubsub = _get_redis().pubsub()
                pubsub.subscribe(channel)
            except Exception:
                pubsub = None
            last_ping = time.monotonic()
            last_status_check = time.monotonic()
            deadline = time.monotonic() + STREAM_DEADLINE_SECONDS
            while time.monotonic() < deadline:
                frame = None
                if pubsub is not None:
                    msg = pubsub.get_message(timeout=1.0)
                    if msg and msg.get("type") == "message":
                        frame = msg["data"]
                        if isinstance(frame, bytes):
                            frame = frame.decode("utf-8", "replace")
                if frame:
                    yield f"data: {frame}\n\n"
                    try:
                        env = json.loads(frame)
                        if str(env.get("type", "")).startswith("job.") and env.get(
                            "type"
                        ) in (
                            "job.scraper_ready",
                            "job.failed",
                        ):
                            terminal_seen = True
                    except json.JSONDecodeError:
                        pass
                    if terminal_seen:
                        return
                else:
                    if time.monotonic() - last_ping >= KEEPALIVE_SECONDS:
                        yield ": ping\n\n"
                        last_ping = time.monotonic()
                    # silent-channel terminal check (envelope channel is
                    # emit-only; a terminal status without our event still
                    # closes the stream honestly)
                    if time.monotonic() - last_status_check >= 10:
                        last_status_check = time.monotonic()
                        job.refresh_from_db()
                        if job.status in TERMINAL:
                            yield _envelope(
                                _TERMINAL_EVENT[job.status],
                                {"reason": job.status},
                                new_event_id(),
                            )
                            return
        finally:
            if pubsub is not None:
                try:
                    pubsub.close()
                except Exception:
                    pass
            _budget_release()

    from django.http import StreamingHttpResponse

    resp = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"
    # NOTE: no Connection header — hop-by-hop, Django asserts against it
    # (a live-smoke catch: unit tests asserted content, not response headers)
    return resp


def _global_limiter_response(key_hash: str):
    """[wave-41 T10] The spec puts ws-token behind "the global per-key
    limits" — but neither this view nor the SSE handshake routes through
    api_view, so the 10 r/s burst check must be applied here by hand.
    Token-path handshakes have no key (single-use token + stream budget
    bound them instead)."""
    from .ratelimit import check_rate_limit

    retry_after = check_rate_limit(key_hash[:16])
    if retry_after is None:
        return None
    resp = JsonResponse(errors.rate_limited("10 req/s (burst 30)").body(), status=429)
    resp["Retry-After"] = str(retry_after)
    return resp


@csrf_exempt
def ws_token(request):
    """POST /api/v1/ws-token — mint a single-use stream token (spec).

    X-API-Key auth (browser clients then use ?token= on the stream)."""
    if request.method != "POST":
        return JsonResponse(
            {"code": "validation_failed", "message": "POST required."}, status=405
        )
    from .auth import resolve_api_key

    try:
        user, key = resolve_api_key(request)
    except errors.ApiError as e:
        return JsonResponse(e.body(), status=e.status)
    limited = _global_limiter_response(key.key_hash)
    if limited is not None:
        return limited
    from ..models import ScrapeJob

    job_id = None
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        job_id = body.get("job_id")
    except json.JSONDecodeError:
        pass
    if job_id is not None:
        job = ScrapeJob.objects.filter(pk=job_id, user=user).first()
        if job is None:
            e = errors.not_found(f"Job {job_id}")
            return JsonResponse(e.body(), status=e.status)
    token = mint_stream_token(user)
    return JsonResponse(
        {
            "token": token,
            "expires_in": TOKEN_TTL,
            "connect_url": f"/api/v1/jobs/{job_id}/events?token={token}"
            if job_id
            else None,
        },
        status=201,
    )
