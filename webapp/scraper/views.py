import csv
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotFound,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from src.intake_url_list import coerced_seed_url, missing_url_list_reason
from src.schema_validation import validate_user_schema

from . import mcp_usage
from .forms import SiteForm
from .models import (
    Approval,
    JobListing,
    McpToken,
    McpTool,
    ProbeCache,
    ScrapeJob,
    SessionLog,
    Site,
)
from .skills_summary import summarize_job_skills

logger = logging.getLogger(__name__)

# [wave-55 H1] check_accessibility records an all-fail probe (every rung came
# back empty, no rung showed a captcha page) as a plain STATUS_FAILED row
# whose error_message starts with this prefix — produced by
# agents/tools/probe_tools.py:run_probe_with_captcha_check. Such a row is
# retryable backlog on the intake status board, never the anti-bot bucket.
PROBE_FAILED_MSG_PREFIX = "[PROBE-FAILED"


def _strip_scope_shortfall_notes(value) -> str:
    """[wave-48b H5] job_restart copies the old job's notes into the new row.
    A ``[SCOPE-SHORTFALL]`` row is a VERDICT about the parent run — inherited
    onto the re-run's own row it reads as a fresh lie, so restart strips
    exactly those lines (the ``[FIELD-MAP]`` audit rows keep flowing). The
    same line-scoped idiom as the retry seed's user_notes strip in tasks.py."""
    return "\n".join(
        ln
        for ln in str(value or "").splitlines()
        if "[SCOPE-SHORTFALL]" not in ln
    )


def _get_job(request, job_id):
    """Fetch a ScrapeJob. Superusers can access ANY job (regardless of owner);
    regular users can only access their own. Returns the job or raises Http404."""
    if request.user.is_superuser:
        return get_object_or_404(ScrapeJob, pk=job_id)
    return get_object_or_404(ScrapeJob, pk=job_id, user=request.user)


def _user_jobs(request):
    """Return the job queryset: ALL jobs for superusers, own jobs for regular users."""
    if request.user.is_superuser:
        return ScrapeJob.objects.all()
    return ScrapeJob.objects.filter(user=request.user)


# ── File Master helpers (cross-service artifact store) ──────────────────────
# Published artifacts (scrapers/{slug}/...) live in the File Master, not on a
# shared disk. These wrappers keep views terse and centralize the locator logic.


# [wave-55 H5] The run window a job's output may be resolved from. Every run
# for a site shares one scrapers/{slug}/ prefix, so a file stamped outside this
# window belongs to another run and must never be served for this one (jobs
# 1186/1198 were shown another job's 10-row output while their own
# product_count was 1). Same grace the FM prune honours — a file inside the
# window is one the prune cannot have taken.
JOB_OUTPUT_WINDOW_SECONDS = 300

OUTPUT_PRUNED_NOTE = "output pruned by retention"


def _fm_key_for(stored: str) -> str | None:
    """Normalize a DB-stored artifact locator to a File Master key (or None).

    Handles legacy absolute paths under PROJECT_ROOT, relative ``scrapers/...``
    (already a key), and bare paths. Returns None for non-scrapers/workspace or
    empty input.
    """
    if not stored:
        return None
    s = stored.strip()
    try:
        pr = str(settings.PROJECT_ROOT)
        if s.startswith(pr):
            s = s[len(pr):].lstrip("/")
    except Exception:
        pass
    if s.startswith("scrapers/") or s.startswith("workspace/"):
        return s
    return None


def _fm_read_text(key: str) -> str | None:
    try:
        import src.artifacts as artifacts
        return artifacts.read_text(key)
    except Exception:
        return None


def _gate_rerun_output(data) -> tuple[list | dict, list[str]]:
    """[wave-80] RE-EXPORT — the authority lives in ``scraper_exec`` now;
    kept importable from ``scraper.views`` for the wave-55 gate tests and
    any external caller."""
    from .scraper_exec import _gate_rerun_output as _impl

    return _impl(data)


def _fm_read_json(key: str):
    try:
        import src.artifacts as artifacts
        return artifacts.read_json(key)
    except Exception:
        return None


def _fm_exists(key: str) -> bool:
    try:
        import src.artifacts as artifacts
        return artifacts.exists(key)
    except Exception:
        return False


def _fm_list(prefix: str) -> list[str]:
    try:
        import src.artifacts as artifacts
        return artifacts.list_keys(prefix)
    except Exception:
        return []


@login_required
def fm_artifact(request, key):
    """Stream an artifact from the File Master (users never hit FM directly)."""
    import src.artifacts as artifacts
    try:
        data = artifacts.read(key)
    except FileNotFoundError:
        raise Http404("artifact not found")
    except Exception as exc:
        return HttpResponse(status=502, content=str(exc)[:200])
    resp = HttpResponse(data, content_type="application/octet-stream")
    resp["Content-Disposition"] = f'attachment; filename="{os.path.basename(key)}"'
    return resp


try:
    import redis as redis_lib

    _redis_url = getattr(settings, "CELERY_BROKER_URL", "redis://localhost:6379/0")
    redis_client = redis_lib.from_url(_redis_url, decode_responses=True)
except Exception as e:
    logger.warning(f"Could not initialize Redis client for SSE: {e}")
    redis_client = None


def _check_site_tracker(url: str) -> dict | None:
    try:
        site = Site.objects.filter(url=url.rstrip("/")).first()
        if site:
            return {"url": site.url, "status": site.status, "dot": site.status}
    except Exception:
        pass
    return None


def _ordered_steps(job):
    """Return job's steps sorted by canonical pipeline phase order.

    Dynamically-created phases (e.g. ``navigation_analysis`` created on-the-fly
    by ``_notify_phase``) would otherwise appear at the end of the list when
    ordered by step ID, confusing the UI.
    """
    try:
        from .tasks import PIPELINE_PHASES

        order = {phase: i for i, phase in enumerate(PIPELINE_PHASES)}
    except Exception:
        order = {}
    return sorted(job.steps.all(), key=lambda s: order.get(s.phase, 999))


def _url_slug(url: str) -> str:
    """Hostname slug (mirrors tasks._generate_slug) — for the F10 existence check."""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        return "".join(c if c.isalnum() else "-" for c in host) or "site"
    except Exception:
        return "site"


@login_required
def home(request):
    from .models import ContentType

    content_types = list(ContentType.objects.all())
    if request.method == "POST":
        form_data = request.POST
        url = form_data.get("url", "").strip()
        product_url = form_data.get("product_url", "").strip()
        currency = form_data.get("currency", "").strip().upper()
        page_type = form_data.get("page_type", "product").strip()
        search_criteria = form_data.get("search_criteria", "").strip()
        full_extraction = form_data.get("full_extraction") == "on"
        rescrape = form_data.get("rescrape") == "on"

        # Derive the canonical input_mode from the chosen page_type so that
        # navigation / list_page jobs route through the navigation agent.
        input_mode = "url_list"
        try:
            from src.content_types import resolve_page_type

            _, input_mode = resolve_page_type(page_type)
        except Exception:
            pass

        context = {
            "form_url": url,
            "form_product_url": product_url,
            "form_currency": currency,
            "form_page_type": page_type,
            "form_search_criteria": search_criteria,
            "recent_jobs": _user_jobs(request)[:10],
            "content_types": content_types,
        }

        if not url:
            context["error"] = "URL is required"
            return render(request, "scraper/home.html", context)

        # F10: guard the legacy form. url/product_url are URLFields (varchar
        # 200) — a multi-URL paste into the single-URL field DataErrors into
        # a 500 (prod 255+: four POST / → 500 tracebacks), and the surviving
        # single-URL submissions created doomed url_list jobs that failed at
        # setup_workspace's fail-fast. Reject at POST time with guidance
        # instead of failing ~5 nodes into the graph.
        if len(url) > 200 or len(product_url) > 200:
            context["error"] = (
                "That looks like multiple URLs pasted into a single-URL field. "
                'Use the <a href="/intake/">intake form</a> and choose '
                '"I have the exact list" to submit a URL list.'
            )
            return render(request, "scraper/home.html", context)
        if input_mode == "url_list":
            # This form has no URL-list input; a url_list-mode job from here
            # has no URLs to extract. Point the user at the intake form.
            from .models import Site

            _slug_site = Site.objects.filter(url=url.rstrip("/")).first()
            _has_urls = bool(
                _slug_site and getattr(_slug_site, "input_urls", None)
            ) or os.path.isfile(
                os.path.join(
                    str(getattr(settings, "PROJECT_ROOT", os.getcwd())),
                    "scrapers",
                    _url_slug(url),
                    "input_urls.json",
                )
            )
            if not _has_urls:
                context["error"] = (
                    "This quick form can't submit a product-URL list. Use the "
                    '<a href="/intake/">intake form</a> with '
                    '"I have the exact list", or pick a page type that '
                    "navigates (e.g. Listing page)."
                )
                return render(request, "scraper/home.html", context)

        existing = ScrapeJob.objects.filter(
            url=url, status__in=[ScrapeJob.STATUS_PENDING, ScrapeJob.STATUS_RUNNING],
            user=request.user,
        ).first()
        if existing:
            context["error"] = (
                f"A job for this URL is already running (Job #{existing.id})"
            )
            return render(request, "scraper/home.html", context)

        site_info = _check_site_tracker(url)
        # [wave-94 consent / R19 #2 one contract, two renderers] Home is a
        # create surface (v3 C2.5) and CAN submit input_mode="list_page"
        # (page_type="product_list" → resolve_page_type), so the predicate is
        # live here. The same Resolution-A OR the intake gate runs. (Site is
        # re-imported locally: the F10 url_list branch below also binds it as
        # a function-local import, which would otherwise shadow the module
        # global as UnboundLocal at this point.)
        from .models import Site as _Site
        from .tasks import _generate_slug

        _home_site = _Site.objects.filter(
            slug=_generate_slug(url)
        ).first() if url else None
        eligible, _reuse_evidence = _intake_reuse_eligible(
            url, input_mode, search_criteria, [], page_type, _home_site
        )
        _consent = _parse_reuse_consent(
            request.POST.get("re_use_scraper_if_exists", "")
        )
        if eligible and _consent is None and not rescrape:
            # [R19 #2 / v3 C2.5] eligible + no choice → the PROMPT round-trip:
            # the block renders with the two-option text at STATUS 409 (the
            # block IS the prompt — the page-render analog of the intake 409;
            # machine-checkable, no row).
            context["site_exists"] = True
            context["site_reuse_eligible"] = True
            context["reuse_question"] = _reuse_prompt_copy(_reuse_evidence)["question"]
            context["reuse_options"] = _reuse_prompt_copy(_reuse_evidence)["options"]
            context["reuse_prior"] = _reuse_prior_snapshot(url)
            context["error"] = context["reuse_question"]
            return render(request, "scraper/home.html", context, status=409)
        if eligible and rescrape and _consent is None:
            # [v3 C2.5] on an eligible site the legacy Re-scrape checkbox IS
            # the reuse choice (=1).
            _consent = True
        # [R19 #2 / D2] non-eligible sites need NO branch: the checkbox keeps
        # today's explicit-intent selective path byte-identically via the
        # dispatch formula below, and the fresh button is not rendered
        # (template §1.3), so _consent stays None unless a caller posted it
        # out-of-band (stored for provenance, outcome unchanged — the owner's
        # "flag irrelevant" rule).
        context["site_reuse_eligible"] = eligible
        if site_info and not rescrape and not eligible:
            context["site_exists"] = True
            context["site_exists_url"] = site_info["url"]
            context["site_status"] = site_info["status"]
            context["site_status_dot"] = site_info["dot"]
            context["error"] = (
                'Scraper already exists for this site. Check "Re-scrape" to run all steps again.'
            )
            return render(request, "scraper/home.html", context)

        job = ScrapeJob.objects.create(
            url=url,
            product_url=product_url,
            currency=currency,
            full_extraction=full_extraction,
            page_type=page_type,
            input_mode=input_mode,
            search_criteria=search_criteria,
            # [wave-94 consent] the tri-state rides the row (provenance).
            reuse_consent=_consent,
            user=request.user,
        )

        from .tasks import dispatch_scrape_job

        # [R19 #2 / B2-D2] ONE contract, two renderers: on an eligible site
        # the checkbox IS the consent (=1) and the fresh button forces (=0);
        # on a non-eligible site the checkbox keeps today's explicit-intent
        # selective path byte-identically (the round-1 formula
        # `bool(eligible and consent)` silently turned a ticked checkbox on a
        # non-eligible site into a FULL build — a cost regression on explicit
        # user intent, R17 B2/D2).
        rescrape = bool(
            (eligible and job.reuse_consent is True) or (not eligible and rescrape)
        )
        # [wave-15 1.0] keystone: stamp BEFORE publish so "" strictly means
        # "never dispatched" (redispatch sweep + /health stranded gauge).
        dispatch_scrape_job(job.id, rescrape=rescrape)
        return redirect("job_detail", job_id=job.id)

    recent_jobs = _user_jobs(request)[:10]
    return render(request, "scraper/home.html", {"recent_jobs": recent_jobs, "content_types": content_types})


@login_required
def job_list(request):
    jobs = _user_jobs(request).prefetch_related("steps", "approvals")[:]
    active_statuses = {
        ScrapeJob.STATUS_RUNNING,
        ScrapeJob.STATUS_WAITING_APPROVAL,
        ScrapeJob.STATUS_PENDING,
    }
    terminal_statuses = {
        ScrapeJob.STATUS_COMPLETED,
        ScrapeJob.STATUS_FAILED,
        ScrapeJob.STATUS_CANCELLED,
    }
    is_active_dict = {j.id: j.status in active_statuses for j in jobs}
    is_terminal_dict = {j.id: j.status in terminal_statuses for j in jobs}
    return render(
        request,
        "scraper/job_list.html",
        {
            "jobs": jobs,
            "is_active_dict": is_active_dict,
            "is_terminal_dict": is_terminal_dict,
            "show_owner": request.user.is_superuser,
        },
    )


@login_required
def job_detail(request, job_id):
    job = _get_job(request, job_id)
    steps = _ordered_steps(job)
    for step in steps:
        if step.started_at and step.completed_at:
            delta = (step.completed_at - step.started_at).total_seconds()
            if delta < 60:
                step.duration_str = f"{delta:.0f}s"
            elif delta < 3600:
                m, s = divmod(delta, 60)
                step.duration_str = f"{m:.0f}m {s:.0f}s"
            else:
                h, rem = divmod(delta, 3600)
                m, s = divmod(rem, 60)
                step.duration_str = f"{h:.0f}h {m:.0f}m"
        else:
            step.duration_str = ""
    pending_approvals = job.approvals.filter(status=Approval.STATUS_PENDING).order_by(
        "-created_at"
    )
    all_approvals = job.approvals.all().order_by("-created_at")
    recent_logs = job.session_logs.order_by("seq")[:200]
    terminal_statuses = {
        ScrapeJob.STATUS_COMPLETED,
        ScrapeJob.STATUS_FAILED,
        ScrapeJob.STATUS_CANCELLED,
    }
    active_statuses = {
        ScrapeJob.STATUS_PENDING,
        ScrapeJob.STATUS_RUNNING,
        ScrapeJob.STATUS_WAITING_APPROVAL,
    }
    is_terminal = job.status in terminal_statuses
    is_active = job.status in active_statuses

    agent_stack = []
    for log in job.session_logs.filter(agent__gt="").order_by("seq")[:20]:
        agent_stack.append(
            {"agent": log.agent, "description": (log.content or "")[:80]}
        )

    scraper_code_display = ""
    has_scraper_code = False
    has_dagster_code = False
    sample_output = ""
    scraper_slug = ""

    output_files = []
    slug_candidates = []
    if job.site_folder:
        slug_candidates.append(job.site_folder.removeprefix("scrapers/"))
    if job.site_name:
        name_slug = job.site_name.lower().replace(" ", "-").replace(".", "-")
        name_slug = "".join(c if c.isalnum() or c == "-" else "-" for c in name_slug)
        slug_candidates.append(name_slug)
    for slug in slug_candidates:
        code = _fm_read_text(f"scrapers/{slug}/scraper.py")
        if code is not None:
            scraper_code_display = code
            has_scraper_code = True
            scraper_slug = slug
            has_dagster_code = _fm_exists(f"scrapers/{slug}/{slug}_dagster.py")
            break

    if scraper_slug:
        all_output = [
            k.split("/")[-1]
            for k in _fm_list(f"scrapers/{scraper_slug}/")
            if k.split("/")[-1].startswith("output_") and k.endswith(".json")
        ]
        # [wave-55 H5] Same run window the output resolver honours — a later
        # run's file must not appear in this job's Output files list.
        output_files = sorted(
            _outputs_in_run_window(all_output, job.started_at, job.completed_at),
            reverse=True,
        )

    fc_approval = (
        job.approvals.filter(approval_type=Approval.TYPE_FIELD_CONFIRM)
        .order_by("-created_at")
        .first()
    )
    if fc_approval and fc_approval.response_data:
        sample_output = fc_approval.response_data.get("sample_output", sample_output)

    tool_calls = job.tool_call_logs.order_by("call_seq")[:200]
    tool_call_agents = list(
        job.tool_call_logs.values_list("agent", flat=True).distinct()
    )

    db_site = Site.objects.filter(url=job.url.rstrip("/")).first() if job.url else None

    # Owner info: surfaced when an admin is viewing another user's job.
    is_admin = request.user.is_superuser
    show_owner = is_admin and job.user_id and job.user_id != request.user.id
    owner_display = None
    if show_owner and job.user_id:
        owner_display = job.user.get_username()
        if job.user.email:
            owner_display = f"{owner_display} ({job.user.email})"

    return render(
        request,
        "scraper/job_detail.html",
        {
            "job": job,
            "steps": steps,
            "pending_approvals": pending_approvals,
            "all_approvals": all_approvals,
            "recent_logs": recent_logs,
            "is_terminal": is_terminal,
            "is_active": is_active,
            "agent_stack": agent_stack,
            "has_scraper_code": has_scraper_code,
            "has_dagster_code": has_dagster_code,
            "scraper_code_display": scraper_code_display,
            "output_files": output_files,
            "site": db_site,
            "sample_output": sample_output,
            "tool_calls": tool_calls,
            "tool_call_agents": tool_call_agents,
            "show_owner": show_owner,
            "owner_display": owner_display,
        },
    )


@login_required
def job_cancel(request, job_id):
    job = _get_job(request, job_id)
    if job.status in [
        ScrapeJob.STATUS_PENDING,
        ScrapeJob.STATUS_RUNNING,
        ScrapeJob.STATUS_WAITING_APPROVAL,
    ]:
        job.status = ScrapeJob.STATUS_CANCELLED
        # [wave-55 H10] Parity with the API cancel (api/writers.cancel_job):
        # the UI cancel saved only the status, so every cancelled row stayed
        # completed_at=NULL and its run history read duration_seconds=None
        # (jobs 1199/1201). ``or`` keeps an already-stamped value.
        job.completed_at = job.completed_at or timezone.now()
        job.save(update_fields=["status", "completed_at"])
        if job.celery_task_id:
            try:
                from .tasks import run_scrape_task

                run_scrape_task.AsyncResult(job.celery_task_id).revoke(terminate=True)
            except Exception as e:
                logger.warning(
                    f"Could not revoke Celery task {job.celery_task_id}: {e}"
                )
    return redirect("job_detail", job_id=job.id)


def _resolve_stored_path(stored: str) -> str | None:
    """Resolve a job's stored artifact locator (scraper_file/dagster_file) to a
    File Master KEY that exists, or None. Handles legacy absolute paths + keys."""
    key = _fm_key_for(stored)
    if key and _fm_exists(key):
        return key
    return None


def _slug_candidates(job) -> list[str]:
    """Candidate site slugs for resolving a job's artifacts (site_folder, name, slug)."""
    cands: list[str] = []
    if job.site_folder:
        cands.append(job.site_folder.removeprefix("scrapers/"))
    if getattr(job, "site_slug", ""):
        cands.append(job.site_slug)
    if job.site_name:
        name_slug = job.site_name.lower().replace(" ", "-").replace(".", "-")
        name_slug = "".join(c if c.isalnum() or c == "-" else "-" for c in name_slug)
        cands.append(name_slug)
    return [c for c in cands if c]


@login_required
def scraper_code(request, job_id):
    job = _get_job(request, job_id)

    # Per-job attribution: this job's own scraper (if recorded) wins over the
    # shared scrapers/{slug}/scraper.py (which later jobs may overwrite).
    own = _resolve_stored_path(job.scraper_file)
    if own:
        content = _fm_read_text(own)
        if content is not None:
            slug = _resolve_job_slug(job) or "scraper"
            resp = HttpResponse(content, content_type="text/x-python")
            resp["Content-Disposition"] = f'attachment; filename="{slug}_scraper.py"'
            return resp

    for slug in _slug_candidates(job):
        content = _fm_read_text(f"scrapers/{slug}/scraper.py")
        if content is not None:
            response = HttpResponse(content, content_type="text/x-python")
            response["Content-Disposition"] = (
                f'attachment; filename="{slug}_scraper.py"'
            )
            return response
    return HttpResponseNotFound("Scraper code not found")


@login_required
def dagster_code(request, job_id):
    """Download the Dagster-format scraper ({slug}_dagster.py)."""
    job = _get_job(request, job_id)
    # Per-job attribution first (this job's own dagster file).
    own = _resolve_stored_path(job.dagster_file)
    if own:
        content = _fm_read_text(own)
        if content is not None:
            slug = _resolve_job_slug(job) or "scraper"
            resp = HttpResponse(content, content_type="text/x-python")
            resp["Content-Disposition"] = f'attachment; filename="{slug}_dagster.py"'
            return resp
    slug = _resolve_job_slug(job)
    if not slug:
        return HttpResponseNotFound("Could not resolve site slug")
    content = _fm_read_text(f"scrapers/{slug}/{slug}_dagster.py")
    if content is None:
        return HttpResponseNotFound("Dagster code not generated yet")
    response = HttpResponse(content, content_type="text/x-python")
    response["Content-Disposition"] = f'attachment; filename="{slug}_dagster.py"'
    return response


def _resolve_job_slug(job):
    """Resolve the scraper folder slug for a job."""
    if job.site_folder:
        return job.site_folder.removeprefix("scrapers/")
    if job.site_name:
        name_slug = job.site_name.lower().replace(" ", "-").replace(".", "-")
        for char in name_slug:
            if not char.isalnum() and char != "-":
                name_slug = name_slug.replace(char, "-")
        return name_slug
    # [wave-55 M5] site_folder/site_name stay empty until the graph sets
    # them, so every PENDING row resolved to "" and the CFG panel read
    # input_urls_count=0 while the seed sat under the slug intake itself
    # derived from the URL (_generate_slug — the writer of
    # scrapers/{slug}/input_urls.json).
    if getattr(job, "url", ""):
        from .tasks import _generate_slug

        return _generate_slug(job.url)
    return ""


@login_required
def job_output_view(request, job_id, filename):
    job = _get_job(request, job_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".json"):
        raise Http404("Only JSON files can be viewed")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    slug = _resolve_job_slug(job)
    if not slug:
        raise Http404("No scraper folder for this job")
    # [wave-55 H5] Same boundary as the preview: this route reads any
    # output_*.json in the slug dir, so a stale bookmark or hand-typed URL
    # would otherwise serve another run's bytes under this job's route.
    own = os.path.basename((job.output_file or "").strip())
    if own != safe_name and not _outputs_in_run_window(
            [safe_name], job.started_at or job.created_at, job.completed_at):
        raise Http404("File is not from this job's run")
    key = f"scrapers/{slug}/{safe_name}"
    data = _fm_read_json(key)
    if data is None:
        raise Http404("File not found")
    try:
        pretty = json.dumps(data, indent=2, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        raise Http404("Could not read file")

    from src.content_types import count_items_in_output, get_output_key_label

    _output_key, _item_label = get_output_key_label(job.page_type)
    products = data.get(_output_key, [])
    if not products:
        products = data.get("products", [])  # back-compat: try old key
    _item_count = len(products) if products else count_items_in_output(data)
    download_url = reverse(
        "job_output_download", kwargs={"job_id": job.id, "filename": safe_name}
    )
    return render(
        request,
        "scraper/output_view.html",
        {
            "job": job,
            "filename": safe_name,
            "json_content": pretty,
            "product_count": _item_count,
            "item_count": _item_count,
            "item_label": _item_label,
            "download_url": download_url,
        },
    )


@login_required
def job_output_download(request, job_id, filename):
    job = _get_job(request, job_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".json"):
        raise Http404("Only JSON files can be downloaded")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    slug = _resolve_job_slug(job)
    if not slug:
        raise Http404("No scraper folder for this job")
    # [wave-55 H5] Same boundary as the preview: this route reads any
    # output_*.json in the slug dir, so a stale bookmark or hand-typed URL
    # would otherwise serve another run's bytes under this job's route.
    own = os.path.basename((job.output_file or "").strip())
    if own != safe_name and not _outputs_in_run_window(
            [safe_name], job.started_at or job.created_at, job.completed_at):
        raise Http404("File is not from this job's run")
    key = f"scrapers/{slug}/{safe_name}"
    import src.artifacts as artifacts
    try:
        data = artifacts.read(key)
    except FileNotFoundError:
        raise Http404("File not found")
    resp = HttpResponse(data, content_type="application/json")
    resp["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return resp


@login_required
def job_restart(request, job_id):
    job = _get_job(request, job_id)
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    if job.status in [
        ScrapeJob.STATUS_COMPLETED,
        ScrapeJob.STATUS_FAILED,
        ScrapeJob.STATUS_CANCELLED,
    ]:
        # Intake "Re-run" sends an optional prompt → store as notes for the
        # agents to see. It ALSO sends the edited config (target_fields, scope,
        # etc.) so the new job picks up the user's dashboard edits. Non-AJAX
        # (job_detail button) sends nothing → falls back to old job's config.
        rerun_prompt = request.POST.get("prompt", "").strip() if request.method == "POST" else ""

        # Full re-run (the "Full re-run" button/link): bypass the selective
        # rescrape diff — wipe the stale workspace + analysis archive and
        # regenerate EVERY phase, even when a prior completed job exists.
        force_full = (
            request.POST.get("force_full") == "1" or request.GET.get("full") == "1"
        )

        def _post_or_old(field, old_val):
            v = request.POST.get(field)
            return v if v is not None else old_val

        _tf = request.POST.get("target_fields", "")
        if _tf:
            _tf = [f.strip() for f in _tf.split(",") if f.strip()]
        else:
            _tf = job.target_fields

        # [wave-32 B3] Host gate on EXPLICITLY posted discovery config — the
        # intake Re-run posts the edited form here, so this is the live hole
        # a fresh cross-host search_criteria walks through past any
        # intake-only gate. Inherited values (no POST key) are NOT
        # re-checked: a job clean at creation stays clean.
        if "search_criteria" in request.POST or "search_url" in request.POST:
            from src.registrable import registrable_of

            job_reg = registrable_of(job.url)
            if job_reg:
                _cand_text = " ".join(filter(None, (
                    request.POST.get("search_criteria", ""),
                    request.POST.get("search_url", ""),
                )))
                _offending = sorted({
                    u for u in re.findall(r"https?://[^\s,]+", _cand_text)
                    if registrable_of(u) and registrable_of(u) != job_reg
                })
                if _offending:
                    return JsonResponse(
                        {
                            "error": (
                                f"search_criteria/search_url must be on "
                                f"{job_reg} — cross-host URLs would be "
                                f"silently dropped by the pipeline: "
                                f"{', '.join(u[:80] for u in _offending)}"
                            ),
                            "host_mismatch": {
                                "job_host": job_reg,
                                "offending_urls": _offending,
                            },
                        },
                        status=422,
                    )

        # [wave-40 T5] A url_list re-run whose URL list is gone everywhere is
        # unrecoverable — it would re-die ~4s into setup_workspace (prod
        # 775-814). Gate AFTER the host gate; no repair here: the intake form
        # is where a coerced PDP gets (re-)seeded.
        from .tasks import _generate_slug

        _slug = _generate_slug(job.url)
        _restart_site = Site.objects.filter(slug=_slug).first()
        _reason = missing_url_list_reason(
            job.input_mode,
            "",
            bool(_restart_site and _restart_site.input_urls),
            _fm_file_exists_failopen(_slug),
        )
        if _reason:
            return JsonResponse({"error": _reason, "missing_url_list": True}, status=422)

        # ── [wave-78] Layer 0 rerun triage — deterministic + synchronous, ──
        # BEFORE the row is created. The A3 fix-shaped gate first: a plain
        # re-run (no prompt/fields/nav/field-notes change) triages NOTHING —
        # byte-identical to today. Only a fix-shaped change reaches the pure
        # classifier: a drop/reorder/alias-rename of already-resolved chips
        # → lane 1_project (stamped when mode=on, logged-only when observe).
        from .triage import (
            build_decision,
            layer0_lane_for_restart,
            log_triage,
            restart_changed_vs_prior,
            write_triage_decision,
        )

        _lane_decision, _lane_why, _lane_stamp = "", "", ""
        _notes_val = _strip_scope_shortfall_notes(
            rerun_prompt or _post_or_old("notes", job.notes)
        )
        _fnotes_val = _restart_field_notes(request, job)
        if restart_changed_vs_prior(
            job,
            notes=_notes_val,
            target_fields=_tf,
            field_notes=_fnotes_val,
            search_criteria=_post_or_old("search_criteria", job.search_criteria),
            search_url=_post_or_old("search_url", job.search_url),
        ):
            _cand, _cand_why = layer0_lane_for_restart(job, _tf)
            if _cand:
                _lane_decision, _lane_why, _lane_stamp = _cand, _cand_why, _cand

        new_job = ScrapeJob.objects.create(
            url=job.url,
            product_url=job.product_url,
            currency=job.currency,
            page_type=job.page_type,
            input_mode=job.input_mode,
            search_criteria=_post_or_old("search_criteria", job.search_criteria),
            search_url=_post_or_old("search_url", job.search_url),
            target_fields=_tf,
            # W27-4: instructions carry to the re-run so a redrive keeps the
            # same field guidance. [wave-77] The dashboard's edited chip notes
            # (posted field_notes_json) ride via _restart_field_notes — merged
            # with schema_text descriptions exactly like intake.
            field_notes=_fnotes_val,
            scope=_post_or_old("scope", job.scope),
            scope_value=_post_or_old("scope_value", job.scope_value),
            schema_text=_post_or_old("schema_text", job.schema_text or ""),
            notes=_notes_val,
            full_extraction=job.full_extraction,
            skip_approvals=job.skip_approvals,
            # Dagster opt-in carries to the re-run: the intake re-run form posts
            # the checkbox state explicitly ('1'/'0'); a bare job_detail re-run
            # (no checkbox in that form) copies the old job's choice.
            dagster_enabled=(
                request.POST.get("dagster_enabled") == "1"
                if "dagster_enabled" in request.POST
                else job.dagster_enabled
            ),
            user=request.user,
            # [wave-27 W27-8] Rerun lineage — parent = the immediate source,
            # origin = the chain root (job_restart is the ONLY creator that
            # sets these; fresh-create paths stay unlinked).
            parent_job=job,
            origin_job=job.origin_job or job,
            triage_lane=_lane_stamp,
        )

        # [wave-78 A1] the decision artifact + the audit row land right
        # after create (SessionLog needs the new row's id).
        if _lane_decision:
            log_triage(new_job, 0, _lane_decision, _lane_why)
            write_triage_decision(
                new_job,
                build_decision(
                    job, new_job, _lane_decision, layer=0,
                    rationale=_lane_why, model=None,
                ),
            )

        from .tasks import dispatch_scrape_job

        # [wave-15 1.0] keystone: stamp BEFORE publish (see dispatch_scrape_job).
        dispatch_scrape_job(new_job.id, rescrape=True, force_full=force_full)
        if is_ajax:
            return JsonResponse(
                {
                    "job_id": new_job.id,
                    "events_url": reverse("job_events", args=[new_job.id]),
                    "api_url": reverse("job_api", args=[new_job.id]),
                    "tool_calls_url": reverse("tool_calls_api", args=[new_job.id]),
                    "scraper_code_url": reverse("scraper_code", args=[new_job.id]),
                    "dagster_code_url": reverse("dagster_code", args=[new_job.id]),
                    "cancel_url": reverse("job_cancel", args=[new_job.id]),
                }
            )
        # [wave-42c] The intake status board's Retry posts from=intake_status
        # (its form must stay POST-only — /restart/ spawns a job per call, a
        # GET link would fire on prefetch). Land THAT caller back in the
        # intake UI on the new job's dashboard deep-link; job_detail is the
        # legacy page. All other non-AJAX callers keep the legacy redirect.
        if request.POST.get("from") == "intake_status":
            return redirect(f"{reverse('intake')}?job={new_job.id}")
        return redirect("job_detail", job_id=new_job.id)
    if is_ajax:
        return JsonResponse(
            {"error": "job is not in a restartable state"}, status=409
        )
    if request.POST.get("from") == "intake_status":
        return redirect(f"{reverse('intake')}?job={job.id}")
    return redirect("job_detail", job_id=job.id)


@login_required
def job_update(request, job_id):
    """AJAX: in-place update of a ScrapeJob's mutable fields.

    The first generic job-mutation endpoint — hosts rename (title), config-save
    (target_fields/scope/notes/nav), and bookmark (is_saved). Strict allowlist;
    unknown fields are ignored.
    """
    if request.method != "POST" or request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "POST + AJAX required"}, status=400)
    job = _get_job(request, job_id)
    update_fields = []

    if "title" in request.POST:
        job.title = (request.POST.get("title") or "").strip()[:200]
        update_fields.append("title")

    if "target_fields" in request.POST:
        tf = (request.POST.get("target_fields") or "").strip()
        # [wave-72] an EMPTY posted value keeps the prior contract (mirrors
        # job_restart's fallback): a cfg-panel save that never rendered chips
        # (deep-link hydrate failure) must not wipe the job's asked fields.
        job.target_fields = (
            [f.strip() for f in tf.split(",") if f.strip()] if tf
            else list(job.target_fields or [])
        )
        update_fields.append("target_fields")
        # [wave-36 F3] A chip edit invalidates the resolved contract — the
        # content hash can never match again, but clearing keeps the row
        # honest for check_tracker's resolved-vs-resolved diff and any
        # partner-API read.
        if job.field_mapping:
            job.field_mapping = None
            update_fields.append("field_mapping")

    if "field_notes_json" in request.POST:
        # W27-4: the dashboard's per-field ✎ notes (chip order edits ride with
        # target_fields above).
        job.field_notes = _clean_field_notes(request.POST.get("field_notes_json"))
        update_fields.append("field_notes")

    for fld in ("scope", "scope_value", "notes", "search_criteria", "search_url"):
        if fld in request.POST:
            setattr(job, fld, (request.POST.get(fld) or "").strip())
            update_fields.append(fld)

    if "is_saved" in request.POST:
        v = (request.POST.get("is_saved") or "").strip().lower()
        job.is_saved = v in ("1", "true", "yes", "on")
        update_fields.append("is_saved")

    if update_fields:
        job.save(update_fields=update_fields)
        logger.info("job_update: job %d updated %s", job.id, update_fields)

    return JsonResponse(
        {
            "id": job.id,
            "title": job.title,
            "is_saved": job.is_saved,
            "target_fields": job.target_fields,
            "field_notes": job.field_notes,
            "scope": job.scope,
            "scope_value": job.scope_value,
            "notes": job.notes,
            "search_criteria": job.search_criteria,
            "search_url": job.search_url,
        }
    )


def _build_resume_value(approval: Approval, choice: str, feedback: str) -> dict:
    response_data = approval.response_data or {}
    decisions = response_data.get("decisions", [])

    decision_type = "approve"
    for d in decisions:
        if d.get("label") == choice or d.get("type") == choice:
            decision_type = d.get("type", "approve")
            break

    if choice in ("Cancel", "Abort", "No", "stop", "Stop"):
        decision_type = "reject"

    human_response = {"decision": decision_type, "label": choice, "feedback": feedback}
    return human_response


@login_required
def _approval_scope(request):
    """F11: the approval visibility scope. Superusers see ALL pending approvals;
    regular users see their own PLUS ownerless ones (auto-queued jobs have
    user=None and were invisible to everyone but Django admin — prod 257 sat
    pending for days)."""
    if request.user.is_superuser:
        # Match-all Q, NOT None: callers do .filter(_approval_scope(request)),
        # and filter(None) raised TypeError — every /approvals/ and
        # /approvals/count/ request by a SUPERUSER 500'd since 41f2828
        # (prod: badge silently zeroed by the dashboard's .catch(), approvals
        # page unreachable).
        return Q()
    return Q(job__user=request.user) | Q(job__user__isnull=True)


def _approval_visible(approval, request) -> bool:
    """F11 companion: can this user act on this approval?"""
    return (
        request.user.is_superuser
        or approval.job_id is None
        or approval.job is None
        or approval.job.user_id == request.user.id
        or approval.job.user_id is None
    )


@login_required
def approval_inline(request, job_id, approval_id):
    approval = get_object_or_404(Approval, pk=approval_id, job_id=job_id)
    if not _approval_visible(approval, request):
        raise Http404("approval not found")
    choice = request.POST.get("choice", "")
    feedback = request.POST.get("feedback", "").strip()

    if not choice:
        return redirect("job_detail", job_id=job_id)

    human_response = _build_resume_value(approval, choice, feedback)

    # N3: record the user's actual decision — a Cancel is a rejection, not an
    # approval (prod approvals 398/399 permanently said 'approved' on cancels).
    approval.status = (
        Approval.STATUS_REJECTED
        if human_response.get("decision") == "reject"
        else Approval.STATUS_APPROVED
    )
    approval.human_response = choice
    approval.resolved_at = timezone.now()
    approval.save(update_fields=["status", "resolved_at", "human_response"])

    try:
        from .tasks import resume_scrape_task

        resume_scrape_task.delay(approval.job.id, human_response)
    except Exception as e:
        logger.error("Failed to resume graph for job %d: %s", approval.job.id, e)

    return redirect("job_detail", job_id=job_id)


@login_required
def pending_approvals_fragment(request, job_id):
    approvals = Approval.objects.filter(
        job_id=job_id, status=Approval.STATUS_PENDING
    ).order_by("-created_at")
    if not approvals:
        return JsonResponse({"html": ""})
    from django.template.loader import render_to_string

    html = render_to_string(
        "scraper/_approval_cards.html",
        {
            "job_id": job_id,
            "pending_approvals": approvals,
        },
        request=request,
    )
    return JsonResponse({"html": html})


@login_required
def approval_list(request):
    approvals = (
        Approval.objects.filter(status=Approval.STATUS_PENDING).filter(_approval_scope(request))
        .select_related("job")
        .order_by("-created_at")
    )
    return render(request, "scraper/approval_list.html", {"approvals": approvals})


@login_required
def approval_count(request):
    count = Approval.objects.filter(status=Approval.STATUS_PENDING).filter(_approval_scope(request)).count()
    return JsonResponse({"count": count})


@login_required
def approval_detail(request, approval_id):
    approval = get_object_or_404(Approval, pk=approval_id)
    if not _approval_visible(approval, request):
        raise Http404("approval not found")
    if request.method == "POST":
        choice = request.POST.get("choice", "")
        feedback = request.POST.get("feedback", "").strip()

        if not choice:
            return redirect("approval_list")

        human_response = _build_resume_value(approval, choice, feedback)

        # N3 (approval_detail): same rejection recording as approval_inline.
        approval.status = (
            Approval.STATUS_REJECTED
            if human_response.get("decision") == "reject"
            else Approval.STATUS_APPROVED
        )
        approval.human_response = choice
        approval.resolved_at = timezone.now()
        approval.save(update_fields=["status", "resolved_at", "human_response"])

        if approval.job.graph_thread_id:
            try:
                from .tasks import resume_scrape_task

                resume_scrape_task.delay(approval.job.id, human_response)
            except Exception as exc:
                logger.error(
                    "Failed to resume graph for job %d: %s", approval.job.id, exc
                )

        return redirect("approval_list")

    return render(request, "scraper/approval_detail.html", {"approval": approval})


@login_required
def scraper_code_json(request, job_id):
    job = _get_job(request, job_id)
    # Per-job attribution first; then the shared production scraper.
    key = _resolve_stored_path(job.scraper_file)
    if not key and job.site_folder:
        _k = f"scrapers/{job.site_folder.removeprefix('scrapers/')}/scraper.py"
        if _fm_exists(_k):
            key = _k
    if not key:
        return JsonResponse({"error": "Scraper file not found"}, status=404)
    code = _fm_read_text(key)
    if code is None:
        return JsonResponse({"error": "Scraper file not readable"}, status=500)
    return JsonResponse({"path": key, "code": code})


def _outputs_in_run_window(names, started_at, completed_at=None):
    """The job-era subset of ``names`` (bare ``output_*.json`` filenames).

    [wave-55 H5] Every run for a site shares one ``scrapers/{slug}/`` prefix,
    so a file stamped outside ``[started_at - JOB_OUTPUT_WINDOW_SECONDS,
    completed_at + JOB_OUTPUT_WINDOW_SECONDS]`` belongs to another run — jobs
    1186/1198 were served a later run's 10-row output while their own
    product_count was 1. The lower bound used to be 120s and there was no
    upper bound at all. A name with no parseable stamp carries no era claim
    and is never in-window.
    """
    def _utc(value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=dt_timezone.utc)
        return value

    if started_at is None:
        return []
    low = _utc(started_at) - timedelta(seconds=JOB_OUTPUT_WINDOW_SECONDS)
    high = (
        _utc(completed_at) + timedelta(seconds=JOB_OUTPUT_WINDOW_SECONDS)
        if completed_at else None
    )
    in_window = []
    for name in names:
        ts = _output_key_ts(name)
        if ts is None:
            continue
        if ts < low:
            continue
        if high is not None and ts > high:
            continue
        in_window.append(name)
    return in_window


def _resolve_job_output(job):
    """Return (fm_key, filename, note) for THIS job's output file.

    All runs for a site share one scrapers/{slug}/ prefix in the File Master, so
    picking the newest there would show another job's output. We prefer the job's
    own ``output_file`` (authoritative, now an FM key); else the newest
    output_*.json whose timestamp falls within this job's run window.
    ``note`` is empty when a file was resolved and the retention marker when
    the job's own era holds no surviving artifact.
    """
    if job.status == ScrapeJob.STATUS_PENDING:
        return None, None, ""
    # 1. authoritative output_file (FM key now)
    of = (job.output_file or "").strip()
    had_pointer = bool(of)
    key = _fm_key_for(of)
    if key and _fm_exists(key):
        return key, os.path.basename(key), ""
    # 2. slug → outputs in FM within the run window
    slug = _resolve_job_slug(job)
    if not slug:
        try:
            from .tasks import _generate_slug

            slug = _generate_slug(job.url)
        except Exception:
            slug = ""
    if not slug:
        return None, None, ""
    outs = [
        k for k in _fm_list(f"scrapers/{slug}/")
        if k.split("/")[-1].startswith("output_") and k.endswith(".json")
    ]
    if not outs:
        return None, None, ""

    def _fname(k):
        return k.split("/")[-1]

    # No start stamp (a fast-fail before the graph claimed the row) anchors on
    # created_at — the old unbounded "newest in slug" arm is gone either way.
    anchor = job.started_at or job.created_at
    by_name = {_fname(k): k for k in outs}
    in_window = [
        by_name[n]
        for n in _outputs_in_run_window(list(by_name), anchor, job.completed_at)
    ]
    if in_window:
        # job-76 myhouse: a --discover-only artifact (URL stubs) must not
        # be surfaced as the job's output ("40 products" on a FAILED job).
        extracted = [k for k in in_window if not _is_discovery_output_key(k)]
        pick = extracted[0] if extracted else None
        if pick:
            return pick, _fname(pick), ""
        return None, None, ""
    # Nothing in the job's own era. An out-of-era file is another run's output
    # — never serve it in this job's name — but only a job that HAD an output
    # may be told retention pruned it (a job whose output_file was always
    # empty has nothing of its own to prune).
    return None, None, OUTPUT_PRUNED_NOTE if had_pointer else ""


def _output_key_ts(fname: str):
    """Parse the run timestamp from an ``output_*.json`` FM key.

    Handles both naming generations: ``output_%Y-%m-%d_%H%M%S.json`` and the
    unique-per-process ``output_%Y-%m-%d_%H%M%S_%f_<pid>.json`` (job-71 — the
    old strict strptime silently skipped every new-format name, which would
    have blanked the run-window output lookup).
    """
    stem = fname.split("/")[-1]
    if not (stem.startswith("output_") and stem.endswith(".json")):
        return None
    body = stem[len("output_"): -len(".json")]
    try:
        return datetime.strptime(body, "%Y-%m-%d_%H%M%S").replace(tzinfo=dt_timezone.utc)
    except ValueError:
        pass
    # Unique-per-process name: output_<date>_<time>_<micros>_<pid> — the run
    # stamp is the date + time segments.
    segs = body.split("_")
    if len(segs) >= 4:
        try:
            return datetime.strptime("_".join(segs[:2]), "%Y-%m-%d_%H%M%S").replace(
                tzinfo=dt_timezone.utc
            )
        except ValueError:
            return None
    return None


def _is_discovery_output_key(key: str) -> bool:
    """True when the FM artifact is a ``--discover-only`` output (URL stubs).

    Mirrors ``agents.nodes.route_after_testing._is_discovery_output`` — kept
    local so views don't import the agent graph. Files without the
    ``metadata.phase`` tag are treated as extraction (pre-tagging outputs).
    """
    try:
        data = _fm_read_json(key)
    except Exception:
        return False
    return isinstance(data, dict) and (data.get("metadata") or {}).get("phase") == "discovery"


def _job_output_preview(job) -> dict | None:
    """This job's extracted output, for the intake Sample Output card.

    Returns {filename, output_key, item_label, count, records (first 3),
    download_url} or None when no output exists yet. Uses _resolve_job_output so
    the preview is always THIS job's output, not another run's. Caps records so
    the job_api payload stays small (full output is via download_url).
    """
    key, fname, note = _resolve_job_output(job)
    if not key:
        # [wave-55 H5] The keep-5 prune took this job's era — say so instead of
        # leaving the card to imply there was never an output.
        if note:
            return {
                "filename": None,
                "output_key": None,
                "item_label": None,
                "count": None,
                "records": [],
                "download_url": None,
                "note": note,
            }
        return None
    data = _fm_read_json(key)
    if data is None:
        return None
    from src.content_types import count_items_in_output, get_output_key_label

    out_key, label = get_output_key_label(job.page_type)
    items = data.get(out_key) or data.get("products") or []
    count = len(items) if isinstance(items, list) and items else count_items_in_output(data)
    records = items[:3] if isinstance(items, list) else []
    return {
        "filename": fname,
        "output_key": out_key,
        "item_label": label,
        "count": count,
        "records": records,
        "download_url": f"/jobs/{job.id}/output/{fname}/download/",
    }


def _job_run_history(job, limit: int = 15) -> list:
    """Recent jobs for the same site (URL) — the Run History table.

    Includes the current job, so the current run always shows (and updates to
    COMPLETED + record count when it finishes). Each row carries per-run
    scraper/output download URLs.
    """
    runs: list = []
    qs = ScrapeJob.objects.filter(url=job.url, user=job.user).order_by("-created_at")[:limit]
    for j in qs:
        # per-run output: this run's own output_file / window, not the site's latest
        _sd, out_fname, _note = _resolve_job_output(j)
        out_url = f"/jobs/{j.id}/output/{out_fname}/download/" if out_fname else None
        dur = None
        if j.started_at and j.completed_at:
            dur = (j.completed_at - j.started_at).total_seconds()
        runs.append(
            {
                "id": j.id,
                "status": j.status,
                "when": j.created_at.isoformat() if j.created_at else None,
                "records": j.product_count,
                "duration_seconds": dur,
                "scraper_url": f"/jobs/{j.id}/scraper-code/",
                "output_url": out_url,
                "current": j.id == job.id,
            }
        )
    return runs


# [wave-41] Deep-link restore cap: job_api exposes the run's url_list seed for
# the intake cfg panel, but a production list can hold thousands of URLs and
# job_api is polled — past the cap the payload carries the count only.
INPUT_URLS_DISPLAY_CAP = 500


def _job_input_urls(job) -> dict:
    """The effective url_list seed this job consumes, for display only.

    The ScrapeJob row carries NO URL list — intake/API persist pastes to
    scrapers/{slug}/input_urls.json and the pipeline reads Site.input_urls
    first with the FM file as fallback (tasks discovery order). Mirror that
    exact order so the deep-link cfg panel shows what the run actually uses.
    """
    empty = {"input_urls": [], "input_urls_count": 0, "input_urls_truncated": False}
    if (job.input_mode or "") != "url_list":
        return empty
    urls: list = []
    slug = _resolve_job_slug(job)
    # [wave-55 H14] Slug has no unique constraint yet and prod carried 101
    # duplicate groups: Meta's -created_at ordering makes `.first()` an
    # arbitrary pick (and same-second rows tie nondeterministically). The
    # lowest id is the canonical row — same rule migration 0046 dedupes by.
    site = (
        Site.objects.filter(slug=slug).order_by("id").first() if slug else None
    )
    if site is not None and site.input_urls:
        urls = [u for u in site.input_urls if isinstance(u, str)]
    elif slug:
        data = _fm_read_json(f"scrapers/{slug}/input_urls.json")
        if isinstance(data, dict):
            urls = [u for u in (data.get("urls") or []) if isinstance(u, str)]
    return {
        "input_urls": urls[:INPUT_URLS_DISPLAY_CAP],
        "input_urls_count": len(urls),
        "input_urls_truncated": len(urls) > INPUT_URLS_DISPLAY_CAP,
        # [wave-57 class 1a] Panel truth (wave-54 contract): a seed set that
        # reads as listings drives the runtime scope gate's extending arm —
        # the panel must say so, not describe a plain N-item url_list.
        **(
            {"seeds_class": "listing_shaped"}
            if _seeds_class(urls) == "listing_shaped" else {}
        ),
    }


def _seeds_class(urls: list) -> str:
    """Best-effort shape class of a url_list seed set (display + panel
    truth). '' when the classifier cannot judge."""
    try:
        from src.discovery_quality import seeds_are_listing_shaped

        return "listing_shaped" if seeds_are_listing_shaped(urls) else ""
    except Exception:
        return ""


def _display_target_fields(job) -> list:
    """The fields the UI presents as THIS job's contract.

    ``target_fields`` is empty on legacy jobs (pre-intake-ui) and on jobs
    whose contract the intake resolver wrote into ``field_mapping`` — on a
    deep-link (?job=N) those rendered NO chips at all (the user-reported
    "?job=N does not show the asked fields" bug). Fallback chain, first
    non-empty wins: raw chips → ``field_mapping["resolved_fields"]`` → the
    content-type registry core for the job's page type. Retroactive — no
    migration, no stored copy.
    """
    fields = [str(f) for f in (job.target_fields or []) if str(f).strip()]
    if fields:
        return fields
    try:
        resolved = (job.field_mapping or {}).get("resolved_fields") or []
        fields = [str(f) for f in resolved if str(f).strip()]
    except Exception:
        fields = []
    if fields:
        return fields
    try:
        from src.content_types import get_content_type

        ct = get_content_type((getattr(job, "page_type", "") or "product").lower())
        return [str(f) for f in (ct.core_field_names if ct else ())]
    except Exception:
        return []


@login_required
def job_api(request, job_id):
    job = _get_job(request, job_id)
    since_seq = int(request.GET.get("since_seq", 0))
    return JsonResponse(
        {
            "id": job.id,
            "url": job.url,
            "product_url": job.product_url,
            "currency": job.currency,
            "status": job.status,
            "site_name": job.site_name,
            "platform": job.platform,
            # Intake-revision: display title + saved bookmark.
            "title": job.title,
            "is_saved": job.is_saved,
            # Owner info (only populated when an admin is viewing another user's job).
            "owner_username": (job.user.username if (request.user.is_superuser and job.user_id) else None),
            "owner_email": (job.user.email if (request.user.is_superuser and job.user_id) else None),
            # Intake config (drives the Current Configuration panel on deep-link)
            "target_fields": _display_target_fields(job),
            # [wave-72] core fields the pipeline declared unavailable — the
            # intake deep-link badges these chips "n/a".
            "fields_unavailable": list(getattr(job, "fields_unavailable", None) or []),
            "input_mode": job.input_mode,
            "search_criteria": job.search_criteria,
            "search_url": job.search_url,
            "scope": job.scope,
            "scope_value": job.scope_value,
            "notes": job.notes,
            # [wave-41] url_list seed for the deep-link cfg panel (display-capped)
            **_job_input_urls(job),
            "schema_text": job.schema_text or "",
            "product_count": job.product_count,
            "output_file": job.output_file,
            "site_folder": job.site_folder,
            "full_extraction": job.full_extraction,
            "error_message": job.error_message,
            # [wave-44] skill provenance for the intake deep-link Skills panel
            # (derived read-only from SessionLog/ToolCallLog — see
            # skills_summary.summarize_job_skills)
            "skills": summarize_job_skills(job.id),
            "created_at": job.created_at.isoformat(),
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "steps": [
                {
                    "phase": s.phase,
                    "status": s.status,
                    "notes": s.notes,
                    "started_at": s.started_at.isoformat() if s.started_at else None,
                    "completed_at": s.completed_at.isoformat()
                    if s.completed_at
                    else None,
                }
                for s in _ordered_steps(job)
            ],
            "approvals": [
                {
                    "id": a.id,
                    "type": a.approval_type,
                    "question": a.question,
                    "status": a.status,
                    "created_at": a.created_at.isoformat(),
                }
                for a in job.approvals.all()
            ],
            "logs": [
                {
                    "seq": log.seq,
                    "role": log.role,
                    "agent": log.agent,
                    "content": log.content,
                    "created_at": log.created_at.isoformat(),
                }
                for log in job.session_logs.filter(seq__gt=since_seq).order_by("seq")
            ],
            "total_log_count": job.session_logs.count(),
            "output_preview": _job_output_preview(job),
            "run_history": _job_run_history(job),
        }
    )


@login_required
def job_logs_api(request, job_id):
    job = _get_job(request, job_id)
    since_seq = int(request.GET.get("since_seq", 0))
    logs = [
        {
            "seq": log.seq,
            "role": log.role,
            "agent": log.agent,
            "content": log.content,
            "created_at": log.created_at.isoformat(),
        }
        for log in job.session_logs.filter(seq__gt=since_seq).order_by("seq")[:100]
    ]
    return JsonResponse({"logs": logs, "total_log_count": job.session_logs.count()})


@login_required
def job_events(request, job_id):
    # Authorize: admins see any job, regular users only their own.
    _get_job(request, job_id)
    terminal_states = {
        ScrapeJob.STATUS_COMPLETED,
        ScrapeJob.STATUS_FAILED,
        ScrapeJob.STATUS_CANCELLED,
    }

    def event_stream():
        if redis_client is not None:
            try:
                pubsub = redis_client.pubsub()
                pubsub.subscribe(f"job:{job_id}")
                pubsub.subscribe(f"job:{job_id}:status")
                pubsub.subscribe(f"job:{job_id}:syslog")

                job = ScrapeJob.objects.get(pk=job_id)
                data = json.dumps({"type": "status", "status": job.status})
                yield f"event: status\ndata: {data}\n\n"

                if job.status in terminal_states:
                    data = json.dumps({"type": "done", "status": job.status})
                    yield f"event: done\ndata: {data}\n\n"
                    pubsub.unsubscribe()
                    pubsub.close()
                    return

                for message in pubsub.listen():
                    if message["type"] == "message":
                        yield f"data: {message['data']}\n\n"
                        try:
                            msg_data = (
                                json.loads(message["data"])
                                if isinstance(message["data"], str)
                                else message["data"]
                            )
                            if msg_data.get("type") == "done":
                                pubsub.unsubscribe()
                                pubsub.close()
                                return
                        except (json.JSONDecodeError, TypeError):
                            pass
            except Exception as e:
                logger.warning(
                    f"Redis pub/sub failed for job {job_id}, falling back to DB polling: {e}"
                )

        job = ScrapeJob.objects.get(pk=job_id)
        last_seq = 0
        last_status = job.status
        poll_count = 0

        while poll_count < 1200:
            job.refresh_from_db(fields=["status"])
            if job.status != last_status:
                data = json.dumps({"type": "status", "status": job.status})
                yield f"event: status\ndata: {data}\n\n"
                last_status = job.status

            if job.status in terminal_states:
                data = json.dumps({"type": "done", "status": job.status})
                yield f"event: done\ndata: {data}\n\n"
                break

            new_logs = job.session_logs.filter(seq__gt=last_seq).order_by("seq")
            logs_batch = []
            for log in new_logs[:20]:
                logs_batch.append(
                    {
                        "seq": log.seq,
                        "role": log.role,
                        "agent": log.agent,
                        "content": log.content,
                        "created_at": log.created_at.isoformat(),
                    }
                )
            if logs_batch:
                last_seq = logs_batch[-1]["seq"]
                data = json.dumps({"type": "logs", "logs": logs_batch})
                yield f"event: logs\ndata: {data}\n\n"

            poll_count += 1
            time.sleep(2)

    response = StreamingHttpResponse(
        event_stream(),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@login_required
def job_resume(request, job_id):
    job = _get_job(request, job_id)

    if request.method == "POST":
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse(
                {"status": "error", "message": "Invalid JSON in request body"},
                status=400,
            )
        response = data.get("response")
        if not isinstance(response, dict) or "decision" not in response:
            return JsonResponse(
                {"status": "error", "message": "Response must be a dict with a 'decision' key"},
                status=400,
            )
        try:
            from .tasks import resume_scrape_task

            resume_scrape_task.delay(job.id, response)
        except ImportError:
            logger.warning("resume_scrape_task not yet implemented in tasks.py")
            return JsonResponse(
                {
                    "status": "error",
                    "message": "resume_scrape_task not yet implemented",
                },
                status=501,
            )
        except Exception as e:
            logger.error(f"Failed to resume graph for job {job.id}: {e}")
            return JsonResponse({"status": "error", "message": str(e)}, status=500)
        return JsonResponse({"status": "resumed"})

    return JsonResponse({"thread_id": job.graph_thread_id, "status": job.status})


@login_required
def tool_calls_api(request, job_id):
    job = _get_job(request, job_id)
    agent_filter = request.GET.get("agent", "")
    qs = job.tool_call_logs.order_by("call_seq")
    if agent_filter:
        qs = qs.filter(agent=agent_filter)
    data = []
    for tc in qs:
        data.append(
            {
                "id": tc.id,
                "agent": tc.agent,
                "tool_name": tc.tool_name,
                "call_seq": tc.call_seq,
                "args_summary": tc.args_summary,
                "result_summary": tc.result_summary,
            }
        )
    return JsonResponse({"tool_calls": data})


@login_required
def agent_summary(request, job_id: int):
    job = _get_job(request, job_id)
    agent_filter = request.GET.get("agent", "")
    logs = SessionLog.objects.filter(job=job)
    if agent_filter:
        logs = logs.filter(agent=agent_filter)
    logs = logs.order_by("seq")

    agents = {}
    for log in logs:
        agent = log.agent or "system"
        if agent not in agents:
            agents[agent] = {"name": agent, "logs": [], "assistant_msgs": []}
        role_label = {
            "assistant": "Assistant",
            "tool": "Tool",
            "user": "User",
            "system": "System",
        }.get(log.role, log.role)
        content = str(log.content)
        if log.role == "assistant":
            agents[agent]["assistant_msgs"].append(content)
        agents[agent]["logs"].append({"role": role_label, "content": content[:20000]})

    summaries = []
    # P0-18: iterate ALL agents (no hardcoded allowlist — the old list missed
    # navigation-agent, code-reviewer, dagster-converter, and the fallback
    # branch DISCARDED available assistant messages to write "(No summary
    # available)"). With canonical naming (Layer 1) and ROLE_SYSTEM for tool
    # traces (Layer 2), every agent now has clean assistant messages.
    for agent_name, agent_data in agents.items():
        summary_md = f"# {agent_name.replace('-', ' ').title()}\n\n"
        for msg in agent_data["assistant_msgs"]:
            summary_md += f"{msg}\n\n"
        _tool_calls = sum(1 for lg in agent_data["logs"] if lg["role"] == "Tool")
        if not agent_data["assistant_msgs"] and _tool_calls:
            summary_md += f"(tool-only run — {_tool_calls} tool calls)\n"
        summary_md += f"---\n**Total tool calls:** {_tool_calls}\n"
        summaries.append({"agent": agent_name, "summary": summary_md})

    return render(
        request,
        "scraper/agent_summary.html",
        {"job": job, "summaries": summaries, "agent_filter": agent_filter},
    )


@login_required
def probe_cache(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "delete":
            entry_id = request.POST.get("entry_id")
            ProbeCache.objects.filter(pk=entry_id).delete()
        elif action == "clear_expired":
            from datetime import timedelta

            cutoff = timezone.now() - timedelta(hours=4)
            ProbeCache.objects.filter(cached_at__lt=cutoff).delete()
        elif action == "clear_all":
            ProbeCache.objects.all().delete()
        return redirect("probe_cache")

    entries = ProbeCache.objects.all().order_by("-cached_at")

    return render(request, "scraper/probe_cache.html", {"entries": entries})


BROWSER_SERVICE_URL = os.environ.get(
    "BROWSER_SERVICE_URL", "http://browser_service:8001"
)


@login_required
def probe_tester(request):
    if (
        request.method != "POST"
        or request.headers.get("x-requested-with") != "XMLHttpRequest"
    ):
        return render(request, "scraper/probe_tester.html", {"initial_url": ""})

    url = request.POST.get("url", "").strip()
    method = request.POST.get("method", "")

    if not url or not method:
        return JsonResponse({"error": "url and method required"}, status=400)

    try:
        resp = httpx.post(
            f"{BROWSER_SERVICE_URL}/probe-single",
            json={"url": url, "method": method, "timeout": 60},
            timeout=120,
        )
        resp.raise_for_status()
        data = resp.json()
        return JsonResponse(data)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            # [wave-33 C1a] honest backpressure to the probe-tester UI.
            return JsonResponse(
                {
                    "success": False,
                    "throttled": True,
                    "error": "browser-service busy (HTTP 429) — try again shortly",
                },
                status=429,
            )
        return JsonResponse(
            {"success": False, "error": str(exc)[:500]}, status=502
        )
    except httpx.ReadTimeout:
        return JsonResponse({"success": False, "error": "Probe timed out (120s)"})
    except Exception as exc:
        return JsonResponse({"success": False, "error": str(exc)[:500]}, status=500)


@login_required
def probe_tester_clear_cache(request):
    if (
        request.method != "POST"
        or request.headers.get("x-requested-with") != "XMLHttpRequest"
    ):
        return JsonResponse({"error": "POST required"}, status=400)

    domain = request.POST.get("domain", "").strip()
    if not domain:
        return JsonResponse({"error": "domain required"}, status=400)

    from scraper.models import ProbeCache

    deleted = ProbeCache.objects.filter(domain=domain).delete()
    logger.info("Probe tester: cleared cache for %s (%d entries)", domain, deleted)
    return JsonResponse({"domain": domain, "deleted": deleted})


@login_required
def probe_tester_update_cache(request):
    if (
        request.method != "POST"
        or request.headers.get("x-requested-with") != "XMLHttpRequest"
    ):
        return JsonResponse({"error": "POST required"}, status=400)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, Exception):
        return JsonResponse({"error": "invalid JSON"}, status=400)

    url = data.get("url", "")
    method = data.get("method")
    success = data.get("success", False)
    needs_akamai_bypass = data.get("needs_akamai_bypass", False)

    if not url or not method:
        return JsonResponse({"error": "url and method required"}, status=400)

    domain = urlparse(url).hostname or urlparse(url).netloc
    if not domain:
        return JsonResponse({"error": "invalid url"}, status=400)

    from scraper.models import ProbeCache

    if not success:
        return JsonResponse({"error": "can only cache successful probes"})

    entry, _ = ProbeCache.objects.update_or_create(
        domain=domain,
        defaults={
            "method": method,
            "needs_akamai_bypass": needs_akamai_bypass,
        },
    )
    logger.info(
        "Probe tester: updated cache %s → method=%s (id=%d)", domain, method, entry.id
    )
    return JsonResponse({"domain": domain, "method": method, "cache_id": entry.id})


@login_required
def probe_tester_cached_method(request):
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "AJAX required"}, status=400)

    domain = request.GET.get("domain", "").strip()
    if not domain:
        return JsonResponse({"method": None})

    from scraper.models import ProbeCache

    entry = ProbeCache.objects.filter(domain=domain).order_by("-cached_at").first()
    if entry:
        return JsonResponse(
            {
                "method": entry.method,
                "needs_akamai_bypass": entry.needs_akamai_bypass,
                # [wave-55 H1] parity with /probe-cache/'s Captcha column: a
                # poison row must be visible on this surface too.
                "captcha_detected": entry.captcha_detected,
            }
        )
    return JsonResponse({"method": None})


# ═══════════════════════════════════════════════════════════════════════════
# Site Management Views
# ═══════════════════════════════════════════════════════════════════════════


@login_required
def site_list(request):
    # [wave-27 W27-3] Archived sites leave the default list; ?archived=1
    # shows everything (archived rows carry a badge) so there is always a
    # way back.
    show_archived = request.GET.get("archived") == "1"
    if show_archived:
        sites = Site.objects.all()
    else:
        sites = Site.objects.filter(archived_at__isnull=True)
    return render(
        request,
        "scraper/site_list.html",
        {"sites": sites, "show_archived": show_archived},
    )


@login_required
def site_archive(request, site_id):
    """Archive (soft-remove) a Site. Login is enough — archive is reversible."""
    site = get_object_or_404(Site, pk=site_id)
    if request.method == "POST":
        site.archived_at = timezone.now()
        site.save(update_fields=["archived_at", "updated_at"])
    return redirect("site_detail", site_id=site.id)


@login_required
def site_unarchive(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if request.method == "POST":
        site.archived_at = None
        site.save(update_fields=["archived_at", "updated_at"])
    return redirect("site_detail", site_id=site.id)


@login_required
def site_add(request):
    if request.method == "POST":
        form = SiteForm(request.POST, request.FILES)
        if form.is_valid():
            site = form.save()
            return redirect("site_detail", site_id=site.id)
    else:
        form = SiteForm()
    return render(request, "scraper/site_form.html", {"form": form, "site": Site()})


@login_required
def site_edit(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if request.method == "POST":
        form = SiteForm(request.POST, request.FILES, instance=site)
        if form.is_valid():
            form.save()
            return redirect("site_detail", site_id=site.id)
    else:
        form = SiteForm(instance=site)
    return render(request, "scraper/site_form.html", {"form": form, "site": site})


@login_required
def site_detail(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    jobs = _user_jobs(request).filter(url__iexact=site.url)
    scraper_code = ""
    if site.default_scraper_path:
        scraper_code = _fm_read_text(site.default_scraper_path) or ""

    output_files = []
    scraper_archives = []
    if site.slug:
        for k in sorted(_fm_list(f"scrapers/{site.slug}/"), reverse=True):
            name = k.split("/")[-1]
            if name.startswith("output_") and name.endswith(".json"):
                output_files.append({"name": name, "size": 0})
            elif name.startswith("scraper-") and name.endswith(".py"):
                scraper_archives.append({"name": name, "size": 0})

    return render(
        request,
        "scraper/site_detail.html",
        {
            "site": site,
            "jobs": jobs,
            "scraper_code": scraper_code,
            "output_files": output_files,
            "scraper_archives": scraper_archives,
        },
    )


@login_required
def site_scrape(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if request.method != "POST":
        return redirect("site_detail", site_id=site.id)

    # [wave-27 W27-3] Archived sites don't dispatch; the detail page's
    # archived banner offers the one-click Unarchive.
    if site.is_archived:
        return redirect("site_detail", site_id=site.id)

    rescrape = request.POST.get("rescrape") == "on"
    full_extraction = request.POST.get("full_extraction") == "on"

    existing = ScrapeJob.objects.filter(
        url=site.url, status__in=[ScrapeJob.STATUS_PENDING, ScrapeJob.STATUS_RUNNING],
        user=request.user,
    ).first()
    if existing:
        return redirect("job_detail", job_id=existing.id)

    # [wave-40 T5] same repair+gate as intake: url_list (the model default
    # here) with no URL list anywhere dies ~4s into setup_workspace. Seed a
    # PDP-shaped sample URL (repair), refuse the genuinely-empty case (422).
    # [wave-40 T5 r1] the seed only fires when nothing else holds a list, and
    # its write is no-shrinkage (same rule as intake).
    from src.intake_coerce import coerce_pdp_intake

    _fm_has_file = _fm_file_exists_failopen(site.slug or "")
    _seed = ""
    if (not site.input_urls
            and _fm_has_file is not True
            and coerce_pdp_intake(site.sample_url or site.url, "listing")[0] == "pdp"):
        _seed = coerced_seed_url(
            site.sample_url or site.url, "url_list",
            "\n".join(site.input_urls or []),
        )
    _reason = missing_url_list_reason(
        "url_list",
        "",
        bool(site.input_urls),
        _fm_has_file,
        _seed,
    )
    if _reason:
        return JsonResponse({"error": _reason, "missing_url_list": True}, status=422)

    job = ScrapeJob.objects.create(
        url=site.url,
        product_url=site.sample_url,
        currency=site.currency,
        full_extraction=full_extraction,
        user=request.user,
    )

    if site.input_urls and site.slug:
        import src.artifacts as artifacts
        artifacts.write_json(
            artifacts.scrapers_key(site.slug, "input_urls.json"),
            {"urls": site.input_urls},
        )
    elif _seed and site.slug:
        import src.artifacts as artifacts

        _write_input_urls_no_shrink(
            artifacts.scrapers_key(site.slug, "input_urls.json"), [_seed]
        )

    from .tasks import dispatch_scrape_job

    # [wave-15 1.0] keystone: stamp BEFORE publish (see dispatch_scrape_job).
    dispatch_scrape_job(job.id, rescrape=rescrape)
    return redirect("job_detail", job_id=job.id)


@login_required
def site_rerun(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if request.method != "POST":
        return redirect("site_detail", site_id=site.id)

    # [wave-27 W27-3] Archived sites don't re-execute their scraper.
    if site.is_archived:
        return redirect("site_detail", site_id=site.id)

    if not site.has_scraper or not site.default_scraper_path:
        return redirect("site_detail", site_id=site.id)

    # [wave-80] The execution core (browser-service POST / local subprocess
    # staging, output gating, FM publish) is the SHARED primitive now — the
    # lane-2 re-extract executor runs the very same code path, so the two
    # can never drift.
    from .scraper_exec import run_existing_scraper

    _gate_notes: list[str] = []
    _payload, product_count, _error = run_existing_scraper(
        site, scraper_key=site.default_scraper_path, gate_notes_sink=_gate_notes
    )
    if _error:
        logger.error("site_rerun: execution failed: %s", _error)
        product_count = 0
    if _gate_notes:
        # [wave-55 GAP-B] the operator surface the site page renders.
        from django.contrib import messages

        messages.warning(request, "Re-run gates: " + " | ".join(_gate_notes))

    site.last_scraped_at = timezone.now()
    site.product_count = product_count
    site.save(update_fields=["last_scraped_at", "product_count"])

    return redirect("site_detail", site_id=site.id)

def site_scraper_code(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if not site.default_scraper_path:
        raise Http404("Scraper code not found")
    import src.artifacts as artifacts
    try:
        data = artifacts.read(site.default_scraper_path)
    except FileNotFoundError:
        raise Http404("Scraper code not found")
    resp = HttpResponse(data, content_type="text/x-python")
    resp["Content-Disposition"] = f'attachment; filename="{site.slug}_scraper.py"'
    return resp


@login_required
def site_scraper_archive_view(request, site_id, filename):
    site = get_object_or_404(Site, pk=site_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".py"):
        raise Http404("Only Python files can be viewed")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    key = f"scrapers/{site.slug}/{safe_name}"
    code = _fm_read_text(key)
    if code is None:
        raise Http404("File not found")
    download_url = reverse(
        "site_scraper_archive_download",
        kwargs={"site_id": site.id, "filename": safe_name},
    )
    return render(
        request,
        "scraper/scraper_archive_view.html",
        {
            "site": site,
            "filename": safe_name,
            "code": code,
            "download_url": download_url,
        },
    )


@login_required
def site_scraper_archive_download(request, site_id, filename):
    site = get_object_or_404(Site, pk=site_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".py"):
        raise Http404("Only Python files can be downloaded")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    key = f"scrapers/{site.slug}/{safe_name}"
    import src.artifacts as artifacts
    try:
        data = artifacts.read(key)
    except FileNotFoundError:
        raise Http404("File not found")
    resp = HttpResponse(data, content_type="text/x-python")
    resp["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return resp


@login_required
def site_delete(request, site_id):
    """Hard delete, superuser-only + explicit confirm (wave-27 W27-2).

    The Site row is the only thing deleted: ScrapeJob has no Site FK (the
    audit trail survives) and File-Master artifacts under scrapers/<slug>/
    are intentionally left in place — artifacts are never auto-destroyed.
    """
    site = get_object_or_404(Site, pk=site_id)
    if request.method == "POST":
        if not request.user.is_superuser:
            return HttpResponseForbidden("Superuser required to delete a site")
        if (request.POST.get("confirm") or "") != site.slug:
            return redirect("site_detail", site_id=site.id)
        site.delete()
        return redirect("site_list")
    return redirect("site_detail", site_id=site.id)


@login_required
def site_output_view(request, site_id, filename):
    site = get_object_or_404(Site, pk=site_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".json"):
        raise Http404("Only JSON files can be viewed")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    key = f"scrapers/{site.slug}/{safe_name}"
    data = _fm_read_json(key)
    if data is None:
        raise Http404("File not found")
    try:
        pretty = json.dumps(data, indent=2, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        raise Http404("Could not read file")

    from src.content_types import count_items_in_output

    _item_count = count_items_in_output(data)
    download_url = reverse(
        "site_output_download", kwargs={"site_id": site.id, "filename": safe_name}
    )
    return render(
        request,
        "scraper/output_view.html",
        {
            "site": site,
            "filename": safe_name,
            "json_content": pretty,
            "product_count": _item_count,
            "item_count": _item_count,
            "item_label": "item",
            "download_url": download_url,
        },
    )


@login_required
def site_output_download(request, site_id, filename):
    site = get_object_or_404(Site, pk=site_id)
    safe_name = os.path.basename(filename)
    if not safe_name.endswith(".json"):
        raise Http404("Only JSON files can be downloaded")
    if "/" in safe_name or "\\" in safe_name:
        raise Http404("Invalid filename")
    key = f"scrapers/{site.slug}/{safe_name}"
    import src.artifacts as artifacts
    try:
        data = artifacts.read(key)
    except FileNotFoundError:
        raise Http404("File not found")
    resp = HttpResponse(data, content_type="application/json")
    resp["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return resp


@login_required
def site_sync_urls(request, site_id):
    site = get_object_or_404(Site, pk=site_id)
    if request.method != "POST":
        return redirect("site_detail", site_id=site.id)
    urls = site.input_urls or []
    if not urls:
        return redirect("site_detail", site_id=site.id)
    import src.artifacts as artifacts
    _key = artifacts.scrapers_key(site.slug, "input_urls.json")
    artifacts.write_json(_key, {"urls": urls})
    logger.info("Synced %d URLs to %s", len(urls), _key)
    return redirect("site_detail", site_id=site.id)


@login_required
def schedule_next(request):
    if request.method != "POST":
        return redirect("home")

    from .tasks import _do_schedule_next_site

    result = _do_schedule_next_site()

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse(result)

    if result.get("action") == "queued":
        return redirect("job_detail", job_id=result["job_id"])

    return redirect("home")


# ═══════════════════════════════════════════════════════════════════════════
# Agent Playground
# ═══════════════════════════════════════════════════════════════════════════

_DEFAULT_PROMPTS: dict[str, str] = {
    "site_analyzer": "Analyze the site structure of {url}. Detect the platform, scraping mechanism, anti-bot protection, and product discovery method. Write your findings to workspace/{slug}/site_analysis.json.",
    "nav_skill_review": "Read workspace/{slug}/navigation_findings.json, compare against existing skills, and apply any new reusable navigation patterns. Write your report to workspace/{slug}/nav_learning_report.json.",
    "product_analyzer": "Analyze the product page structure at {url}. Map all extractable fields with exact CSS selectors, JSON-LD paths, and meta tag fallbacks. Write to workspace/{slug}/product_analysis.json.",
}


def _default_prompt(agent_name: str, url: str = "", slug: str = "") -> str:
    template = _DEFAULT_PROMPTS.get(agent_name, "Run the {agent_name} agent on {url}.")
    return template.format(
        url=url or "https://example.com",
        slug=slug or "test-site",
        agent_name=agent_name,
    )


@login_required
def agent_playground(request):
    """Agent Playground — test individual agents in isolation."""
    from .models import AgentPlayground

    if (
        request.method == "POST"
        and request.headers.get("x-requested-with") == "XMLHttpRequest"
    ):
        agent_name = request.POST.get("agent_name", "").strip()
        prompt = request.POST.get("prompt", "").strip()
        url = request.POST.get("url", "").strip()
        search_criteria = request.POST.get("search_criteria", "").strip()

        if not agent_name or not prompt:
            return JsonResponse({"error": "agent_name and prompt required"}, status=400)

        # [wave-68-bonus] Playable allowlist, not model choices: create()
        # skips full_clean, so choices= alone never gated rows, and the two
        # dead names shipped in choices for months while KeyErroring every
        # run (browser_traverse was even the default option). Fail friendly
        # here AND in run_agent_task (defense in depth for API-created rows).
        playable = AgentPlayground.playable_agents()
        if agent_name not in playable:
            return JsonResponse(
                {
                    "error": (
                        f"'{agent_name}' is not a playground-playable agent "
                        f"(playable: {', '.join(playable)}). Deterministic "
                        "and MCP-browser pipeline agents cannot run in "
                        "isolation here."
                    )
                },
                status=400,
            )

        from .tasks import _generate_slug

        slug = _generate_slug(url) if url else "playground"
        pg = AgentPlayground.objects.create(
            agent_name=agent_name,
            prompt=prompt,
            url=url,
            search_criteria=search_criteria,
            site_slug=slug,
        )

        from .tasks import run_agent_task

        task = run_agent_task.delay(pg.id)
        pg.celery_task_id = task.id
        pg.save(update_fields=["celery_task_id"])

        return JsonResponse({"playground_id": pg.id, "status": pg.status})

    recent_runs = AgentPlayground.objects.all()[:10]
    return render(
        request,
        "scraper/agent_playground.html",
        {
            "recent_runs": recent_runs,
            "default_prompts": json.dumps(_DEFAULT_PROMPTS),
        },
    )


@login_required
def agent_playground_detail(request, playground_id):
    """View results of a specific playground run."""
    from .models import AgentPlayground

    pg = get_object_or_404(AgentPlayground, pk=playground_id)

    # Read artifact contents
    artifacts: list[dict] = []
    for path in pg.output_artifacts or []:
        full_path = os.path.join(settings.PROJECT_ROOT, path)
        if os.path.isfile(full_path):
            try:
                with open(full_path, encoding="utf-8") as f:
                    content = f.read()
                artifacts.append(
                    {
                        "path": path,
                        "name": os.path.basename(path),
                        "content": content[:50000],
                        "size": len(content),
                    }
                )
            except Exception:
                pass

    return JsonResponse(
        {
            "id": pg.id,
            "agent_name": pg.agent_name,
            "status": pg.status,
            "url": pg.url,
            "site_slug": pg.site_slug,
            "tool_call_count": pg.tool_call_count,
            "output_summary": pg.output_summary,
            "error_message": pg.error_message,
            "artifacts": artifacts,
            "created_at": pg.created_at.isoformat() if pg.created_at else None,
            "completed_at": pg.completed_at.isoformat() if pg.completed_at else None,
        }
    )


@login_required
def agent_playground_list(request):
    """Return recent playground runs as JSON for polling."""
    from .models import AgentPlayground

    runs = AgentPlayground.objects.all()[:20]
    return JsonResponse(
        {
            "runs": [
                {
                    "id": r.id,
                    "agent_name": r.agent_name,
                    "status": r.status,
                    "url": r.url,
                    "tool_call_count": r.tool_call_count,
                    "created_at": r.created_at.isoformat() if r.created_at else "",
                    "completed_at": r.completed_at.isoformat()
                    if r.completed_at
                    else "",
                }
                for r in runs
            ]
        }
    )


def _check_db():
    t0 = time.monotonic()
    try:
        from django.db import connections

        conn = connections["default"]
        conn.ensure_connection()
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "up", "latency_ms": ms, "detail": "Connected"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}


def _check_redis():
    t0 = time.monotonic()
    try:
        import redis

        url = getattr(settings, "REDIS_URL", "redis://redis:6379/0")
        r = redis.from_url(url)
        r.ping()
        ms = int((time.monotonic() - t0) * 1000)
        db_size = r.dbsize()
        return {"status": "up", "latency_ms": ms, "detail": f"{db_size} keys"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}


def _check_celery_worker():
    t0 = time.monotonic()
    try:
        from celery import current_app

        inspect = current_app.control.inspect()
        active = inspect.active()
        if not active:
            return {"status": "down", "latency_ms": 0, "detail": "No active workers"}
        worker_count = len(active)
        total_active = sum(len(tasks) for tasks in active.values())
        ms = int((time.monotonic() - t0) * 1000)
        return {
            "status": "up" if worker_count > 0 else "down",
            "latency_ms": ms,
            "detail": f"{worker_count} worker(s), {total_active} active task(s)",
        }
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}


# [wave-55 H7] Per-entry beat staleness. The old check read only the newest
# last_run_at across enabled tasks, so one dead entry hid behind fresh
# 30s/120s/300s peers — the purge-retention entry sat silent for 19 days while
# /health/ read the beat green every day. Each ENABLED entry is now judged
# against its OWN schedule period × BEAT_STALE_GRACE_MULTIPLIER, and any stale
# enabled entry degrades the check with the task name in the detail.
BEAT_STALE_GRACE_MULTIPLIER = 3
# Sub-tick jitter (a 30s sweep firing 31s apart) must not flap the light.
BEAT_MIN_GRACE_SECONDS = 60.0
# An entry whose schedule cannot be read falls back to the legacy fixed
# threshold rather than silently reading fresh forever.
BEAT_FALLBACK_PERIOD_SECONDS = 300.0
# [wave-90] django_celery_beat's DatabaseScheduler.sync_every (180s default):
# the DB last_run_at lags the scheduler's in-memory state by up to this much,
# so the check's grace must absorb one sync period or healthy fast-period
# tasks read as stale forever. Keep in sync with CELERY_BEAT_SYNC_EVERY.
BEAT_SCHEDULER_SYNC_LAG_SECONDS = 180.0


def _beat_age_text(seconds: float) -> str:
    """Compact age for the health detail — one line per service on the board."""
    if seconds < 120:
        return f"{int(seconds)}s"
    if seconds < 7200:
        return f"{int(seconds // 60)}m"
    if seconds < 172800:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _beat_period_seconds(sched, last_run_at) -> float:
    """One period of a beat entry's schedule, in seconds.

    Interval schedules carry ``run_every`` directly. crontab/solar carry
    nothing comparable, so the period is read off two consecutive due
    points: ``remaining_estimate(x)`` is the time from the schedule's own
    clock to the next due point strictly after ``x``, so both endpoints
    measured from the same ``now`` leave ``second_due - first_due`` equal to
    one true period — 86400 for a daily cron, 900 for ``*/15``. The first
    endpoint lands microseconds before its own due point (the estimate is
    measured live), so the second ask steps past it rather than re-reading
    the same lane. (``last_run_at`` stays in the signature for the call
    contract; the period must NOT come from it — the slice left before the
    next due point read a healthy daily entry as overdue for most of its day
    and degraded the /health/ tile nightly.)
    """
    run_every = getattr(sched, "run_every", None)
    if run_every is not None:
        return max(run_every.total_seconds(), 1.0)
    now = sched.now()
    first_due = now + sched.remaining_estimate(now)
    second_due = now + sched.remaining_estimate(first_due + timedelta(seconds=1))
    return max((second_due - first_due).total_seconds(), 1.0)


def _check_celery_beat():
    t0 = time.monotonic()
    try:
        from django_celery_beat.models import PeriodicTask

        tasks = list(
            PeriodicTask.objects.filter(enabled=True)
            .select_related("interval", "crontab", "solar", "clocked")
        )
        ms = int((time.monotonic() - t0) * 1000)
        if not tasks:
            return {"status": "unknown", "latency_ms": ms, "detail": "No scheduled tasks"}

        stale: list[str] = []
        judged = 0
        freshest_age: float | None = None
        now = timezone.now()
        for task in tasks:
            # A one-off that already fired is supposed to be silent forever.
            if task.one_off or not task.last_run_at:
                continue
            judged += 1
            age = (now - task.last_run_at).total_seconds()
            freshest_age = age if freshest_age is None else min(freshest_age, age)
            try:
                period = _beat_period_seconds(task.schedule, task.last_run_at)
            except Exception:
                period = BEAT_FALLBACK_PERIOD_SECONDS
            # [wave-90] DatabaseScheduler.sync_every defaults to 180s: the DB
            # last_run_at lags the scheduler's in-memory state by up to that,
            # so a HEALTHY fast-period task can show minutes of DB staleness
            # (2026-12-06 prod: beat sent every 30s, DB said 2-3min, hourly
            # card flagged degraded forever). Grace absorbs one sync period.
            grace = (
                max(period * BEAT_STALE_GRACE_MULTIPLIER, BEAT_MIN_GRACE_SECONDS)
                + BEAT_SCHEDULER_SYNC_LAG_SECONDS
            )
            if age > grace:
                stale.append(
                    f"{task.name} (last run {_beat_age_text(age)} ago, "
                    f"period {_beat_age_text(period)})"
                )

        if stale:
            # Name the suspects — "something is stale" is a restart hunt with
            # no starting point. Three named + a count keeps the one-line
            # detail bounded no matter how many entries die together.
            named = "; ".join(stale[:3])
            if len(stale) > 3:
                named += f"; +{len(stale) - 3} more"
            detail = f"stale beat entries: {named}"
            fresh_count = judged - len(stale)
            if fresh_count > 0:
                detail += f" — {fresh_count} fresh"
            return {"status": "degraded", "latency_ms": ms, "detail": detail[:200]}
        if not judged:
            return {
                "status": "unknown",
                "latency_ms": ms,
                "detail": f"{len(tasks)} enabled entries, none has run yet",
            }
        return {
            "status": "up",
            "latency_ms": ms,
            "detail": f"{judged} enabled entries, last run {_beat_age_text(freshest_age)} ago",
        }
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}


def _browser_tester_skips_total() -> int:
    """[wave-33 E1] webapp-side tester-skip counter.

    [wave-68-bonus] Delegates to the single implementation in
    ``browser_http`` — this used to re-read the key via django.core.cache
    (per-process LocMem), so the dashboard read 0 forever while the workers
    counted into private memory. Same raw-Redis key now, so writer and
    reader finally agree.
    """
    try:
        from agents.tools.browser_http import browser_tester_skips_total

        return browser_tester_skips_total()
    except Exception:
        return 0


def _fast_health_url() -> str:
    """[wave-93.3 D2] Fast-lane /health URL for the dashboard check.

    Shared resolver lives in browser_http (one implementation, no drift):
    BROWSER_SERVICE_URL with its port swapped to the fast lane (8004).
    Import failure degrades to today's legacy URL — the dashboard check must
    never break because of a resolver problem.
    """
    try:
        from agents.tools.browser_http import _health_url

        return _health_url()
    except Exception:
        service_url = getattr(settings, "BROWSER_SERVICE_URL", "http://browser_service:8001")
        return f"{service_url}/health"


def _check_browser_service():
    t0 = time.monotonic()
    try:
        resp = httpx.get(_fast_health_url(), timeout=5)
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code in (200, 503):
            data = resp.json()
            # [wave-33 T33-2] Four body states now: ok/degraded are 200,
            # degraded_persistent/dead are 503. Derive the display state from
            # the BODY status so degraded-persistent and dead read distinctly
            # instead of collapsing into one 503 bucket.
            body_status = data.get("status", "?")
            if body_status == "ok":
                display = "up"
            elif body_status in ("degraded", "degraded_persistent"):
                display = "degraded"
            else:  # dead / unknown future state — launch capability is gone
                display = "down"
            result = {
                "status": display,
                "latency_ms": ms,
                "detail": f"{'Ready' if display == 'up' else 'Degraded'} — {body_status}",
                "components": {
                    "mcp_chrome": data.get("mcp_chrome_running"),
                    "scraper_chrome": data.get("scraper_chrome_running"),
                    "xvfb": data.get("xvfb_running"),
                    "mcp_process": data.get("mcp_process_alive"),
                    # W6: WHY is it degraded — lazy-aware scraper state, the
                    # recent /navigate outcome window, and the memory gauge.
                    "scraper_chrome_state": data.get("scraper_chrome_state"),
                    "navigate_recent": data.get("navigate_recent"),
                    "memory": data.get("gauges", {}).get("memory")
                    if isinstance(data.get("gauges"), dict)
                    else None,
                    # [wave-93.3 D2] fast lane only — the loop-heartbeat
                    # verdict ("ok" | "degraded" | "dead" | "handler_error")
                    # so the dashboard can tell a dead loop from sick pools.
                    "loop_status": data.get("loop_status"),
                },
                "cdp": {
                    "mcp_port": data.get("mcp_cdp_port"),
                    "scraper_port": data.get("scraper_cdp_port"),
                    "mcp_latency_ms": data.get("mcp_cdp_latency_ms"),
                    "scraper_latency_ms": data.get("scraper_cdp_latency_ms"),
                    "mcp_cdp_alive": data.get("mcp_cdp_alive"),
                    "scraper_cdp_alive": data.get("scraper_cdp_alive"),
                },
                "proxy": {
                    "datacenter": data.get("proxy_datacenter"),
                    "residential": data.get("proxy_residential"),
                },
                "uptime_seconds": data.get("uptime_seconds"),
                # [wave-33 E1] skips counted WEBAPP-side (the pre-flight park
                # fires here, not in browser-service) — live count from cache.
                "tester_skips_total": _browser_tester_skips_total(),
            }
            return result
        return {"status": "down", "latency_ms": ms, "detail": f"HTTP {resp.status_code}"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}



def _check_file_master():
    """FM health — critical since skills + artifacts live there (plan §observability)."""
    t0 = time.monotonic()
    try:
        import src.artifacts as artifacts

        base = artifacts._base().rstrip("/")
        resp = httpx.get(f"{base}/health", timeout=5)
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            return {"status": "up", "latency_ms": ms, "detail": "Ready"}
        return {"status": "degraded", "latency_ms": ms,
                "detail": f"HTTP {resp.status_code}"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:80]}


def _check_mcp_service():
    """MCP service (FastMCP partner-API server) health — [W6] the dashboard row.

    The service answers GET /health with 200 for BOTH ``ok`` and ``degraded``
    (a django outage must not restart-loop its container), so the row's state
    comes from the BODY: ok → up; degraded → the dashboard's warning state
    (the MCP server is alive but its seam to this app is not); anything else
    (unknown body state, non-200, connection failure) → down. Same shape as
    the other service checks ({status, latency_ms, detail})."""
    t0 = time.monotonic()
    try:
        service_url = getattr(settings, "MCP_SERVICE_URL", "http://mcp_service:8003")
        resp = httpx.get(f"{service_url}/health", timeout=5)
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json()
            body_status = data.get("status", "?")
            if body_status == "ok":
                return {"status": "up", "latency_ms": ms, "detail": "Ready"}
            if body_status == "degraded":
                return {"status": "degraded", "latency_ms": ms,
                        "detail": "Degraded — upstream seam unreachable"}
            return {"status": "down", "latency_ms": ms,
                    "detail": f"unexpected body status: {str(body_status)[:80]}"}
        return {"status": "down", "latency_ms": ms, "detail": f"HTTP {resp.status_code}"}
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"status": "down", "latency_ms": ms, "detail": str(exc)[:200]}


# [wave-15 1.3] /health queue gauges. The stranded-PENDING floor itself is
# tasks.PENDING_CLAIM_MINUTES (single source of truth — the same signature the
# redispatch sweep recovers; the floor exists because the same-site serializer
# legitimately parks PENDING rows for hours).
# Event-queue depth that means callbacks aren't draining (events pool wedged).
QUEUE_BACKLOG_THRESHOLD = 10
# A RUNNING row with no SessionLog activity of ANY kind for this long (even
# heartbeats/probes) is silent — normally the watchdog's territory; here it is
# just a visible gauge, not a verdict.
QUEUE_RUNNING_SILENCE_MINUTES = 90


def _check_queue() -> dict:
    """Queue-honesty gauges for /health (wave-15 1.3).

    Complements the per-service checks with the queue's actual state: broker
    depths, oldest queued row, and the two failure signatures that motivated
    wave-15 — stranded PENDING (never dispatched) and silent RUNNING.
    Returns status "up" unless an alert fires ("warn" keeps the dashboard
    green-vs-amber distinction; nothing here is hard-down by itself).
    """
    from django.core.cache import cache

    from scraper.models import SessionLog
    from scraper.tasks import PENDING_CLAIM_MINUTES  # single source of truth

    out: dict = {"status": "up", "latency_ms": 0, "alerts": [], "gauges": {}}
    t0 = time.monotonic()
    alerts: list = []
    try:
        import redis as redis_lib

        r = redis_lib.from_url(getattr(settings, "REDIS_URL", "redis://redis:6379/0"))
        pending_len = int(r.llen("celery") or 0)
        events_len = int(r.llen("events") or 0)
        # Kombu's unacked index: messages delivered to a worker but not yet
        # acked. Inert under acks_late=False (wave-16 enablement) — collected
        # so the baseline exists before that flip.
        unacked = int(r.zcard("unacked_index") or 0)
        out["gauges"].update(
            celery_queue_depth=pending_len,
            events_queue_depth=events_len,
            unacked_index=unacked,
        )
        if events_len > QUEUE_BACKLOG_THRESHOLD:
            alerts.append(f"events queue backlog: {events_len} > {QUEUE_BACKLOG_THRESHOLD}")

        now = timezone.now()
        oldest_pending = (
            ScrapeJob.objects.filter(status=ScrapeJob.STATUS_PENDING)
            .order_by("created_at")
            .first()
        )
        if oldest_pending is not None:
            age_s = int((now - oldest_pending.created_at).total_seconds())
            out["gauges"]["oldest_pending_age_s"] = age_s
            out["gauges"]["oldest_pending_job"] = oldest_pending.id
            # Stranded = never dispatched (keystone signature) AND past the
            # claim floor. A PENDING row WITH an id is queued normally.
            stranded = (
                ScrapeJob.objects.filter(
                    status=ScrapeJob.STATUS_PENDING, celery_task_id=""
                )
                .order_by("created_at")
                .first()
            )
            if stranded is not None:
                strand_s = int((now - stranded.created_at).total_seconds())
                out["gauges"]["oldest_undispatched_age_s"] = strand_s
                out["gauges"]["oldest_undispatched_job"] = stranded.id
                if strand_s > PENDING_CLAIM_MINUTES * 60:
                    alerts.append(
                        f"job {stranded.id} stranded PENDING undispatched "
                        f"{strand_s // 60} min (sweep signature)"
                    )

        oldest_running = (
            ScrapeJob.objects.filter(status=ScrapeJob.STATUS_RUNNING)
            .order_by("created_at")
            .first()
        )
        if oldest_running is not None:
            last_log = (
                SessionLog.objects.filter(job=oldest_running)
                .order_by("-created_at")
                .values_list("created_at", flat=True)
                .first()
            )
            # Oldest row only (per-row silence would be an N+1); anchor on the
            # last session log, falling back the way the watchdog does.
            anchor = last_log or oldest_running.started_at or oldest_running.created_at
            silent_s = int((now - anchor).total_seconds())
            out["gauges"]["oldest_running_job"] = oldest_running.id
            out["gauges"]["oldest_running_silent_s"] = silent_s
            if silent_s > QUEUE_RUNNING_SILENCE_MINUTES * 60:
                alerts.append(
                    f"job {oldest_running.id} RUNNING silent {silent_s // 60} min"
                )

        # Unacked that persists across two consecutive polls means messages
        # stuck mid-delivery, not an in-flight task (cache TTL = poll cadence).
        if unacked:
            prev = cache.get("health:unacked_seen")
            if prev:
                alerts.append(f"unacked_index stuck at {unacked} across polls")
            cache.set("health:unacked_seen", unacked, timeout=310)

        out["status"] = "warn" if alerts else "up"
        out["alerts"] = alerts
        out["detail"] = "; ".join(alerts) if alerts else "queue draining"
    except Exception as exc:
        out["status"] = "down"
        out["detail"] = str(exc)[:200]
    finally:
        out["latency_ms"] = int((time.monotonic() - t0) * 1000)
    return out


def _check_maintenance_lock():
    """[wave-24 W24-8] Lock state + last flip on the health dashboard — the
    2026-09-07 lock sat enabled for 34 minutes with no way to see it here."""
    from .models import MaintenanceLock, MaintenanceLockEvent

    row = MaintenanceLock.load()
    last = MaintenanceLockEvent.objects.order_by("-created_at", "-id").first()

    def _who(entry):
        return entry.updated_by.username if entry.updated_by_id else "unknown"

    def _when(ts):
        return timezone.localtime(ts).strftime("%Y-%m-%d %H:%M")

    if row.enabled:
        detail = f"ON — {row.reason or 'no reason'} (by {_who(row)} at {_when(row.updated_at)})"
        status = "warn"
    elif last:
        detail = (
            f"off (last: {'enable' if last.enabled else 'lift'} by {_who(last)} "
            f"at {_when(last.created_at)})"
        )
        status = "up"
    else:
        detail = "off (no recorded events)"
        status = "up"
    return {"status": status, "latency_ms": 0, "detail": detail}


def run_health_checks() -> dict:
    """[wave-89] The /api/health/ check set as a plain dict, callable outside
    the view (the hourly Teams card reuses it — never HTTP-to-self). The
    dict is built AT CALL TIME from the module-level _check_* functions so
    tests can patch individual checks (test_mcp_health_row.py precedent);
    output shape is byte-identical to the old inline health_api body."""
    checks = {
        "django": None,
        "postgres": _check_db,
        "redis": _check_redis,
        "celery_worker": _check_celery_worker,
        "celery_beat": _check_celery_beat,
        "browser_service": _check_browser_service,
        "file_master": _check_file_master,
        "mcp_service": _check_mcp_service,
        "queue": _check_queue,
        "maintenance_lock": _check_maintenance_lock,
    }
    labels = {
        "django": "Django",
        "postgres": "PostgreSQL",
        "redis": "Redis",
        "celery_worker": "Celery Worker",
        "celery_beat": "Celery Beat",
        "browser_service": "Browser Service",
        "file_master": "File Master",
        "mcp_service": "MCP Service",
        "queue": "Task Queue",
        "maintenance_lock": "Maintenance Lock",
    }
    services = {}
    for name, check_fn in checks.items():
        if check_fn:
            services[name] = check_fn()
        else:
            services[name] = {"status": "up", "latency_ms": 0, "detail": "OK"}
        services[name]["label"] = labels[name]
    return services


@login_required
def health_api(request):
    return JsonResponse(run_health_checks())


@login_required
def version_api(request):
    """[wave-22 D3] What does prod run — as a GET, not an archaeology dig.

    The deploy path (tree-sync → aimleap fork → Railway) keeps no git remote
    on this repo, and the prod images carry no .git, so answering "which
    commit is live" used to take a forensic agent. Railway injects
    RAILWAY_GIT_COMMIT_SHA (celery.py already consumes it); WAVE_TAG is set
    per deploy for human-readable archaeology.
    """
    from django.conf import settings as dj_settings

    return JsonResponse(
        {
            "git_sha": getattr(dj_settings, "RAILWAY_GIT_COMMIT_SHA", "") or "local-dev",
            "wave": getattr(dj_settings, "WAVE_TAG", "") or "",
            "branch": getattr(dj_settings, "WAVE_BRANCH", "") or "",
            "built_at": getattr(dj_settings, "WAVE_BUILT_AT", "") or "",
        }
    )


@login_required
def health_dashboard(request):
    return render(request, "scraper/health.html")


@login_required
def jobs_dashboard(request):
    """Dashboard: all scraped job listings posted in the last N days."""
    try:
        days = int(request.GET.get("days", 7))
    except (ValueError, TypeError):
        days = 7
    days = max(1, min(days, 365))

    cutoff = timezone.now().date() - timedelta(days=days)
    listings = JobListing.objects.filter(
        posted_date__gte=cutoff, scrape_job__user=request.user
    ).select_related("scrape_job", "site")

    # Optional filters
    company = request.GET.get("company", "").strip()
    if company:
        listings = listings.filter(company__icontains=company)
    location = request.GET.get("location", "").strip()
    if location:
        listings = listings.filter(location__icontains=location)
    site = request.GET.get("site", "").strip()
    if site:
        listings = listings.filter(site_slug=site)

    total = listings.count()
    unique_companies = listings.values_list("company", flat=True).exclude(company="").distinct().count()
    unique_sites = listings.values_list("site_slug", flat=True).exclude(site_slug="").distinct().count()

    # Site choices for the filter dropdown
    site_choices = (
        JobListing.objects.filter(scrape_job__user=request.user)
        .exclude(site_slug="")
        .values_list("site_slug", flat=True)
        .distinct()
        .order_by("site_slug")
    )

    context = {
        "listings": listings[:500],
        "days": days,
        "day_choices": [1, 7, 14, 30],
        "total": total,
        "unique_companies": unique_companies,
        "unique_sites": unique_sites,
        "site_choices": site_choices,
        "company_filter": company,
        "location_filter": location,
        "site_filter": site,
    }
    return render(request, "scraper/jobs_dashboard.html", context)


# ═══════════════════════════════════════════════════════════════════════════
# Intake UI (templates/scraper-intake.html wired into the framework)
#
# Three endpoints back the two-screen intake prototype:
#   intake            — renders the page (injects CSRF + URLs + known sites)
#   intake_check_site — AJAX probe → suggested fields (reuses the real probe
#                       stack so Celery/browser/proxy are all exercised; the
#                       probe auto-warms ProbeCache for the later scrape)
#   intake_create_job — AJAX job creation → JSON dashboard URLs (enqueues the
#                       full LangGraph pipeline via run_scrape_task)
# The dashboard itself reuses the existing /jobs/<id>/* endpoints verbatim.
# ═══════════════════════════════════════════════════════════════════════════


# Intake nav-method radio → canonical input_mode (see PAGE_TYPE_MAP in
# src/content_types.py). "list" = url_list, "listing" = list_page,
# "search" = search_term. The explicit input_mode wins in _build_initial_state.
_INTAKE_NAV_TO_INPUT_MODE = {
    "list": "url_list",
    "listing": "list_page",
    "search": "search_term",
    # [wave-37 W37-NEW-C] PDP-shaped intake coercion lands here: a coerced
    # job runs the pipeline's url_list single-item mode.
    "pdp": "url_list",
}


def _types_of(value) -> list[str]:
    """Normalize a JSON-LD @type value (str | list | None) to a list of str."""
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        return [value]
    return []


def _infer_fields_from_probe(probe: dict) -> tuple[list[str], str]:
    """Infer extractable fields + content type from a probe result's JSON-LD.

    Walks JSON-LD ``@type`` values (including ``@graph`` nodes) and scores them
    against the CONTENT_TYPES registry's ``jsonld_types``. Returns
    ``(field_names, content_type_name)``. Falls back to ``(["title","url"],
    "page_content")`` when nothing matches. Generic across content domains
    (products / jobs / articles / forum); no hardcoded site names.
    """
    from src.content_types import CONTENT_TYPES

    type_strings: set[str] = set()
    for block in probe.get("jsonld") or []:
        if not isinstance(block, dict):
            continue
        type_strings.update(_types_of(block.get("@type")))
        graph = block.get("@graph")
        if isinstance(graph, list):
            for node in graph:
                if isinstance(node, dict):
                    type_strings.update(_types_of(node.get("@type")))

    best_ct, best_score = "", 0
    for ct_name, cfg in CONTENT_TYPES.items():
        jl = getattr(cfg, "jsonld_types", ()) or ()
        if not jl:
            continue  # skip content types with no JSON-LD signal (e.g. serp)
        score = sum(1 for t in jl if t in type_strings)
        if score > best_score:
            best_ct, best_score = ct_name, score

    if best_ct:
        return list(CONTENT_TYPES[best_ct].core_field_names), best_ct
    return ["title", "url"], "page_content"


@login_required
def intake(request):
    """Render the intake page with known-site field hints injected."""
    known: dict[str, list] = {}
    for site in Site.objects.exclude(fields_extracted=[]):
        if site.url:
            known[site.url] = site.fields_extracted or []
    from .models import MaintenanceLock

    lock = MaintenanceLock.load()
    return render(
        request,
        "scraper/intake.html",
        {
            "known_site_fields": json.dumps(known),
            "is_superuser": request.user.is_superuser,
            "maintenance": {"enabled": lock.enabled, "reason": lock.reason},
        },
    )


@login_required
def intake_check_site(request):
    """AJAX: look up extractable fields from previously-run scrapers (no probe).

    Instead of hitting the website (which was slow + hit anti-bot), reads the
    union of fields extracted/requested across ALL runs + ALL users for this
    domain. Three DB sources:
    - Site.output_schema (the latest run's resolved schema)
    - Site.fields_extracted (accumulated actual output record keys across runs)
    - ScrapeJob.target_fields (all users' requested fields for this host)

    If no prior data → fields=[] → the JS shows "New site — add the fields".
    """
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "AJAX required"}, status=400)
    url = request.POST.get("url", "").strip()
    if not url:
        return JsonResponse({"error": "url required"}, status=400)

    from urllib.parse import urlparse as _urlparse

    from .tasks import _generate_slug

    slug = _generate_slug(url)
    host = (_urlparse(url).hostname or "").replace("www.", "")
    fields: set = set()
    content_type = ""
    platform = ""
    scraping_method = ""

    # 1. Site-level: output_schema (latest schema) + fields_extracted (accumulated union)
    site = Site.objects.filter(slug=slug).order_by("id").first()  # H14, see above
    if site:
        platform = site.platform
        scraping_method = site.scraping_method
        if site.output_schema:
            content_type = site.output_schema.get("content_type", "")
            for f in (site.output_schema.get("fields") or []):
                if isinstance(f, dict) and f.get("name"):
                    fields.add(f["name"])
        if site.fields_extracted:
            fields.update(site.fields_extracted)

    # 2. All users' target_fields for this host (shared field knowledge)
    if host:
        for tf in ScrapeJob.objects.filter(url__icontains=host).values_list(
            "target_fields", flat=True
        ):
            if tf:
                fields.update(tf)

    if fields:
        return JsonResponse(
            {
                "known_site": True,
                "fields": sorted(fields),
                "content_type": content_type,
                "platform": platform,
                "scraping_method": scraping_method,
            }
        )

    # No prior data → the JS shows "New site — add the fields you want to extract"
    return JsonResponse({"known_site": False, "fields": [], "content_type": ""})


def _parse_url_lines(text: str) -> list[str]:
    """Parse a textarea/file of URLs (one per line) into a deduped list."""
    urls: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip().strip(",").strip('"').strip("'").strip()
        if line and line.startswith(("http://", "https://")) and line not in urls:
            urls.append(line)
    return urls


def _intake_config_unchanged(url: str, input_mode: str, search_criteria: str,
                             fields_list: list[str]) -> bool:
    """[wave-55 H4] Intake half of the selective-rescrape gate: did this
    submission ask for exactly what the newest prior completed run already
    built? ``check_tracker.config_unchanged_since_prior`` owns the comparison,
    so intake and the graph's own diff can never disagree about which prior
    row is "prior". Fail-open to a full build — a broken reuse gate must cost
    pipeline time, never a job."""
    try:
        from agents.nodes.check_tracker import config_unchanged_since_prior

        return config_unchanged_since_prior(
            url, input_mode, search_criteria, fields_list
        )
    except Exception as exc:
        logger.warning("intake reuse gate errored (%s) → full build", exc)
        return False


def _intake_reuse_eligible(url, input_mode, search_criteria, fields_list,
                           page_type, site) -> tuple[bool, str]:
    """[wave-94 consent, Resolution A / ledger R19 #1] Intake eligibility =
    IDENTITY OR DRIFT. The wave-55 identity comparator
    (config_unchanged_since_prior, via _intake_config_unchanged) is the
    identity arm and SURVIVES; listing_reuse_eligible is the wave-94 drift
    arm. The arms are mutually exclusive by construction (identity ⇒ criteria
    identical ⇒ the drift exclusion refuses). The second element is the
    eligible-EVIDENCE string (SEAM v2 #9): "identical configuration" for the
    identity arm, "passing test report" | "promoted scraper" for the drift
    arm — quoted verbatim by the 409 payload. Fail-open to a full build — a
    broken reuse gate must cost pipeline time, never a job (same doctrine as
    the wave-55 wrapper).
    [R3-2 / site-complete precondition — LOAD-BEARING] today's dispatch
    formula enforces site-complete OUTSIDE the identity comparator, and the
    partner wrapper does the same — this wrapper inherits that precondition
    EXPLICITLY (the round-2 regression critic verified its absence flips
    tests/test_intake_site_dedupe.py::test_force_creates_job to a 409 and
    lets a cross-user submission consent into selective flags on an
    in_progress sibling's live workspace):"""
    if site is None or getattr(site, "status", "") != "complete":
        return (False, "site_not_complete")
    if _intake_config_unchanged(url, input_mode, search_criteria, fields_list):
        return (True, "identical configuration")
    try:
        from agents.nodes.check_tracker import listing_reuse_eligible

        return listing_reuse_eligible(
            url, input_mode, search_criteria, fields_list, page_type, site
        )
    except Exception as exc:
        logger.warning("intake reuse gate errored (%s) → full build", exc)
        return (False, "gate errored")


def _reuse_prompt_copy(evidence: str) -> dict:
    """[R19 #1] Arm-appropriate prompt copy. Identity reuse is the wave-55
    SELECTIVE path (re-test only — no baseline stamp, no fallback), so its
    wording carries NO baseline-fallback clause. Drift reuse is the stamp
    lane, so its wording discloses the fallback."""
    if evidence == "identical configuration":
        return {
            "question": (
                "This site was already scraped with the same configuration — "
                "do you want to reuse the existing scraper or build fresh?"
            ),
            "options": {
                "reuse": "Re-send with re_use_scraper_if_exists=1 — re-test "
                         "the existing scraper (selective re-run, the wave-55 "
                         "fast path)",
                "fresh": "Re-send with re_use_scraper_if_exists=0 — full "
                         "pipeline",
            },
        }
    return {
        "question": (
            "This site has already been scraped using a previous run — do you "
            "want to reuse the scraper?"
        ),
        "options": {
            "reuse": "Re-send with re_use_scraper_if_exists=1 — retest "
                     "the existing scraper against this listing (a "
                     "failed baseline falls back to a full build "
                     "within the same job)",
            "fresh": "Re-send with re_use_scraper_if_exists=0 — full "
                     "pipeline",
        },
    }


def _parse_reuse_consent(raw: str) -> bool | None:
    """Form strings only: '1' → True (reuse), '0' → False (fresh), anything
    else (absent/''/garbage) → None = no choice posted (the prompt fires)."""
    return {"1": True, "0": False}.get((raw or "").strip())


def _reuse_prior_snapshot(url: str) -> dict:
    """Display metadata for the consent prompt: the SAME 'newest prior
    completed run' selector the eligibility helper judges internally
    (check_tracker._prior_completed_job) — never a second, disagreeing
    selector. Defensive: any failure returns {} and the prompt renders
    without the prior block."""
    try:
        from agents.nodes.check_tracker import _prior_completed_job

        from src.seed_urls import first_criteria_url

        prior = _prior_completed_job(url)
        if prior is None:
            return {}
        return {
            "job_id": prior.id,
            "owner_username": getattr(prior.user, "username", "") or "",
            "item_count": prior.product_count,
            "created_at": (prior.created_at.isoformat() if prior.created_at else ""),
            "prior_listing": first_criteria_url(prior.search_criteria or "")
            or (prior.search_criteria or ""),
        }
    except Exception as exc:
        logger.warning("reuse prior snapshot unavailable (%s)", exc)
        return {}


def _fragment_seed_warning(criteria: str, url: str = "") -> tuple[list[str], str]:
    """[wave-55 M4] The '#' fragment URLs in a submission, plus the operator
    warning for them. A fragment never reaches discovery —
    ``first_criteria_url`` (src/seed_urls.py) hands the raw token on and
    nothing in webapp/ or src/ urldefrags, so job 1230's facet query was
    silently discarded before Phase 1 ran. WARN, never block — the bare path
    sometimes still resolves, and the submitted text is stored verbatim
    either way. URL tokens only: a '#' inside search keywords is content
    ("C# books"), not a fragment.

    One builder, two surfaces: intake renders the warning on the job screen
    and the partner API returns it in the 202 payload (a second copy of the
    regex is how the two surfaces would drift apart)."""
    fragment_urls = sorted({
        u for u in re.findall(r"https?://[^\s,]+", f"{criteria}\n{url}")
        if "#" in u
    })
    if not fragment_urls:
        return [], ""
    warning = (
        "Listing/search URL carries a '#' fragment — everything after it "
        "is dropped before discovery (job 1230 lost its facet this way): "
        + ", ".join(u[:80] for u in fragment_urls)
    )
    return fragment_urls, warning


def _fm_file_exists_failopen(site_slug: str) -> bool | None:
    """True/False from _fm_exists; None on any error (fail-open, T5)."""
    try:
        return _fm_exists(f"scrapers/{site_slug}/input_urls.json")
    except Exception:
        return None


def _write_input_urls_no_shrink(key: str, urls: list[str]) -> bool:
    """Write ``key`` unless that would SHRINK a production list (T5 r1).

    Same rule as models._sync_input_urls_file — the wildsecrets 50→1 /
    dollartree 5→1 / vistastaff 5→1 truncations: a 1-URL repair seed must
    never overwrite a longer scrapers/{slug}/input_urls.json. Returns True
    when written.
    """
    import src.artifacts as artifacts

    if artifacts.exists(key):
        try:
            _existing = (artifacts.read_json(key) or {}).get("urls") or []
        except Exception:
            _existing = []
        if len(_existing) >= len(urls):
            logger.warning(
                "input_urls write skipped for %s: file holds %d urls, incoming "
                "%d (refusing to shrink the production list)",
                key, len(_existing), len(urls),
            )
            return False
    artifacts.write_json(key, {"urls": urls})
    return True


def _clean_field_notes(raw) -> dict:
    """Sanitize a {field: instruction} map (W27-4) from JSON text or a dict.

    Lenient by design (UI path): non-dict / bad JSON → {}; non-string values
    dropped; values trimmed to src.schema_validation.MAX_DESCRIPTION_LEN; map
    capped at MAX_FIELD_NOTES entries. The partner API enforces the same caps
    STRICTLY (422) in scraper/api/writers.py.
    """
    from src.schema_validation import MAX_DESCRIPTION_LEN, MAX_FIELD_NOTES

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str) or not v.strip():
            continue
        out[k.strip()[:MAX_DESCRIPTION_LEN]] = v.strip()[:MAX_DESCRIPTION_LEN]
        if len(out) >= MAX_FIELD_NOTES:
            break
    return out


# [wave-77] The rerun form posts field_notes_json (intake.html:2366);
# posted chip notes WIN over the old row's dict. When schema_text is
# also posted, its extracted descriptions are the BASE and the posted
# notes merge over them — the same merge intake_create_job applies
# (views.py:3732-3740). No key → the old row's dict, byte-compat.
# [wave-93 R-N6] EXCEPT ``banned_abort``: that key is RUN-SCOPED evidence
# stamped by the trip that produced the OLD row — carrying it onto the fresh
# rerun would display the previous run's partial-harvest flag before the
# rerun has done anything, so the carry strips it.
def _restart_field_notes(request, job) -> dict:
    if "field_notes_json" not in request.POST:
        return {k: v for k, v in (job.field_notes or {}).items() if k != "banned_abort"}
    from src.schema_validation import extract_field_notes

    notes: dict = {}
    schema_text = (request.POST.get("schema_text") or "").strip()
    if schema_text:
        notes = extract_field_notes(schema_text)
    form_notes = _clean_field_notes(request.POST.get("field_notes_json"))
    if form_notes:
        notes.update(form_notes)
    return notes


@login_required
def intake_validate_schema(request):
    """AJAX: validate a user-pasted/uploaded JSON schema and return derived fields.

    Accepts a pasted JSON string (POST ``schema_text``) or an uploaded file
    (FILES ``schema_file``); file wins if both are present. Pure function of
    its inputs (no DB writes) so the front-end can call it on every edit.

    Returns 200 with ``{valid, issues, derived_fields, detected_content_type}``
    even when the schema is invalid (mirrors ``intake_check_site``'s
    200-with-``known_site:false`` convention) — only transport/auth failures 4xx.
    """
    if request.method != "POST" or request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "POST + AJAX required"}, status=400)

    raw = ""
    upload = request.FILES.get("schema_file")
    if upload is not None:
        # read() is bounded by Django's DATA_UPLOAD_MAX_MEMORY_SIZE (default 2.5MB)
        raw = upload.read().decode("utf-8", errors="replace")
    else:
        raw = request.POST.get("schema_text", "")

    result = validate_user_schema(raw)
    logger.info(
        "intake schema validation: valid=%s shape=%s fields=%d issues=%s",
        result.valid, result.shape, len(result.derived_fields),
        [i.code for i in result.issues],
    )
    return JsonResponse({
        "valid": result.valid,
        "issues": [
            {"code": i.code, "message": i.message, "severity": i.severity, "path": i.path}
            for i in result.issues
        ],
        "derived_fields": result.derived_fields,
        "detected_content_type": result.detected_content_type,
        # W27-4: normalized fields incl. per-field descriptions (so the UI can
        # show which fields carry instructions before the job is created).
        "fields": (result.normalized or {}).get("fields", []),
    })


@login_required
def intake_discover_fields(request):
    """AJAX: browse the actual website + discover all extractable fields via LLM.

    Thin UI envelope over ``scraper.api.discovery.probe_and_discover`` — the
    same core POST /api/v1/discover-fields serves (wave-41): browser_service
    ``/navigate`` (cloak) → one-shot LLM with a deterministic JSON-LD fallback.
    Best-effort: every failure is a 200 with a user-friendly message. The
    modal shows ``error`` verbatim when truthy, else ``message`` — so
    infrastructure failures ride ``error`` as a sentence while a blocked
    page keeps the old ``error: ""`` + message contract.
    """
    if request.method != "POST" or request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "POST + AJAX required"}, status=400)

    url = request.POST.get("url", "").strip()
    if not url:
        return JsonResponse({"error": "url required"}, status=400)
    from urllib.parse import urlparse as _up
    _p = _up(url)
    if _p.scheme not in ("http", "https") or not _p.netloc:
        return JsonResponse({"error": "absolute http(s) URL required"}, status=400)
    if not _p.path.strip("/"):
        return JsonResponse(
            {"error": "Paste a sample item page (e.g. one product/job/article), not the site homepage."},
            status=400,
        )

    from .api import errors as api_errors
    from .api.discovery import probe_and_discover

    try:
        result = probe_and_discover(url)
    except api_errors.ApiError as exc:
        logger.info("intake discover_fields: %s → %s", url[:120], exc.code)
        if exc.code == "site_blocked":
            # Old intake contract: a blocked page is not an "error" — the
            # modal shows it via the message path and offers manual fields.
            return JsonResponse({"fields": [], "json_schema": None, "source": "browser",
                                  "error": "",
                                  "message": f"{exc.message} Add fields manually, or try another URL."})
        return JsonResponse({"fields": [], "json_schema": None, "source": "browser",
                              "error": f"{exc.message} Add fields manually, or try another URL.",
                              "message": ""})
    except Exception as exc:
        logger.warning("intake discover_fields failed for %s: %s", url[:120], exc)
        return JsonResponse({"fields": [], "json_schema": None, "source": "llm",
                              "error": "discovery_failed",
                              "message": f"Couldn't analyze the page: {str(exc)[:160]}"})

    if not result["fields"]:
        return JsonResponse({"fields": [], "json_schema": None, "source": result["source"],
                              "error": "",
                              "message": "No extractable fields found automatically. Add them manually."})

    logger.info("intake discover_fields: %s → %d fields (source=%s, ct=%s)",
                url[:60], len(result["fields"]), result["source"], result.get("content_type", ""))
    return JsonResponse({
        "fields": result["fields"],
        "json_schema": result["json_schema"],
        "source": result["source"],
        "content_type": result.get("content_type", ""),
        "error": "",
        "message": "",
    })


@login_required
def intake_create_job(request):
    """AJAX: create a ScrapeJob + enqueue the full pipeline.

    Returns JSON with the dashboard URLs the intake page needs (SSE, API,
    tool-calls, downloads, cancel). The actual scraping runs through the
    existing 25-node LangGraph pipeline via ``run_scrape_task`` — no new
    pipeline code.
    """
    if request.method != "POST" or request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "POST + AJAX required"}, status=400)

    url = request.POST.get("url", "").strip()
    nav_method = request.POST.get("nav_method", "list").strip()
    content_type = request.POST.get("content_type", "").strip()
    target_fields = request.POST.get("target_fields", "").strip()
    scope = request.POST.get("scope", "all").strip()
    scope_value = request.POST.get("scope_value", "").strip()
    notes = request.POST.get("notes", "").strip()

    if not url:
        return JsonResponse({"error": "url required"}, status=400)

    # [wave-37 W37-NEW-C] PDP-shaped listing/search submissions coerce to PDP
    # mode at intake (prod 626-class: 7 jobs mined a PDP's recommendation
    # carousels as a "listing" and died on the cross-domain guard). Rebind
    # nav_method so EVERY downstream branch — search_criteria selection, the
    # wave-32 B3 host gate, the mode map — follows the coerced mode.
    from src.intake_coerce import coerce_pdp_intake, looks_like_search_seed

    # [wave-65 F4] Coercion is for the BARE-PDP shape (626-class). When the
    # submission supplies listing/search seeds, a PDP-shaped main URL is just
    # the example page (the form invites that) — coercing would flip the mode
    # BEFORE the branches below ever read the seeds, silently discarding them
    # (prod 1417: /b/ catalog in the listing box, Lismore PDP example in the
    # main field → 1-row PDP scrape).
    if (request.POST.get("listing_urls", "").strip()
            or request.POST.get("search_url", "").strip()
            or request.POST.get("search_keywords", "").strip()):
        _coerce_note = ""
    else:
        nav_method, _coerce_note = coerce_pdp_intake(url, nav_method)
    if _coerce_note:
        notes = f"{notes} | {_coerce_note}".strip(" |")
        logger.info("intake_create_job: %s", _coerce_note)

    input_mode = _INTAKE_NAV_TO_INPUT_MODE.get(nav_method, "url_list")
    page_type = content_type or "product"

    # nav-specific discovery data → search_criteria (agents read it).
    search_criteria = ""
    search_url = ""
    if nav_method == "listing":
        search_criteria = request.POST.get("listing_urls", "").strip()
    elif nav_method == "search":
        search_criteria = request.POST.get("search_keywords", "").strip()
        search_url = request.POST.get("search_url", "").strip()

    # [wave-50 T6b] A termless search is a false-success machine: the graph
    # runs, discovery walks the UNFILTERED catalog, and execution ships
    # catalog-order rows as COMPLETED (job 492: query='' walked a 228-item
    # index). The Partner API has refused this shape since wave-27
    # (api/writers.py: search_term without search_criteria → 422); the UI
    # intake is the asymmetry. A URL-shaped search (search_url alone) stays
    # legal — the deep-link re-run path posts it.
    if nav_method == "search" and not search_criteria and not search_url:
        return JsonResponse(
            {
                "error": (
                    "Search mode requires search keywords (or a search URL) — "
                    "a termless search would scrape the unfiltered catalog."
                ),
                "missing_search_keywords": True,
            },
            status=422,
        )

    # [wave-32 B3] Host gate — decline exactly what F17 would drop. 587:
    # intake accepted a loveamika.com listing on a marimekko.com job; F17
    # silently dropped every cross-host seed at runtime and discovery
    # starved (2h22m to a writer wall). Comparator is the pipeline's own
    # registrable-domain rule — subdomains + www are the SAME domain. No
    # force escape: the pipeline would drop these anyway.
    if nav_method in ("listing", "search"):
        from src.registrable import registrable_of

        job_reg = registrable_of(url)
        if job_reg:
            _candidates = re.findall(
                r"https?://[^\s,]+", f"{search_criteria}\n{search_url}"
            )
            _offending = sorted({
                u for u in _candidates
                if registrable_of(u) and registrable_of(u) != job_reg
            })
            if _offending:
                return JsonResponse(
                    {
                        "error": (
                            f"Listing/search URLs must be on {job_reg} — "
                            f"cross-host URLs would be silently dropped by "
                            f"the pipeline: "
                            f"{', '.join(u[:80] for u in _offending)}"
                        ),
                        "host_mismatch": {
                            "job_host": job_reg,
                            "offending_urls": _offending,
                        },
                    },
                    status=422,
                )

    # [wave-55 M4] A '#' fragment in a listing/search URL never reaches
    # discovery — see _fragment_seed_warning for the rule. The warning rides
    # the response (rendered on the job screen) and the row notes (the
    # post-hoc surface, same channel as the W37-NEW-C coercion note).
    _fragment_urls, _fragment_warning = _fragment_seed_warning(
        search_criteria, search_url
    )
    if _fragment_warning:
        notes = f"{notes} | [FRAGMENT-DROPPED] {_fragment_warning}".strip(" |")
        logger.info("intake_create_job: %s", _fragment_warning)
    # [wave-65 F1] one merged submit-time warning: coercion note + fragment
    # notice, joined once (a second "warning" spread in the response would
    # silently clobber this one). Coercion rebinds nav_method BEFORE the
    # listing/search branches read listing_urls/search_url, so the arms are
    # disjoint in practice — the join is defensive.
    _submit_warning = "; ".join(
        w for w in (_coerce_note, _fragment_warning) if w
    )

    existing = ScrapeJob.objects.filter(
        url=url, status__in=[ScrapeJob.STATUS_PENDING, ScrapeJob.STATUS_RUNNING],
        user=request.user,
    ).first()
    if existing:
        return JsonResponse(
            {
                "error": f"A job for this URL is already running (Job #{existing.id})",
                "job_id": existing.id,
                # W31: scope lets the UI tell the two duplicate gates apart.
                "duplicate": True,
                "scope": "url",
            },
            status=409,
        )

    # W31 tier-2: site-level duplicate gate — TEAM-WIDE (any teammate's
    # completed job on this host triggers the modal; product decision
    # 2026-09-14). Failed/parked attempts never gate. Archived sites are
    # exempt (archive = deliberate allow-re-scrape). `force=1` is the modal's
    # explicit click-through; it never bypasses the live-job 409 above.
    if request.POST.get("force") != "1":
        from .dedupe import site_processing_history

        hist = site_processing_history(url)
        if hist["processed"] and not hist["site_archived"]:
            rows = [
                dict(j, is_own=(j["owner_username"] == getattr(request.user, "username", None)))
                for j in hist["prior_jobs"]
            ]
            msg = f"{hist['host']} has already been scraped"
            if rows:
                msg += (
                    f" (Job #{rows[0]['job_id']}"
                    + (f", {rows[0]['item_count']} items" if rows[0]["item_count"] else "")
                    + f", {rows[0]['created_at'][:10]})"
                )
            return JsonResponse(
                {
                    "error": msg + ". Build anyway to scrape it again.",
                    "duplicate": True,
                    "scope": "site",
                    "host": hist["host"],
                    "site_slug": hist["site_slug"],
                    "has_scraper": hist["has_scraper"],
                    "attempt_count": hist["attempt_count"],
                    "prior_jobs": rows,
                },
                status=409,
            )

    fields_list = (
        [f.strip() for f in target_fields.split(",") if f.strip()]
        if target_fields
        else []
    )

    # Defensive re-validation + persistence: if a raw schema was posted, validate
    # it (gate) AND keep it so the dashboard deep-link / re-run can re-display it.
    # The derived field names (target_fields) are what the pipeline enforces; the
    # raw schema_text is advisory (re-display only).
    schema_raw = request.POST.get("schema_text", "")
    schema_upload = request.FILES.get("schema_file")
    schema_text = ""
    field_notes: dict = {}
    if schema_raw or schema_upload:
        schema_text = schema_upload.read().decode("utf-8", errors="replace") if schema_upload else schema_raw
        result = validate_user_schema(schema_text)
        if not result.valid:
            return JsonResponse(
                {"error": "Schema invalid", "issues": [i.message for i in result.errors]},
                status=422,
            )
        # W27-4: descriptions inside the schema are per-field instructions.
        from src.schema_validation import extract_field_notes

        field_notes = extract_field_notes(schema_text)

    # The intake chip ✎ notes override / extend the schema's own descriptions.
    _form_notes = _clean_field_notes(request.POST.get("field_notes_json", ""))
    if _form_notes:
        field_notes.update(_form_notes)

    # [wave-40 T5] repair-on-coercion: a PDP coerced to url_list IS a 1-item
    # list — seed it (prod 758 proves the flow works). Gate only the empty case.
    # [wave-40 T5 r1] repair ONLY when nothing else already holds a list: the
    # bare-PDP resubmission of an established site is the common trajectory,
    # and a 1-URL seed over scrapers/{slug}/input_urls.json would truncate its
    # production list (see _write_input_urls_no_shrink).
    list_urls = request.POST.get("list_urls", "")
    from .tasks import _generate_slug

    site_slug = _generate_slug(url)
    site = Site.objects.filter(slug=site_slug).first()
    _fm_has_file = _fm_file_exists_failopen(site_slug)
    _seed = ""
    # The W37-NEW-C predicate above only runs for listing/search submissions;
    # probe the URL shape through the SAME predicate so a default-"list" PDP
    # submission (prod 775-814) is repaired too, while a homepage is not.
    if (input_mode == "url_list"
            and not (site and site.input_urls)
            and _fm_has_file is not True
            and coerce_pdp_intake(url, "listing")[0] == "pdp"):
        _seed = coerced_seed_url(url, input_mode, list_urls)
    if _seed:
        list_urls = _seed  # flows into the seeding branch below
    _reason = missing_url_list_reason(
        input_mode,
        list_urls,
        bool(site and site.input_urls),
        _fm_has_file,
        _seed,
    )
    if _reason:
        return JsonResponse({"error": _reason, "missing_url_list": True}, status=422)

    # [wave-65 F2] Search-lookalike guard (prod 1418: an amazon /s?rh= URL
    # shipped as an exact-list seed and burned 2.5h to an honest pc=0).
    # NARROW on purpose: only SEARCH-shaped seeds hard-fail — category and
    # collection seeds keep wave-57's warn-stamp contract (job 566 shipped
    # 913 rows behind them), and /s/<slug>/<digits> PDPs are spared by the
    # runtime classifier's item-shaped veto. User choice, never mutation:
    # exact_list_override=1 re-submits past this (dup-modal pattern).
    if nav_method == "list":
        _submitted_seeds = [u.strip() for u in list_urls.splitlines() if u.strip()]
        if (
            not request.POST.get("exact_list_override")
            and any(looks_like_search_seed(u) for u in _submitted_seeds)
        ):
            return JsonResponse(
                {
                    "error": (
                        "That looks like a search/results page, not a product "
                        "URL. Switch to 'listing page' or 'search' mode — or "
                        "keep exact-list mode if you really want this URL "
                        "extracted as one item."
                    ),
                    "listing_lookalike": True,
                },
                status=422,
            )

    # [wave-67 Q4] Parked-site dedupe: an admission-parked row on this
    # registrable host (<30min) means the wall was confirmed minutes ago —
    # a second submission would just queue another doomed job behind it.
    # 422 with the parked job id; force=1 escapes (dup-modal pattern) and
    # stamps admission_override so the runtime gate never parks this job.
    from .admission import admission_parked_dedupe

    _parked = admission_parked_dedupe(url, page_type, input_mode, scope)
    if _parked and request.POST.get("force") != "1":
        return JsonResponse(
            {
                "error": (
                    "This site is parked: the admission probe found a wall "
                    "(captcha / edge block) on every access method. It is "
                    "re-probed automatically every 15 minutes — or resubmit "
                    "with force to run anyway."
                ),
                "admission_parked": True,
                "parked_job_id": _parked["parked_job_id"],
            },
            status=422,
        )

    # [wave-94 consent] Eligibility ≠ authorization (plan_v3 C1/C2): an
    # eligible submission without an explicit choice fails LOUDLY — 409
    # reuse_prompt on the W31 idiom. eligible is the Resolution-A OR
    # (identity OR drift), so an IDENTICAL-CONFIG resubmission — the wave-55
    # fast path — prompts too, with the identity wording (no baseline-fallback
    # clause; R19 #1). This gate returns BEFORE the create below, so a
    # declined/ignored prompt leaves no orphan row (same no-row invariant as
    # the W31 gate above and the parked gate above that).
    eligible, _reuse_evidence = _intake_reuse_eligible(
        url, input_mode, search_criteria, fields_list, page_type, site
    )
    _reuse_consent = _parse_reuse_consent(
        request.POST.get("re_use_scraper_if_exists", "")
    )
    if eligible and _reuse_consent is None:
        _prior = _reuse_prior_snapshot(url)
        _copy = _reuse_prompt_copy(_reuse_evidence)
        _q = _copy["question"]
        return JsonResponse(
            {
                # additive keys on the W31 idiom; "error" is included so a
                # stale cached client (no reuse_prompt branch) still shows
                # the question instead of falling through to success handling.
                "error": _q,
                "reuse_prompt": True,
                "question": _q,
                "prior": {
                    **_prior,
                    "evidence": _reuse_evidence,
                },
                "options": _copy["options"],
                "site_slug": site_slug,
            },
            status=409,
        )

    job = ScrapeJob.objects.create(
        url=url,
        product_url=url,
        page_type=page_type,
        input_mode=input_mode,
        search_criteria=search_criteria,
        search_url=search_url,
        target_fields=fields_list,
        field_notes=field_notes,
        scope=scope,
        scope_value=scope_value,
        notes=notes,
        schema_text=schema_text,
        full_extraction=False,  # "sample" mode
        skip_approvals=True,  # intake jobs run unattended — skip approval gates
        # Opt-in only — the intake checkbox posts '1' when ticked. [dagster-opt-in]
        dagster_enabled=request.POST.get("dagster_enabled") == "1",
        # [wave-67 Q4] set only when the dedupe matched and the user forced
        # through — the runtime admission gate then skips this job.
        admission_override=bool(_parked),
        # [wave-94 consent] the tri-state rides the row for every later
        # re-dispatch (None = no choice posted).
        reuse_consent=_reuse_consent,
        user=request.user,
    )

    # For "list" mode, persist the provided item URLs so the url_list pipeline
    # finds them (_build_initial_state falls back to scrapers/{slug}/input_urls.json
    # when Site.input_urls is empty).
    # [wave-40 T5] keyed off input_mode, not the nav_method label: W37-NEW-C
    # rebinds a coerced PDP's nav_method to "pdp", so the old label check
    # skipped this write and the job ran with zero URLs (prod 775-814). The
    # T5 repair above puts the coerced URL into list_urls for exactly this.
    # [wave-57 class 1a] Honest-mode stamp: seeds that all read as
    # listing/category positions (job 566: 19 category urls run as url_list)
    # get a visible warning — the panel describes the job that runs.
    # Deliberately NOT a mode flip: the url_list lane extracts fine behind
    # listing seeds (913 item rows in 566); the semantic fix is the runtime
    # scope gate's listing-seed arm.
    _listing_seed_warning = ""
    if input_mode == "url_list":
        urls = _parse_url_lines(list_urls)
        if urls:
            try:
                from src.discovery_quality import seeds_are_listing_shaped

                if seeds_are_listing_shaped(urls):
                    _listing_seed_warning = (
                        "[LISTING-SEEDS] The submitted URLs read as "
                        "listing/category pages, not item pages — this run "
                        "will discover the catalog behind them and its rows "
                        "are judged by item shape + host, not by membership "
                        "in the submitted list (job 566 class)."
                    )
                    job.notes = (
                        (job.notes or "") + "\n" + _listing_seed_warning
                    ).strip()
                    job.save(update_fields=["notes"])
            except Exception as _lsw_exc:
                logger.debug("intake: listing-seed stamp skipped: %s", _lsw_exc)
            try:
                slug = _generate_slug(url)
                import src.artifacts as artifacts

                key = artifacts.scrapers_key(slug, "input_urls.json")
                # [wave-40 T5 r1] a repair seed goes through the no-shrinkage
                # guard; a user-pasted list is written verbatim (pre-existing).
                if _seed:
                    _write_input_urls_no_shrink(key, urls)
                else:
                    artifacts.write_json(key, {"urls": urls})
            except Exception as exc:
                logger.warning(
                    "intake: could not persist list URLs for %s: %s",
                    url[:80],
                    exc,
                )
        else:
            # [wave-55 e2e] The submission carries NO urls — this job will run
            # on stored seeds (Site.input_urls, or the production
            # input_urls.json via _build_initial_state's fallback), either of
            # which may be stale: job 564 shipped 10 rows its user never
            # submitted, COMPLETED and unremarked, because the seeds were
            # posted under the wrong field name and the file fallback silently
            # supplied September's list. The C2 scope gate cannot catch this —
            # it is fed the same file-derived seeds — so disclose the
            # substitution on the job row (job_detail.html renders notes; the
            # stamp also travels into state["user_notes"] so the pipeline
            # itself sees the provenance).
            if site and site.input_urls:
                _src = f"Site.input_urls ({len(site.input_urls)} urls)"
            else:
                _src = "the production input_urls.json file"
            job.notes = (
                (job.notes or "")
                + "\n[SEEDS-FROM-FILE] No urls were submitted with this job — "
                f"extraction will use {_src}, which may be stale. Verify the "
                "output against the rows you intended."
            ).strip()
            job.save(update_fields=["notes"])

    from .tasks import dispatch_scrape_job

    # [wave-94 consent] Authorization formula (plan_v3 C5): rescrape = eligible
    # AND consent is True — never implicit. eligible is the Resolution-A OR
    # (identity OR drift): an identical-config re-submission was prompted
    # above with the identity wording and its `=1` re-post lands HERE with
    # consent=True → rescrape=True → the graph's EXISTING config-diff arm
    # (T,T,T,False), NO reuse_listing stamp (SEAM v2 #4). Non-eligible sites
    # full-build as today. Consent rides the row for every later re-dispatch.
    # (The wave-55 site-complete + identical-config precondition this replaces
    # now lives inside _intake_reuse_eligible, evaluated once above the create;
    # ``force=1`` is still the W31 duplicate-modal click-through, not a
    # rebuild request — the Full re-run button's force_full on the re-run
    # endpoints is the only from-scratch escape, and it bypasses this gate
    # downstream.)
    rescrape = bool(eligible and job.reuse_consent is True)

    # [wave-15 1.0] keystone: stamp BEFORE publish (see dispatch_scrape_job).
    dispatch_scrape_job(job.id, rescrape=rescrape)

    return JsonResponse(
        {
            "job_id": job.id,
            # [wave-55 M4] Non-fatal — the job runs anyway; intake.html
            # renders this on the job screen, and the same text is on the
            # row (notes) for the post-hoc read.
            # [wave-65 F1] the wave-37 coercion note joins the same slot
            # (prod 1417: the user only found out about the mode flip from
            # the badge). Single spread — two "warning" spreads would
            # clobber. Arms are disjoint in practice (coercion empties
            # search_criteria before the fragment read) but the join is
            # defensive.
            **(
                {"warning": _submit_warning}
                if _submit_warning else {}
            ),
            # [wave-57 class 1a] listing-seed honesty stamp (job 566 class)
            **(
                {"listing_seeds": {"warning": _listing_seed_warning}}
                if _listing_seed_warning else {}
            ),
            "events_url": reverse("job_events", args=[job.id]),
            "api_url": reverse("job_api", args=[job.id]),
            "tool_calls_url": reverse("tool_calls_api", args=[job.id]),
            "scraper_code_url": reverse("scraper_code", args=[job.id]),
            "dagster_code_url": reverse("dagster_code", args=[job.id]),
            "job_detail_url": reverse("job_detail", args=[job.id]),
            "cancel_url": reverse("job_cancel", args=[job.id]),
            "restart_url": reverse("job_restart", args=[job.id]),
        }
    )


@login_required
@never_cache  # job statuses change while you watch — an HTTP cache must never serve a stale library
def intake_jobs(request):
    """AJAX: recent ScrapeJobs for the Jobs & Saved library view.

    The library is a SHARED team view: every user sees all jobs across the
    team (this used to be own-jobs-only for non-admins). ``?user=<username>``
    narrows the list to one owner. The response also carries a ``users``
    roster (username + job_count) so the client can build the owner filter
    without a second endpoint. Saved jobs are always included even if older.
    """
    jobs_qs = ScrapeJob.objects.all()
    sel_user = request.GET.get("user", "").strip()
    if sel_user:
        jobs_qs = jobs_qs.filter(user__username=sel_user)
    recent = list(jobs_qs.order_by("-created_at")[:100])
    # merge any saved jobs that fell outside the recent-100 window
    extra = [j for j in jobs_qs.filter(is_saved=True).order_by("-created_at")
             if j.id not in {j.id for j in recent}]
    jobs = recent + extra[:50]

    def _dur(j):
        if j.started_at and j.completed_at:
            return (j.completed_at - j.started_at).total_seconds()
        return None

    is_admin = request.user.is_superuser
    data = [
        {
            "id": j.id,
            "title": j.title,
            "url": j.url,
            "status": j.status,
            "product_count": j.product_count,
            "duration_seconds": _dur(j),
            "created_at": j.created_at.isoformat() if j.created_at else None,
            "is_saved": j.is_saved,
            "target_fields": j.target_fields or [],
            # [wave-72] declared-unavailable core fields — the library's
            # Fields cell badges them n/a.
            "fields_unavailable": j.fields_unavailable or [],
            # [wave-27 W27-4] per-field instructions — the dashboard cfg-panel
            # restores these into the chips' ✎ map on populate.
            "field_notes": j.field_notes or {},
            "input_mode": j.input_mode,
            "site_name": j.site_name,
            # Owner name is library-visible (it drives the Owner column and
            # the user filter); email stays admin-only — other users'
            # addresses are not the library's business.
            "owner_username": j.user.username if j.user_id else None,
            "owner_email": j.user.email if (is_admin and j.user_id) else None,
            # [wave-27 W27-8] Chain-root id when this job is a re-run.
            "rerun_of": j.origin_job_id,
        }
        for j in jobs
    ]
    users = [
        {"username": r["user__username"], "job_count": r["n"]}
        for r in (
            ScrapeJob.objects.exclude(user=None)
            .values("user__username")
            .annotate(n=Count("id"))
            .order_by("user__username")
        )
    ]
    return JsonResponse({"jobs": data, "users": users, "maintenance": _maintenance_state()})


def _maintenance_state() -> dict:
    """The maintenance lock as a JSON-able dict — shared by the toggle
    endpoint and the library API (the banner refreshes from the latter)."""
    from .models import MaintenanceLock, MaintenanceLockEvent

    row = MaintenanceLock.load()
    # [wave-24 W24-8] The singleton only remembers its latest flip; the event
    # trail remembers every flip. Surface the newest so "who did this" has an
    # answer even after the singleton was overwritten.
    last = MaintenanceLockEvent.objects.order_by("-created_at", "-id").first()
    return {
        "enabled": row.enabled,
        "reason": row.reason,
        "last_event": (
            {
                "enabled": last.enabled,
                "reason": last.reason,
                "by": last.updated_by.username if last.updated_by_id else "",
                "at": last.created_at.isoformat(),
            }
            if last
            else None
        ),
    }


@login_required
def intake_maintenance(request):
    """AJAX (superuser only): flip the maintenance lock.

    ``enabled=1`` holds the system: dispatch_scrape_job stops publishing, so
    new jobs stay PENDING forever-dispatched-signature rows. ``enabled=0``
    lifts the lock AND drains everything that queued up, so no one has to
    re-dispatch by hand. In-flight jobs are never touched — the point of the
    lock is to let them drain before a merge+deploy window.
    """
    if not request.user.is_superuser:
        return JsonResponse({"error": "superuser required"}, status=403)
    if request.method != "POST" or request.headers.get("x-requested-with") != "XMLHttpRequest":
        return JsonResponse({"error": "POST + AJAX required"}, status=400)

    from .models import MaintenanceLock, MaintenanceLockEvent
    from .tasks import resume_maintenance_held_jobs

    enable = request.POST.get("enabled") == "1"
    new_reason = request.POST.get("reason", "").strip()[:200] if enable else ""
    # [wave-24 W24-8] Append the audit row BEFORE mutating the singleton — if
    # the save or the drain below throws, the record of who asked for this
    # flip must already exist (2026-09-07: authorship lost to an overwrite).
    row = MaintenanceLock.load()  # read-only fetch; mutation happens below
    was_enabled = row.enabled  # [wave-89] prior state — only REAL flips notify
    MaintenanceLockEvent.objects.create(
        enabled=enable, reason=new_reason, updated_by=request.user, lock=row,
    )
    row.enabled = enable
    row.reason = new_reason
    row.updated_by = request.user
    row.save(update_fields=["enabled", "reason", "updated_at", "updated_by"])

    resumed: list[int] = []
    if not enable:
        resumed = resume_maintenance_held_jobs()

    logger.warning(
        "Maintenance lock %s by %s%s",
        "ENABLED" if enable else "lifted",
        request.user.username,
        f" (reason: {row.reason})" if row.reason else "",
    )
    # [wave-89] Fire-and-forget Teams card on REAL flips only (a repeat POST
    # with unchanged state must not double-card — parity with the admin
    # path). queue_teams_maintenance tolerates a dead broker; Teams can
    # never break or block this toggle.
    if was_enabled != enable:
        from .tasks import queue_teams_maintenance

        queue_teams_maintenance(enable, request.user.username, row.reason)
    state = _maintenance_state()
    state["resumed_job_ids"] = resumed
    return JsonResponse(state)


def _site_status_rows():
    """Roll up EVERY job into one row per (site-host, product_url).

    This is the live version of the ``prod_job_status_by_site_product.csv``
    the operator used to ask for by hand: final status of the LATEST attempt,
    attempt count, succeeded-at-first-attempt, and a link to the succeeded
    job. Ordering is stable (site, then product) so the CSV diffs cleanly
    between runs.

    The group key is the product_url's HOST, not the per-job ``site_name``:
    name drift ("Adairs" on the completed job vs the "adairs.com.au" domain
    fallback on an older failed one) used to split one real product into two
    rows and inflate the tiles. The display name prefers the most recent
    human site name over the domain fallback.
    """
    jobs = ScrapeJob.objects.all().order_by("created_at", "id")
    groups: dict = {}
    for j in jobs:
        purl = j.product_url or j.url
        host = (urlparse(purl).hostname or "").removeprefix("www.")
        groups.setdefault((host, purl), []).append(j)

    # [wave-42e] Terminal anti-bot walls. A row whose LATEST attempt ended in
    # one of these is a dead end for Retry — it would just walk back into the
    # same wall — so it is not retryable backlog. It lands in the board's
    # anti-bot bucket instead (own tile + ?antibot=1 filter, no Retry button).
    # [wave-55 H1] Deliberately closed: an all-fail probe with zero captcha
    # evidence is NOT here. check_accessibility stamps it as a plain
    # STATUS_FAILED row with the PROBE_FAILED_MSG_PREFIX error message, so it
    # stays retryable backlog exactly like browser_unavailable — a 403 edge
    # denial is a time-slice, not a wall.
    antibot_statuses = frozenset({
        ScrapeJob.STATUS_CAPTCHA_BLOCKED,
        ScrapeJob.STATUS_AKAMAI_BLOCKED,
    })

    rows = []
    in_flight = {
        ScrapeJob.STATUS_RUNNING,
        ScrapeJob.STATUS_PENDING,
        ScrapeJob.STATUS_WAITING_APPROVAL,
    }
    for (host, purl), js in groups.items():
        latest = js[-1]
        completed = [j for j in js if j.status == ScrapeJob.STATUS_COMPLETED]
        success = completed[-1] if completed else None
        names = [(j.site_name or "").strip() for j in js]
        display = next(
            (n for n in reversed(names) if n and n != host),
            names[-1] or host,
        )
        rows.append({
            "site_name": display,
            "host": host,
            "site_url": f"https://{urlparse(purl).hostname or ''}",
            "product_url": purl,
            "listing": latest.search_criteria,
            "final_status": latest.status,
            "attempts": len(js),
            "first_try": js[0].status == ScrapeJob.STATUS_COMPLETED,
            # [wave-42c] Intake deep-link, not the legacy /jobs/ dashboard —
            # this URL is both the table's "view job" link and the CSV's
            # success_job_url column.
            "success_job_url": (
                f"{reverse('intake')}?job={success.id}" if success else ""
            ),
            # In-flight products haven't failed yet — only a TERMINAL
            # non-success state (failed/cancelled/blocked) counts. A walled
            # latest attempt is terminal but NOT backlog: it moves to the
            # anti-bot bucket [wave-42e] instead of staying retryable.
            "anti_bot": success is None and latest.status in antibot_statuses,
            "never_succeeded": (
                success is None
                and latest.status not in in_flight
                and latest.status not in antibot_statuses
            ),
            "latest_job_id": latest.id,
            "last_activity": (
                latest.completed_at or latest.started_at or latest.created_at
            ),
            # [wave-55 H1] The probe ran out of transports, not into a wall —
            # surfaced so an operator can tell a [PROBE-FAILED] row (retry it)
            # from any other failure. Retryable by construction: the row is a
            # plain STATUS_FAILED one, never in the anti-bot bucket.
            "probe_failed": (
                success is None
                and (latest.error_message or "").startswith(PROBE_FAILED_MSG_PREFIX)
            ),
        })
    rows.sort(key=lambda r: (r["site_name"].lower(), r["product_url"]))
    return rows


@login_required
def intake_site_status(request):
    """Prod-status dashboard: per site+product roll-up of every job ever run
    (all users). Open to any logged-in user — it's a read-only roll-up with
    no mutation surface, so ``@login_required`` is the only gate.
    ``?format=csv`` reproduces the operator's CSV; ``?status=`` filters on
    final status; ``?q=`` substring-filters."""

    rows = _site_status_rows()

    status = request.GET.get("status", "").strip()
    if status:
        rows = [r for r in rows if r["final_status"] == status]
    q = request.GET.get("q", "").strip().lower()
    if q:
        rows = [
            r for r in rows
            if q in r["site_name"].lower() or q in r["product_url"].lower()
        ]
    # [wave-42d] retryable=1 → only products with no successful run ever
    # (the same rows that show a Retry button). Composes with status/q and
    # applies to the CSV export like the other filters. The summary tiles
    # stay computed over the UNFILTERED set.
    retryable = request.GET.get("retryable") == "1"
    if retryable:
        rows = [r for r in rows if r["never_succeeded"]]

    # [wave-42e] antibot=1 → only products whose LATEST attempt hit a
    # captcha/akamai wall. Composes with status/q/retryable (disjoint from
    # retryable by construction) and applies to the CSV like the others.
    antibot = request.GET.get("antibot") == "1"
    if antibot:
        rows = [r for r in rows if r["anti_bot"]]

    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="prod_job_status_by_site_product.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "site_name", "site_url", "product_url", "listing_search_page_urls",
            "final_status", "succeeded_at_first_attempt", "success_job_url",
        ])
        for r in rows:
            writer.writerow([
                r["site_name"], r["site_url"], r["product_url"], r["listing"],
                r["final_status"], "true" if r["first_try"] else "false",
                request.build_absolute_uri(r["success_job_url"]) if r["success_job_url"] else "",
            ])
        return response

    # Summary over the UNFILTERED set — the tiles answer "how big is the
    # backlog" even while the table is filtered.
    all_rows = _site_status_rows()

    # [wave-42d] The CAN-BE-RETRIED tile toggles the filter while preserving
    # the other GET params (status/q), so it composes with them.
    _params = request.GET.copy()
    if retryable:
        _params.pop("retryable", None)
    else:
        _params["retryable"] = "1"
    _qs = _params.urlencode()
    retryable_toggle_url = f"{request.path}?{_qs}" if _qs else request.path

    # [wave-42e] The ANTI-BOT tile toggles the same way (preserves status/q/
    # retryable), so the two toggles compose in either order.
    _params = request.GET.copy()
    if antibot:
        _params.pop("antibot", None)
    else:
        _params["antibot"] = "1"
    _qs = _params.urlencode()
    antibot_toggle_url = f"{request.path}?{_qs}" if _qs else request.path

    summary = {
        "products": len(all_rows),
        # Real sites, not display-name variants — host-keyed like the rows.
        "sites": len({r["host"] for r in all_rows}),
        "first_try": sum(1 for r in all_rows if r["first_try"]),
        "never_succeeded": sum(1 for r in all_rows if r["never_succeeded"]),
        "antibot": sum(1 for r in all_rows if r["anti_bot"]),
    }
    for s in (
        ScrapeJob.STATUS_COMPLETED, ScrapeJob.STATUS_FAILED,
        ScrapeJob.STATUS_RUNNING, ScrapeJob.STATUS_PENDING,
        ScrapeJob.STATUS_WAITING_APPROVAL, ScrapeJob.STATUS_CANCELLED,
    ):
        summary[s] = sum(1 for r in all_rows if r["final_status"] == s)

    return render(
        request,
        "scraper/intake_site_status.html",
        {
            "rows": rows,
            "summary": summary,
            "status_choices": [
                ScrapeJob.STATUS_COMPLETED, ScrapeJob.STATUS_FAILED,
                ScrapeJob.STATUS_RUNNING, ScrapeJob.STATUS_PENDING,
                ScrapeJob.STATUS_WAITING_APPROVAL, ScrapeJob.STATUS_CANCELLED,
            ],
            "sel_status": status,
            "sel_q": q,
            "sel_retryable": retryable,
            "retryable_toggle_url": retryable_toggle_url,
            "sel_antibot": antibot,
            "antibot_toggle_url": antibot_toggle_url,
            "maintenance": _maintenance_state(),
        },
    )



# ── Learnt Skills admin (/learnt-skills) ────────────────────────────────────
# View/edit the File Master's live skills: delete or edit a learned section.
# Baseline content (above the first `## Learned:`) is read-only here — it is
# managed in git (the seed). All writes go through src.skills_store (flock'd).

import re as _re_learned_split  # noqa: E402

_LEARNED_SPLIT = _re_learned_split.compile(r"(?=^## Learned: )", _re_learned_split.MULTILINE)
_LEARNED_META = _re_learned_split.compile(
    r"^## Learned: (.+?)\n(.*?)(?:\n\n|\n)(.*)$", _re_learned_split.DOTALL
)


def _parse_skill_for_ui(name: str) -> dict:
    """Split a skill into baseline + learned sections for the template."""
    from src.skills_store import read_skill, read_skill_description

    row = {
        "name": name,
        "description": "",
        "learned": [],
        "baseline": "",
        "baseline_len": 0,
        "learned_count": 0,
        "error": "",
    }
    try:
        text = read_skill(name) or ""
    except Exception as exc:
        row["error"] = f"read failed: {exc}"
        return row
    row["description"] = read_skill_description(name)
    parts = [p for p in _LEARNED_SPLIT.split(text) if p.strip()]
    baseline_parts = [p for p in parts if not p.startswith("## Learned:")]
    learned_parts = [p for p in parts if p.startswith("## Learned:")]
    row["baseline"] = baseline_parts[0].strip() if baseline_parts else ""
    row["baseline_len"] = len(row["baseline"])
    for lp in learned_parts:
        m = _LEARNED_META.match(lp.strip())
        if m:
            title, meta, body = m.group(1).strip(), m.group(2).strip(), m.group(3)
        else:
            title, meta, body = lp.strip().splitlines()[0].lstrip("# ").strip(), "", lp
        row["learned"].append({"title": title, "meta": meta, "body": body.strip()})
    row["learned_count"] = len(row["learned"])
    return row


@login_required
def learnt_skills(request):
    """List skills with their learned sections (GET ?skill=&title= enters edit)."""
    from src.skills_store import list_skills, read_skill

    names = list_skills()
    skills = [_parse_skill_for_ui(n) for n in names]
    context = {
        "skills": skills,
        "selected": request.GET.get("skill", ""),
        "editing": bool(request.GET.get("title")),
        "edit_title": request.GET.get("title", ""),
        "save_msg": "",
    }
    if context["editing"] and context["selected"]:
        # Pre-fill the edit area with the section's raw text (title+meta+body).
        text = read_skill(context["selected"]) or ""
        parts = [p for p in _LEARNED_SPLIT.split(text) if p.startswith("## Learned:")]
        want = context["edit_title"]
        for p in parts:
            first = p.strip().splitlines()[0]
            # removeprefix, NOT lstrip — lstrip takes a charset, so a title
            # starting with any of "Learned: " chars (e.g. "aggregateRating…")
            # mangled the compare and prefilled empty (save = data loss).
            if first.lstrip("# ").strip().removeprefix("Learned: ").strip() == want:
                context["edit_body"] = p.strip()
                break
        else:
            context["edit_body"] = ""
    return render(request, "scraper/learnt_skills.html", context)


@login_required
def learnt_skill_update(request, skill_name):
    """Save an edited learned section (full-section replace, one section)."""
    if request.method != "POST":
        return redirect("learnt_skills")
    from django.contrib import messages

    from src.skills_store import replace_learned_section

    title = request.POST.get("title", "").strip()
    body = (request.POST.get("body") or "").strip()
    # Lock-safe, title-scoped replace: reads CURRENT text under the flock and
    # swaps only this section — a concurrent agent append to another section
    # survives (the old full-text replace could silently erase it).
    result = replace_learned_section(
        skill_name, title, body, actor=f"ui:{request.user.username}"
    )
    if result.get("ok"):
        messages.success(request, f"Updated '{title}' in {skill_name}.")
    else:
        messages.error(request, result.get("error", "update failed"))
    return redirect("learnt_skills")


@login_required
def learnt_skill_delete(request, skill_name):
    """Delete ONE learned section by title."""
    if request.method != "POST":
        return redirect("learnt_skills")
    from django.contrib import messages

    from src.skills_store import delete_learned_section

    title = request.POST.get("title", "").strip()
    result = delete_learned_section(skill_name, title, actor=f"ui:{request.user.username}")
    if result.get("ok"):
        messages.success(request, f"Deleted '{title}' from {skill_name}.")
    else:
        messages.error(request, result.get("error", "delete failed"))
    return redirect("learnt_skills")


def _yaml_safe_load(text: str):
    import yaml

    return yaml.safe_load(text)


# ── Partner API specification documents (login-gated) ────────────────────────

_SPECS_DIR = os.path.join(settings.PROJECT_ROOT, "docs", "specs")
_SPEC_FILES = {"sync": "sync_api.yaml", "async": "async_api.yaml"}


# Vendored renderer assets (docs/assets/, see its README): whitelisted
# name -> MIME. Served same-origin so the docs pages load no third-party
# scripts, and the AsyncAPI component's shadow-root
# @import 'assets/default.min.css' — relative to the PAGE, it ignores the
# cssImport attribute — resolves here instead of to an HTML 404.
_DOC_ASSETS = {
    "swagger-ui.css": "text/css; charset=utf-8",
    "swagger-ui-bundle.js": "application/javascript; charset=utf-8",
    "asyncapi-web-component.js": "application/javascript; charset=utf-8",
    "default.min.css": "text/css; charset=utf-8",
}


def _serve_doc_asset(request, filename: str):
    """Static renderer asset, login-gated with the docs pages. 404 on any
    name outside the whitelist (no directory traversal surface)."""
    mime = _DOC_ASSETS.get(os.path.basename(filename))
    if not mime:
        raise Http404("unknown asset")
    path = os.path.join(settings.PROJECT_ROOT, "docs", "assets", os.path.basename(filename))
    if not os.path.isfile(path):
        raise Http404(f"asset missing: {filename}")
    with open(path, encoding="utf-8") as fh:
        return HttpResponse(fh.read(), content_type=mime)


def _serve_spec(request, which: str):
    """Serve an API spec. Login required (enforced by the callers) — these
    documents are for the internal team + partners under NDA, not public.

    Default renders the full interactive docs page (Swagger UI for the sync
    spec, the AsyncAPI web component for the event spec) — standalone
    documents with NO system styling. ?view=raw = plain-YAML fallback,
    ?format=yaml = download for tooling, ?format=json = machine-readable
    copy (what the on-page renderers fetch, same-origin with the session).
    """
    fname = _SPEC_FILES.get(which)
    if not fname:
        raise Http404("unknown spec")
    path = os.path.join(_SPECS_DIR, fname)
    if not os.path.isfile(path):
        raise Http404(f"spec file missing: {fname}")
    with open(path, encoding="utf-8") as fh:
        content = fh.read()

    fmt = request.GET.get("format", "")

    if fmt == "yaml":
        resp = HttpResponse(content, content_type="application/yaml; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp

    spec_obj = _yaml_safe_load(content)
    if which == "sync" and isinstance(spec_obj, dict):
        # Swagger UI refuses to render endpoints when jsonSchemaDialect is
        # set to a non-default value (verified: warning + 0 operation
        # blocks). The field is optional in OpenAPI 3.1 — strip it from the
        # RENDERED copies only; the raw YAML download keeps it.
        spec_obj.pop("jsonSchemaDialect", None)

    if fmt == "json":
        return JsonResponse(spec_obj)

    sibling = "async" if which == "sync" else "sync"
    ctx = {
        "spec_name": "Sync API (OpenAPI 3.1)" if which == "sync" else "Event API (AsyncAPI 3.0)",
        "raw_url": f"/docs/{which}_api?format=yaml",
        "json_url": f"/docs/{which}_api?format=json",
        "sibling_url": f"/docs/{sibling}_api",
        "line_count": content.count("\n") + 1,
    }
    nav = (
        f"<div style='display:flex;gap:18px;align-items:center;padding:10px 18px;"
        f"background:#0B1120;border-bottom:1px solid #1E293B;font-family:system-ui,sans-serif;'>"
        f"<strong style='color:#F1F5F9;font-size:15px;'>{ctx['spec_name']}</strong>"
        f"<span style='color:#64748B;font-size:12px;'>{ctx['line_count']} lines · login-gated</span>"
        f"<span style='flex:1'></span>"
        f"<a href='{ctx['raw_url']}' style='color:#22D3EE;font-size:13px;text-decoration:none;'>raw YAML</a>"
        f"<a href='?view=raw' style='color:#22D3EE;font-size:13px;text-decoration:none;'>plain view</a>"
        f"<a href='{ctx['sibling_url']}' style='color:#22D3EE;font-size:13px;text-decoration:none;'>sibling spec</a>"
        f"</div>"
    )
    if request.GET.get("view") == "raw":
        # ?view=raw — plain readable YAML (no CDN dependency), still standalone
        page = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<title>" + ctx["spec_name"] + "</title></head><body style='margin:0;background:#0B1120;'>"
            + nav +
            "<pre style='color:#CBD5E1;padding:18px;font-size:12.5px;line-height:1.55;"
            "white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,monospace;'>"
            + content.replace("&", "&amp;").replace("<", "&lt;") +
            "</pre></body></html>"
        )
        return HttpResponse(page)

    # Full renderer, via CDN. STANDALONE documents — no base.html, no Tailwind,
    # no system styling (the system's CDN Tailwind preflight + dark CSS vars
    # fought both renderers; these pages are deliberately independent).
    if which == "sync":
        # Load by URL (same-origin ?format=json). The inline `spec:`
        # constructor option drops operations in swagger-ui-dist v5 builds,
        # and calling updateSpec right after construction races the store
        # init ("No API definition provided") — both verified by bisection.
        # URL fetch is the path every real deployment uses.
        body = (
            "<link rel='stylesheet' href='/docs/assets/swagger-ui.css'>"
            "<div id='swagger-ui'></div>"
            "<script src='/docs/assets/swagger-ui-bundle.js'></script>\n"
            "<script>\n"
            "window.ui = SwaggerUIBundle({\n"
            f"  url: '{ctx['json_url']}',\n"
            "  dom_id: '#swagger-ui', deepLinking: true, docExpansion: 'list'\n"
            "});\n"
            "</script>"
        )
    else:
        import json as _json

        schema_attr = (
            _json.dumps(spec_obj).replace("&", "&amp;").replace("'", "&#39;")
        )
        # The web component boots React inside a shadow root; cssImport is how
        # it pulls its stylesheet. Deliberately NO `configuration` attribute —
        # defaults render sidebar + content, and a malformed configuration
        # value silently blanked the component in earlier testing.
        # v3.x of the web component — the 1.4.x line bundles an AsyncAPI
        # parser that predates 3.0 documents (registers the element, renders
        # a bare shadow root, draws nothing). Assets vendored under
        # /docs/assets/ (same-origin): the shadow root hardcodes
        # @import 'assets/default.min.css' relative to the page, so the CSS
        # must be reachable at /docs/assets/default.min.css.
        # font-family on the HOST element: inheritable properties cross
        # the shadow boundary, but the stylesheet's own body/html font
        # selectors cannot match inside it — without this, un-inherited
        # elements fall back to the browser serif default.
        body = (
            "<style>asyncapi-component{font-family:system-ui,-apple-system,"
            "'Segoe UI',Roboto,Helvetica,Arial,sans-serif;}</style>\n"
            "<script src='/docs/assets/asyncapi-web-component.js'></script>\n"
            "<asyncapi-component schema='" + schema_attr + "'>"
            "</asyncapi-component>"
        )
    page = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<title>" + ctx["spec_name"] + "</title>"
        "<link rel='icon' href='data:,'>"  # suppress favicon 404 noise
        "<style>body{margin:0;background:#fff;}</style></head><body>"
        + nav + body + "</body></html>"
    )
    return HttpResponse(page)


@login_required
def docs_sync_api(request):
    """Partner sync API spec (OpenAPI 3.1). Logged-in users only."""
    return _serve_spec(request, "sync")


@login_required
def docs_async_api(request):
    """Partner event/callback spec (AsyncAPI 3.0). Logged-in users only."""
    return _serve_spec(request, "async")


# ── MCP usage guide (W-DOCS, guardian ledger Row 3 user amendment) ────────────
@login_required
def mcp_docs(request):
    """End-to-end MCP usage guide — what the server is, the token-admin
    walkthrough, client connection snippets (placeholder tokens only), and
    the live tool catalog.

    Everything renders from real state: the connection URL comes from
    settings.MCP_PUBLIC_URL (local dev default; prod overrides via env), and
    the catalog enumerates live McpTool rows (source="partner",
    is_active=True) — a deactivated or app-surface row stops rendering the
    moment its DB state changes. Client-safe by construction: no internal
    hosts, seam paths, or secret names (leakage pinned by
    webapp/tests/test_mcp_docs_page.py).
    """
    from .api.mcp_admin import admin_endpoint_table

    partner_tools = McpTool.objects.filter(
        source=McpTool.SOURCE_PARTNER, is_active=True
    ).order_by("name")
    return render(
        request,
        "scraper/mcp_docs.html",
        {
            "mcp_public_url": settings.MCP_PUBLIC_URL,
            "partner_tools": partner_tools,
            "admin_endpoints": admin_endpoint_table(),
        },
    )


# ── MCP overview dashboard (mcp-dashboard W2, plan §2) ───────────────────────
@login_required
def mcp_overview(request):
    """Staff-only MCP overview dashboard — every service user, every
    token, a per-token usage drilldown, and the operator-keys card.

    The FIRST cross-tenant page (plan §2 auth ruling): all users'
    prefixes, usernames, call volumes, and error classes — hence
    ``is_staff`` (404 for non-staff, the no-oracle tokens.py posture),
    not the house's plain @login_required. All usage numbers come from
    scraper.mcp_usage (W1) and are real calls (enumeration pings
    excluded) by default; ``?pings=1`` opts in and ``?token=<id>``
    drills into one token (lenient parse: garbage = no selection).
    Prefixes only — never raw token shapes, never secret column values
    (leak pinned by webapp/tests/test_mcp_overview_page.py).
    """
    # [wave-87] admin = is_superuser everywhere (staff no longer a separate
    # power tier in our code).
    if not request.user.is_superuser:
        raise Http404()
    include_pings = mcp_usage.wants_pings(request.GET.get("pings"))
    raw_token = (request.GET.get("token") or "").strip()
    try:
        token_id = int(raw_token) if raw_token else None
    except ValueError:
        token_id = None  # lenient: invalid ?token= renders the full page
    now = timezone.now()

    # (a) Users — merge users_with_tokens + token buckets + call summary
    # (dict-keyed left merges keep zero-call / all-revoked users listed).
    token_counts = mcp_usage.token_counts_per_user(now=now)
    user_calls = mcp_usage.per_user_summary(include_pings, now=now)
    users = []
    for row in mcp_usage.users_with_tokens():
        uid = row["user_id"]
        counts = token_counts.get(
            uid, {"total": 0, "active": 0, "revoked": 0, "expired": 0}
        )
        calls = user_calls.get(uid, {})
        users.append(
            {
                "username": calls.get("username") or row["username"],
                "tokens_total": counts["total"],
                "tokens_active": counts["active"],
                "tokens_revoked": counts["revoked"],
                "tokens_expired": counts["expired"],
                "total": calls.get("total", 0),
                "total_30d": calls.get("total_30d", 0),
                "last_call_at": calls.get("last_call_at"),
            }
        )
    users.sort(key=lambda u: u["username"])

    # (b) Tokens — ORM rows annotated with the enabled-tools count
    # (mcp_admin.py _token_queryset precedent), merged with the W1
    # summaries. last_used_at is the throttled introspection stamp; the
    # summary's last_call_at is the last real call — labeled distinctly.
    calls_by_token = mcp_usage.per_token_summary(include_pings, now=now)
    last_errors = mcp_usage.last_error_class_by_token(include_pings)
    token_rows = []
    for token in (
        McpToken.objects.select_related("api_key__user")
        .annotate(tools_enabled=Count("enabled_tools"))
        .order_by("pk")
    ):
        summary = calls_by_token.get(token.pk, {})
        if token.revoked_at is not None:
            status = "revoked"
        elif token.expires_at is not None and token.expires_at <= now:
            status = "expired"
        else:
            status = "active"
        token_rows.append(
            {
                "id": token.pk,
                "prefix": token.prefix,
                "name": token.name,
                "username": (
                    token.api_key.user.username if token.api_key else "—"
                ),
                "tools": token.tools_enabled,
                "status": status,
                "total": summary.get("total", 0),
                "total_30d": summary.get("total_30d", 0),
                "last_used_at": token.last_used_at,
                "last_call_at": summary.get("last_call_at"),
                "last_error_class": last_errors.get(token.pk, ""),
            }
        )

    # (c) Drilldown — only when ?token= selects an EXISTING token.
    drilldown_token = None
    drilldown_rows = []
    drilldown_total = 0
    drilldown_errors = 0
    if token_id is not None:
        drilldown_token = next(
            (t for t in token_rows if t["id"] == token_id), None
        )
        if drilldown_token is not None:
            summary = calls_by_token.get(token_id, {})
            drilldown_total = summary.get("total", 0)
            drilldown_errors = summary.get("errors", 0)
            drilldown_rows = mcp_usage.per_token_by_tool(token_id, include_pings)

    # (d) Operator-keys card — the MANAGEMENT plane (plan §2d): kept a
    # separate card, never merged into the token-usage tables. Audit
    # counts attach per key owner for the "N admin actions" column.
    operator = mcp_usage.operator_overview()
    audit_by_actor = operator["audit_by_actor"]
    operator_keys = []
    for key in operator["operator_keys"]:
        audit = audit_by_actor.get(key["owner_id"], {})
        operator_keys.append({**key, "audit_n": audit.get("n", 0), "audit_last": audit.get("last")})

    # Ping-toggle hrefs — PRESERVE ?token= when a drilldown is selected.
    base_qs = f"?token={token_id}" if token_id is not None else ""
    if include_pings:
        toggle_href = base_qs + ("&pings=" if base_qs else "?pings=")
        toggle_label = "Ping rows: shown · hide"
    else:
        toggle_href = base_qs + ("&pings=1" if base_qs else "?pings=1")
        toggle_label = "Ping rows: hidden · show"

    return render(
        request,
        "scraper/mcp_overview.html",
        {
            "users": users,
            "token_rows": token_rows,
            "include_pings": include_pings,
            "toggle_href": toggle_href,
            "toggle_label": toggle_label,
            "drilldown_token": drilldown_token,
            "drilldown_rows": drilldown_rows,
            "drilldown_total": drilldown_total,
            "drilldown_errors": drilldown_errors,
            "operator_keys": operator_keys,
        },
    )
