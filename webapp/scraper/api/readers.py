"""Read-only partner endpoints (slice 1a-i).

check-site  POST /api/v1/check-site        — Site metadata +, since wave-47,
                                             intake-parity shared field
                                             knowledge for KNOWN sites
                                             (union of output_schema names,
                                             fields_extracted, all users'
                                             target_fields for the host)
validate-schema  POST /api/v1/validate-schema
status      GET  /api/v1/jobs/{id}
list        GET  /api/v1/jobs
"""

from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

from django.core.paginator import Paginator
from django.http import JsonResponse

from ..models import ScrapeJob, Site
from . import errors
from .state import partner_state
from .state import sample_ready as sample_ready_fn
from .views import _api_get_job, _wants_all_users, api_view

logger = logging.getLogger("scraper.api")


def _parse_body(request) -> dict:
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise errors.ApiError(
            400, "validation_failed", "Request body is not valid JSON."
        )


@api_view(["POST"])
def check_site(request):
    body = _parse_body(request)
    url = str(body.get("url", "")).strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise errors.ApiError(
            422, "validation_failed", "url must be an absolute http(s) URL."
        )
    host = parsed.netloc.lower()

    site = (
        Site.objects.filter(url__icontains=host)
        .only(
            "platform",
            "scraping_method",
            "site_type",
            "name",
            "last_scraped_at",
            "output_schema",
            "fields_extracted",
        )
        .first()
    )
    if site is None:
        return JsonResponse({"known_site": False, "platform": None})
    # [wave-47 intake parity] Owner decision 2026-09-28: known sites return
    # the SAME shared field knowledge the /intake UI preloads — the union of
    # output_schema field names, fields_extracted, and ALL users'
    # target_fields for this host (intake_check_site semantics). Reverses the
    # earlier metadata-only cross-tenant guard on purpose; the UNKNOWN-host
    # body stays exactly {known_site, platform}.
    fields: set = set()
    content_type = ""
    if site.output_schema:
        content_type = site.output_schema.get("content_type", "")
        for f in site.output_schema.get("fields") or []:
            if isinstance(f, dict) and f.get("name"):
                fields.add(f["name"])
    if site.fields_extracted:
        fields.update(site.fields_extracted)
    bare_host = host.replace("www.", "")
    if bare_host:
        for tf in ScrapeJob.objects.filter(url__icontains=bare_host).values_list(
            "target_fields", flat=True
        ):
            if tf:
                fields.update(tf)
    return JsonResponse(
        {
            "known_site": True,
            "platform": site.platform or None,
            "site_type": site.site_type or None,
            "site_name": site.name or None,
            "scraping_method": site.scraping_method or None,
            "last_scraped_at": site.last_scraped_at,
            "fields": sorted(fields),
            "content_type": content_type,
        }
    )


@api_view(["POST"])
def validate_schema(request):
    # [wave-41 T10] Dual-accept per the committed spec: `schema` (object,
    # canonical) XOR `schema_text` (string, intake-UI parity form). Both or
    # neither is a 400 invalid_request; a supplied-but-wrong-typed `schema`
    # stays a 422 schema_invalid.
    body = _parse_body(request)
    schema = body.get("schema")
    schema_text = body.get("schema_text")
    if schema is not None and schema_text is not None:
        raise errors.ApiError(
            400,
            "invalid_request",
            "Supply either 'schema' (object) or 'schema_text' (string), not both.",
        )
    if schema_text is not None:
        if not isinstance(schema_text, str):
            raise errors.ApiError(
                400, "invalid_request", "'schema_text' must be a JSON string."
            )
        try:
            schema = json.loads(schema_text)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise errors.ApiError(
                400, "invalid_request", f"'schema_text' is not valid JSON: {e}."
            )
    if schema is None:
        raise errors.ApiError(
            400,
            "invalid_request",
            "Supply 'schema' (a JSON object) or 'schema_text' (the same schema as a JSON string).",
        )
    if not isinstance(schema, (dict, list)):
        raise errors.ApiError(
            422,
            "schema_invalid",
            "schema must be a JSON object (the schema document itself).",
        )
    from src.schema_validation import validate_user_schema

    result = validate_user_schema(json.dumps(schema))
    return JsonResponse(
        {
            "valid": result.valid,
            "issues": [
                {
                    "code": i.code,
                    "message": i.message,
                    "severity": i.severity,
                    "path": i.path,
                }
                for i in result.issues
            ],
            "derived_fields": result.derived_fields,
            "detected_content_type": result.detected_content_type,
            # W27-4: normalized fields incl. per-field descriptions.
            "fields": (result.normalized or {}).get("fields", []),
        }
    )


def _job_status_payload(job) -> dict:
    """The JobStatus projection (sync_api.yaml). Shared by status + list."""
    steps = list(
        job.steps.order_by("id").values("phase", "status", "started_at", "completed_at")
    )
    testing_done = any(
        s["phase"] == "testing" and s["completed_at"] is not None for s in steps
    )
    state = partner_state(job.status)
    # m4 state-gate: sample_available only while live (REST ≡ events)
    sample_available = sample_ready_fn(job, testing_done)
    phases = [
        {
            "phase": s["phase"],
            "status": s["status"],
            "started_at": s["started_at"],
            "completed_at": s["completed_at"],
        }
        for s in steps
    ]
    failure = None
    if state == "failed":
        from .state import failure_code

        failure = {
            "code": failure_code(job.status),
            "message": (job.error_message or "")[:500] or None,
        }
    return {
        "job_id": job.id,
        "state": state,
        "internal_status": job.status,
        "url": job.url,
        "input_mode": job.input_mode,
        "content_type": job.page_type,
        "title": job.title or None,
        "site_name": job.site_name or None,
        # [wave-27 W27-8] Chain-root job id when this job is a re-run
        # (origin, not parent — one read answers "the original job id").
        "rerun_of": job.origin_job_id,
        "platform": job.platform or None,
        "scraping_method": job.scraping_method or None,
        "current_phase": next(
            (s["phase"] for s in reversed(steps) if s["status"] == "running"), None
        ),
        "phases": phases,
        "sample_available": sample_available,
        "output_available": bool(job.output_file),
        "scraper_available": bool(job.scraper_file),
        "item_count": job.product_count if state != "inprogress" else None,
        # [wave-72] core fields declared unavailable (null BY SITE, not by
        # bug) — the UI badge + partner payload read this.
        "fields_unavailable": list(
            getattr(job, "fields_unavailable", None) or []
        ),
        "output_filename": job.output_file or None,
        "callback": _callback_summary(job),
        "failure": failure,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
    }


def _callback_summary(job) -> dict | None:
    cb = getattr(job, "callback", None)
    if cb is None:
        return None
    from ..models import EventOutbox

    pending = (
        EventOutbox.objects.filter(job=job)
        .exclude(state=EventOutbox.STATE_DELIVERED)
        .count()
    )
    return {
        "status": cb.status,
        "disabled_reason": cb.disabled_reason or None,
        "last_failure": cb.last_failure or None,
        "pending_count": pending,
    }


@api_view(["GET"])
def job_status(request, job_id: int):
    # [wave-86] ?all_users widens the tenant filter for admin-read keys.
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    return JsonResponse(_job_status_payload(job))


@api_view(["GET"])
def list_jobs(request):
    # [wave-86] ?all_users lists every tenant's jobs for admin-read keys;
    # everything else (shape, paging, ordering) is unchanged.
    qs = (
        ScrapeJob.objects.all()
        if _wants_all_users(request)
        else ScrapeJob.objects.filter(user=request.api_user)
    ).select_related("callback").order_by("-created_at")
    try:
        page = max(1, int(request.GET.get("page", 1)))
        page_size = int(request.GET.get("page_size", 20))
        if not 1 <= page_size <= 100:
            raise ValueError
    except (TypeError, ValueError):
        raise errors.ApiError(
            422, "invalid_page_size", "page must be >= 1 and page_size in [1, 100]."
        )
    created_since = request.GET.get("created_since", "").strip()
    if created_since:
        from django.utils.dateparse import parse_datetime

        dt = parse_datetime(created_since)
        if dt is None:
            raise errors.ApiError(
                422, "invalid_created_since", "created_since must be ISO-8601."
            )
        qs = qs.filter(created_at__gte=dt)

    paginator = Paginator(qs, page_size)
    if page > paginator.num_pages and paginator.num_pages > 0:
        raise errors.ApiError(
            422, "invalid_page", f"page must be <= {paginator.num_pages}."
        )
    rows = paginator.page(page).object_list
    # list rows are summaries (spec JobList) — no phases[] here
    payloads = []
    for job in rows:
        p = _job_status_payload(job)
        p.pop("phases", None)
        payloads.append(p)
    return JsonResponse(
        {
            "jobs": payloads,
            "page": page,
            "page_size": page_size,
            "total_items": paginator.count,
            "total_pages": paginator.num_pages,
        }
    )
