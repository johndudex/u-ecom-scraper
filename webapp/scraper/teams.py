"""[wave-89] MS Teams delivery + digest math.

``send_card`` is the ONLY outbound poster: one httpx POST per webhook with the
house 10s timeout (events/dispatcher.py shape), one lean ``TeamsDeliveryLog``
row per attempt, and log lines that name the webhook PK + kind — NEVER the
URL (the URL is a capability secret; see TeamsWebhook).

``compute_digest_stats`` powers the daily digest: last-24h ScrapeJob counts
across ALL users plus the per-source split. Source derivation (method M-corr,
critique-reviewed): ``created_via`` separates UI ("intake") from API ("api"),
but the MCP service creates jobs THROUGH the partner API, so MCP rows are
DERIVED by correlating ``McpToolCall(tool="create_job", ok=True)`` rows to job
created_at: the usage flush lands 0–~35s after the job row (25-count/30s
cadence), so a job counts as MCP-derived when a matching call row exists with
``job.created_at <= call.created_at <= job.created_at + 90s``. The window
covers shutdown-flush and retry backoff; known UNDER-COUNT modes (flush retry
exhaustion, in-memory buffer lost on mcp_service restart, seam 413 whole-batch
reject) are disclosed in the card itself. May cross-match when two create_job
calls land <90s apart — acceptable for an informational gauge.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
from django.db.models import Avg, DurationField, ExpressionWrapper, F
from django.utils import timezone

from .models import McpToolCall, ScrapeJob, TeamsDeliveryLog, TeamsWebhook

logger = logging.getLogger(__name__)

SEND_TIMEOUT = httpx.Timeout(10.0, connect=10.0)
MCP_CORRELATION_WINDOW_S = 90


def send_card(webhook_id: int, kind: str, envelope: dict) -> None:
    """POST the envelope to one webhook and log the outcome. 2xx (202
    included — Power Automate) counts as delivered; anything else is an
    honest failure row. Raises nothing: a dead Teams endpoint must never
    kill the calling task."""
    try:
        url = TeamsWebhook.objects.get(id=webhook_id).url
    except TeamsWebhook.DoesNotExist:
        logger.warning("teams webhook=%s kind=%s gone, skipped", webhook_id, kind)
        return
    ok = False
    error_class = ""
    try:
        resp = httpx.post(url, json=envelope, timeout=SEND_TIMEOUT)
        if 200 <= resp.status_code < 300:
            ok = True
        else:
            error_class = "bad_status"
            logger.warning(
                "teams webhook=%s kind=%s non-2xx status=%s",
                webhook_id,
                kind,
                resp.status_code,
            )
    except httpx.HTTPError as exc:
        error_class = type(exc).__name__
        logger.warning(
            "teams webhook=%s kind=%s send failed %s", webhook_id, kind, error_class
        )
    TeamsDeliveryLog.objects.create(
        webhook_id=webhook_id, kind=kind, ok=ok, error_class=error_class
    )


def _count_mcp_derived(api_job_times: list, call_times: list) -> int:
    """Greedy one-pass correlation: each api job claims at most one
    unused create_job call row inside its +90s window; each call row is
    claimed by at most one job."""
    used = [False] * len(call_times)
    matched = 0
    for job_time in sorted(api_job_times):
        for idx, call_time in enumerate(call_times):
            if used[idx]:
                continue
            if job_time <= call_time and call_time <= job_time + timedelta(
                seconds=MCP_CORRELATION_WINDOW_S
            ):
                used[idx] = True
                matched += 1
                break
    return matched


def compute_digest_stats(now=None) -> dict:
    """Last-24h job stats across ALL users + source split (UI / partner API /
    MCP-derived). Pure read — a quiet day returns zeros, never raises on
    empty tables."""
    now = now or timezone.now()
    window_start = now - timedelta(hours=24)
    window = ScrapeJob.objects.filter(created_at__gte=window_start, created_at__lte=now)
    created = window.count()
    completed_qs = window.filter(status=ScrapeJob.STATUS_COMPLETED)
    completed = completed_qs.count()
    failed = window.filter(status=ScrapeJob.STATUS_FAILED).count()
    avg = completed_qs.filter(
        started_at__isnull=False, completed_at__isnull=False
    ).aggregate(
        dur=Avg(
            ExpressionWrapper(
                F("completed_at") - F("started_at"),
                output_field=DurationField(),
            )
        )
    )["dur"]
    avg_duration_s = avg.total_seconds() if avg else 0.0
    ui = window.filter(created_via="intake").count()
    api_rows = window.filter(created_via="api")
    api_total = api_rows.count()
    call_times = list(
        McpToolCall.objects.filter(
            tool="create_job",
            ok=True,
            created_at__gte=window_start,
            created_at__lte=now + timedelta(seconds=MCP_CORRELATION_WINDOW_S),
        ).values_list("created_at", flat=True)
    )
    job_times = list(api_rows.values_list("created_at", flat=True))
    mcp = _count_mcp_derived(job_times, call_times) if call_times else 0
    return {
        "created": created,
        "completed": completed,
        "failed": failed,
        "avg_duration_s": avg_duration_s,
        "ui": ui,
        "api": api_total - mcp,
        "mcp": mcp,
    }
