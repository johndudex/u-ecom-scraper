"""Write endpoints (slice 1a-ii): create + cancel + restart + callback
GET/PATCH.

create follows the M12/R2 contract: ONE transaction wraps job + JobCallback
+ events.emit(job.created); dispatch happens in transaction.on_commit ONLY
(the celery worker must never read an uncommitted row).
"""

from __future__ import annotations

import json
import logging

from django.db import transaction
from django.http import HttpHeaders, HttpResponse, JsonResponse
from django.utils import timezone

from .. import models
from ..dedupe import site_processing_history
from ..events import emit
from . import errors
from .readers import _job_status_payload
from .ssrf import validate_callback_url
from .state import partner_state
from .views import _api_get_job, _wants_admin_write, _wants_all_users, api_view

logger = logging.getLogger("scraper.api")


def _partner_reuse_eligible(url: str, input_mode: str, search_criteria: str,
                            target_fields, page_type, site) -> tuple[bool, str]:
    """[wave-55 H4 / wave-94 consent, Resolution A] Eligibility = identity OR
    drift on the partner surface: did this re-post ask for exactly what the
    newest prior completed run already built (the wave-55 identity comparator
    ``config_unchanged_since_prior``), or does the site carry a reuse-eligible
    drift listing (``listing_reuse_eligible`` — the listing-drift reuse arm)?
    The OR of the two arms is the create-surface eligibility; the evidence
    string is the SEAM v2 #9 vocabulary, quoted verbatim by the 422. A partner
    re-post of a complete site otherwise pays the full pipeline price (site
    analysis + field mapping + code generation) for the 4m00s-vs-164m class
    the audit sized. Fail-open to a full build — a broken reuse gate must
    cost pipeline time, never a job.
    """
    try:
        if site is None or site.status != "complete":
            return (False, "site_not_complete")
        from agents.nodes.check_tracker import config_unchanged_since_prior

        if config_unchanged_since_prior(
            url, input_mode, search_criteria, target_fields
        ):
            return (True, "identical configuration")
        from agents.nodes.check_tracker import listing_reuse_eligible

        return listing_reuse_eligible(
            url, input_mode, search_criteria, target_fields, page_type, site
        )
    except Exception as exc:
        logger.warning("api create: reuse gate errored (%s) → full build", exc)
        return (False, "gate errored")


def _body(request) -> dict:
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise errors.ApiError(
            400, "validation_failed", "Request body is not valid JSON."
        )


INPUT_MODES = {"url_list", "list_page", "navigation", "search_term"}
TERMINAL = {"completed", "failed", "cancelled", "captcha_blocked", "akamai_blocked"}


@api_view(["POST"])
def create_job(request):
    body = _body(request)
    url = str(body.get("url", "")).strip()
    input_mode = str(body.get("input_mode", "")).strip()
    content_type = str(body.get("content_type", "product")).strip() or "product"
    item_urls = body.get("item_urls") or []
    listing_urls = body.get("listing_urls") or []
    # The spec's field name is `search_keywords` (sync_api.yaml
    # CreateJobRequest: "Stored as search_criteria"); `search_criteria` is
    # kept as a legacy alias. The spec name wins when both are sent.
    search_criteria = str(body.get("search_keywords", "")).strip()
    if not search_criteria:
        search_criteria = str(body.get("search_criteria", "")).strip()
    callback_url = str(body.get("callback_url", "")).strip()
    callback_secret = str(body.get("callback_secret", "")).strip()

    # Deduped, order-preserving copies for persistence (spec: "Deduplicated
    # server-side"). list_page listings are newline-joined into
    # search_criteria — the field the browser path actually reads (the
    # CharField→TextField widening was done for exactly this; intake does
    # the same join server-side for its textarea form field).
    item_urls_deduped = list(
        dict.fromkeys(u.strip() for u in item_urls if isinstance(u, str) and u.strip())
    )
    listing_urls_deduped = list(
        dict.fromkeys(
            u.strip() for u in listing_urls if isinstance(u, str) and u.strip()
        )
    )
    if input_mode == "list_page" and listing_urls_deduped:
        search_criteria = "\n".join(listing_urls_deduped)

    if not url or input_mode not in INPUT_MODES:
        raise errors.ApiError(
            422,
            "validation_failed",
            "url (sample item page) and input_mode are required; "
            f"input_mode must be one of {sorted(INPUT_MODES)}.",
        )
    # [wave-40 T5] the DEDUPED list decides: a payload whose entries are all
    # blank must not yield a url_list job (it would die ~4s into
    # setup_workspace with no URLs).
    if input_mode == "url_list" and not item_urls_deduped:
        raise errors.ApiError(
            422, "validation_failed", "item_urls is required for url_list."
        )
    if input_mode == "list_page" and not listing_urls:
        raise errors.ApiError(
            422, "validation_failed", "listing_urls is required for list_page."
        )
    if input_mode == "search_term" and not search_criteria:
        raise errors.ApiError(
            422, "validation_failed", "search_criteria is required for search_term."
        )
    if item_urls and (len(item_urls) > 10000 or any(len(u) > 1000 for u in item_urls)):
        raise errors.ApiError(
            422, "validation_failed", "item_urls: max 10000 items, 1000 chars each."
        )

    # [wave-32 B3] Host gate — the pipeline's F17 seed filter silently drops
    # cross-host listing URLs at runtime (587: a loveamika listing on a
    # marimekko job starved discovery for 2h22m); decline them here instead.
    # search_term has no URL fields in the API contract — nothing to check.
    if input_mode in ("list_page", "search_term"):
        from src.registrable import registrable_of

        job_reg = registrable_of(url)
        if job_reg:
            _offending = sorted(
                {
                    u
                    for u in listing_urls_deduped
                    if registrable_of(u) and registrable_of(u) != job_reg
                }
            )
            if _offending:
                raise errors.ApiError(
                    422,
                    "host_mismatch",
                    f"listing_urls must be on {job_reg} — cross-host URLs "
                    "would be silently dropped by the pipeline.",
                    {"offending_urls": _offending},
                )

    schema_text = str(body.get("schema_text", "")).strip()
    target_fields = body.get("target_fields") or []
    # [wave-36 F7] Partner contract guard: target_fields must be a list of
    # short key-like strings. A bare string today iterates per-character
    # inside schema_field_names and poisons the whole record contract.
    if target_fields and not isinstance(target_fields, list):
        raise errors.ApiError(
            422,
            "validation_failed",
            "target_fields must be an array of field-name strings.",
        )
    if target_fields:
        import re as _re

        for _f in target_fields:
            if not isinstance(_f, str) or not _re.fullmatch(
                r"[a-zA-Z0-9_ ]{1,64}", _f.strip()
            ):
                raise errors.ApiError(
                    422,
                    "validation_failed",
                    "target_fields entries must be 1-64 character "
                    "field-name strings (letters, digits, spaces, "
                    "underscores).",
                )
        target_fields = [str(_f).strip() for _f in target_fields]
    field_notes: dict = {}
    if schema_text:
        from src.schema_validation import validate_user_schema

        result = validate_user_schema(schema_text)
        if not result.valid:
            raise errors.ApiError(
                422,
                "schema_invalid",
                "schema_text failed validation.",
                {
                    "issues": [
                        {"code": i.code, "message": i.message} for i in result.issues
                    ]
                },
            )
        if not target_fields:
            target_fields = result.derived_fields
        # W27-4: schema descriptions are per-field instructions.
        from src.schema_validation import extract_field_notes

        field_notes = extract_field_notes(schema_text)

    # W27-4: field_instructions — the API surface for per-field guidance.
    # Strict (partner contract): wrong shapes/sizes are 422s, not silent drops.
    field_instructions = body.get("field_instructions")
    if field_instructions is not None:
        if not isinstance(field_instructions, dict):
            raise errors.ApiError(
                422,
                "validation_failed",
                "field_instructions must be an object mapping field names to instruction strings.",
            )
        if len(field_instructions) > 100:
            raise errors.ApiError(
                422,
                "validation_failed",
                "field_instructions: max 100 entries.",
            )
        for _k, _v in field_instructions.items():
            if not isinstance(_k, str) or not isinstance(_v, str) or not _v.strip():
                raise errors.ApiError(
                    422,
                    "validation_failed",
                    "field_instructions: every key must be a field name and every value a non-empty instruction string.",
                )
            if len(_v) > 300:
                raise errors.ApiError(
                    422,
                    "validation_failed",
                    f"field_instructions['{_k}'] is {len(_v)} chars; the limit is 300.",
                )
        field_notes = {
            **field_notes,
            **{k: v.strip() for k, v in field_instructions.items()},
        }

    # [wave-94 consent] strict parse (partner contract): wrong shapes are 422s,
    # never silent drops.
    re_use = body.get("re_use_scraper_if_exists")
    if re_use is not None and not isinstance(re_use, bool):
        raise errors.ApiError(
            422,
            "validation_failed",
            "re_use_scraper_if_exists must be true or false.",
            {"flag": "re_use_scraper_if_exists"},
        )

    cb = None
    # [wave-55 M4] Same fragment warning intake stamps — for a list_page job
    # ``search_criteria`` already holds the newline-joined listing_urls, so
    # the partner surface checks the same tokens intake does. The 202 payload
    # carries it (no UI notice to render here) and the row notes carry it for
    # the post-hoc read; the stored criteria stays verbatim either way.
    from ..views import _fragment_seed_warning

    _fragment_urls, _fragment_warning = _fragment_seed_warning(
        search_criteria, str(body.get("search_url", "")).strip()
    )
    notes = str(body.get("notes", "")).strip()[:4000]
    if _fragment_warning:
        notes = f"{notes} | [FRAGMENT-DROPPED] {_fragment_warning}".strip(" |")
    if callback_url:
        # resolver=None → real DNS (create-time gate); tests inject via ssrf module
        from . import ssrf as _ssrf

        reason = validate_callback_url(callback_url, resolver=_ssrf._resolve)
        if reason:
            raise errors.ApiError(422, "invalid_callback_url", reason)
        if not (32 <= len(callback_secret) <= 256):
            raise errors.ApiError(
                422, "validation_failed", "callback_secret must be 32-256 characters."
            )

    # 409: live duplicate for THIS partner on the same URL
    existing = models.ScrapeJob.objects.filter(
        url=url,
        status__in=[models.ScrapeJob.STATUS_PENDING, models.ScrapeJob.STATUS_RUNNING],
        user=request.api_user,
    ).first()
    if existing:
        raise errors.ApiError(
            409,
            "duplicate_running_job",
            f"A job for this URL is already running (Job #{existing.id}).",
            {"existing_job_id": existing.id},
        )

    # W31 tier-2: site-level duplicate gate — GLOBAL across tenants
    # (product decision 2026-09-14): any completed job on this host refuses
    # the create unless the partner explicitly re-sends with force=true.
    # force NEVER bypasses the live duplicate_running_job 409 above. Strict
    # parse: only JSON true forces (a "false" string must not).
    if body.get("force") is not True:
        hist = site_processing_history(url)
        if hist["processed"] and not hist["site_archived"]:
            raise errors.ApiError(
                409,
                "site_already_processed",
                f"Site {hist['host']} was already scraped. "
                'Re-send with "force": true to create a new job.',
                {
                    "site_slug": hist["site_slug"],
                    "prior_job_ids": [j["job_id"] for j in hist["prior_jobs"]],
                    "latest_job_id": (
                        hist["prior_jobs"][0]["job_id"] if hist["prior_jobs"] else None
                    ),
                    "status_url": (
                        f"/api/v1/jobs/{hist['prior_jobs'][0]['job_id']}"
                        if hist["prior_jobs"]
                        else ""
                    ),
                },
            )

    scope = str(body.get("scope", "all")).strip() or "all"

    # [wave-67 Q4] Parked-site dedupe — same rule as the intake lane: a
    # minutes-old admission park on this registrable host means the site is
    # walled NOW; a second submission would queue another doomed job behind
    # it. force=true escapes (strict parse, same as site_already_processed)
    # and stamps admission_override so the runtime gate skips this job.
    from ..admission import admission_parked_dedupe

    _parked = admission_parked_dedupe(url, content_type, input_mode, scope)
    if _parked and body.get("force") is not True:
        import time as _time

        raise errors.ApiError(
            422,
            "admission_parked",
            "This site is parked: the admission probe found a wall on every "
            "access method. It is re-probed automatically — re-send with "
            '"force": true to run anyway.',
            {
                "parked_job_id": _parked["parked_job_id"],
                "parked_minutes_ago": max(
                    0,
                    int(
                        (_time.time() - (_parked["parked_at"] or _time.time()))
                        / 60
                    ),
                ),
            },
        )

    # [wave-94 consent] hard contract (plan_v3 C3.2): eligible + flag ABSENT
    # fails loudly BEFORE row creation. Runs ABOVE the create (recon R8: the
    # wave-55 gate sat inside the on_commit dispatch callback, after the row
    # existed). eligible is the Resolution-A OR — an identical-config partner
    # re-post prompts too, with the identity wording (no baseline-fallback
    # clause). Non-eligible → flag irrelevant, normal create (C3.3). Gate
    # order partners see live: duplicate_running_job (live-job 409) →
    # site_already_processed (W31 tier) → admission_parked → THEN
    # reuse_consent_required [R17 minor 7]. Condition 6 is trivially
    # satisfied here (a fresh API create carries no triage lane and no
    # force_full — SEAM v2 #1, caller-side enforcement not applicable).
    from ..tasks import _generate_slug

    _api_site = models.Site.objects.filter(slug=_generate_slug(url)).first()
    eligible, _reuse_evidence = _partner_reuse_eligible(
        url, input_mode, search_criteria, target_fields, content_type, _api_site
    )
    if eligible and re_use is None:
        from ..views import _reuse_prior_snapshot

        _prior = _reuse_prior_snapshot(url)
        if _reuse_evidence == "identical configuration":
            _msg = (
                "This site was already scraped with the same configuration "
                f"(job #{_prior.get('job_id', 'N/A')}). Re-send with "
                '"re_use_scraper_if_exists": true to re-test the existing '
                "scraper (selective re-run) or false to build fresh."
            )
        else:
            _msg = (
                "This site already has a passing scraper "
                f"(job #{_prior.get('job_id', 'N/A')}). Re-send with "
                '"re_use_scraper_if_exists": true to reuse it (baseline-tested; a '
                "failed baseline falls back to a full build within the same job) "
                'or false to build fresh.'
            )
        raise errors.ApiError(
            422,
            "reuse_consent_required",
            _msg,
            {
                "flag": "re_use_scraper_if_exists",
                "prior_job": {
                    "job_id": _prior.get("job_id"),
                    "created_at": _prior.get("created_at", ""),
                    "item_count": _prior.get("item_count"),
                },
                "evidence": _reuse_evidence,
            },
        )

    with transaction.atomic():
        job = models.ScrapeJob.objects.create(
            url=url,
            product_url=url,
            page_type=content_type,
            input_mode=input_mode,
            search_criteria=search_criteria,
            search_url=str(body.get("search_url", "")).strip(),
            target_fields=target_fields,
            field_notes=field_notes,
            scope=scope,
            scope_value=str(body.get("scope_value", "")).strip(),
            notes=notes,
            title=str(body.get("title", "")).strip()[:200],
            schema_text=schema_text,
            full_extraction=False,
            skip_approvals=True,
            # Opt-in like the intake checkbox ([dagster-opt-in]) — partners post
            # dagster_enabled=true only when they want the asset generated.
            dagster_enabled=bool(body.get("dagster_enabled", False)),
            # [wave-67 Q4] set only when the dedupe matched and the partner
            # forced through — the runtime admission gate then skips this job.
            admission_override=bool(_parked),
            # [wave-94 consent] the tri-state rides the row (None for absent —
            # never asked / not applicable).
            reuse_consent=re_use,
            created_via="api",
            user=request.api_user,
        )
        if callback_url:
            cb = models.JobCallback.objects.create(
                job=job, url=callback_url, secret=callback_secret
            )
        emit(
            job,
            "job.created",
            {
                "state": "inprogress",
                "url": url,
                "content_type": content_type,
                "input_mode": input_mode,
                # [W27-8 → async_api] lineage at creation. null for API-created
                # jobs today (re-runs are born UI-side); the field keeps the
                # event schema stable and matches JobStatus.rerun_of.
                "rerun_of": job.origin_job_id,
                "callback": ({"url": cb.url, "status": "active"} if cb else None),
            },
            dedupe_key="created",
        )

    def _dispatch():
        from ..tasks import dispatch_scrape_job

        # [wave-94 consent] authorization formula (plan_v3 C5). Eligibility was
        # derived above the create (identity OR drift — Resolution A); the
        # graph re-derives it (D5 TOCTOU: the drift arm at check_tracker; an
        # identity-consented row rides the existing config-diff arm).
        rescrape = bool(eligible and job.reuse_consent is True)

        # [wave-15 1.0] keystone: stamp BEFORE publish (see dispatch_scrape_job).
        dispatch_scrape_job(job.id, rescrape=rescrape)

    def _persist_item_urls():
        """F1: url_list's input contract is scrapers/{slug}/input_urls.json —
        the pipeline falls back to it when Site.input_urls is empty
        (tasks.py _build_initial_state). Without this the created job runs
        with 0 URLs. Mirrors intake_create_job (views.py:2593-2607): best
        effort, an FM outage logs and never breaks create."""
        try:
            import src.artifacts as artifacts

            from ..tasks import _generate_slug

            slug = _generate_slug(url)
            artifacts.write_json(
                artifacts.scrapers_key(slug, "input_urls.json"),
                {"urls": item_urls_deduped},
            )
        except Exception as exc:
            logger.warning(
                "api create: could not persist item_urls for %s: %s", url[:80], exc
            )

    # Both side effects are post-commit: _dispatch must not observe an
    # uncommitted row, and an FM write must never leak out of a rolled-back
    # transaction. url_list jobs only — input_urls.json is not part of the
    # navigation/list_page/search_term contract.
    if input_mode == "url_list" and item_urls_deduped:
        transaction.on_commit(_persist_item_urls)
    transaction.on_commit(_dispatch)

    # 202 = the spec's JobCreated schema (sync_api.yaml): required
    # [job_id, state, created_at, status_url] + the derived artifact URLs,
    # and a Location header pointing at the status resource.
    jid = job.id
    return JsonResponse(
        {
            "job_id": jid,
            "state": "inprogress",
            "created_at": job.created_at.isoformat().replace("+00:00", "Z"),
            "status_url": f"/api/v1/jobs/{jid}",
            "sample_url": f"/api/v1/jobs/{jid}/sample",
            "output_url": f"/api/v1/jobs/{jid}/output",
            "output_download_url": f"/api/v1/jobs/{jid}/output/download",
            "scraper_code_url": f"/api/v1/jobs/{jid}/scraper-code",
            # [wave-55 M4] Non-fatal advisory — the job runs anyway; a
            # partner that ignores it loses the fragment's facet, not the job.
            **({"warnings": [_fragment_warning]} if _fragment_warning else {}),
        },
        status=202,
        headers={"Location": f"/api/v1/jobs/{jid}"},
    )


# ── cancel ──────────────────────────────────────────────────────────────────

_CANCELLABLE = {
    models.ScrapeJob.STATUS_PENDING,
    models.ScrapeJob.STATUS_RUNNING,
    models.ScrapeJob.STATUS_WAITING_APPROVAL,
}


@api_view(["POST"])
def cancel_job(request, job_id: int):
    """Cancel a cancellable job (pending/running/waiting_approval).

    [wave-93.3 D4 — lifecycle WRITE widening] ``?all_users=1`` from an
    ADMIN-owned key may cancel ANOTHER user's cancellable job; the grammar
    (truthy/falsy/unknown → widen/absent/422, non-admin truthy → 403)
    is exactly the read grammar (``_wants_admin_write`` — one gate, raised
    BEFORE the lookup). Consequences an admin cross-user cancel must be
    sent with: the OWNER's partner callback fires ``failure.code=
    "cancelled"`` exactly as an owner cancel does (the job.failed event
    below is job-scoped, not caller-scoped), and the owner's own job list
    simply shows the job cancelled from then on.
    """
    job = _api_get_job(request, job_id, all_users=_wants_admin_write(request))
    if job.status not in _CANCELLABLE:
        if job.status == models.ScrapeJob.STATUS_CANCELLED:
            # [wave-41 T10] Idempotent re-cancel returns the full projection
            # (spec 200 = $ref JobStatus), same as a fresh cancel.
            return JsonResponse(_job_status_payload(job))
        raise errors.ApiError(
            409,
            "not_cancellable",
            f"Job {job.id} is terminal ({job.status}).",
            # [wave-41 T10] details.state is a $ref JobState ("scraper_ready"),
            # not the internal status ("completed" isn't in the enum).
            {"state": partner_state(job.status)},
        )
    with transaction.atomic():
        job.status = models.ScrapeJob.STATUS_CANCELLED
        job.completed_at = job.completed_at or timezone.now()  # reconciler key
        job.save(update_fields=["status", "completed_at"])
        emit(job, "job.failed", {"reason": "cancelled"}, dedupe_key="failed")
    if job.celery_task_id:
        try:
            from ..tasks import run_scrape_task

            run_scrape_task.AsyncResult(job.celery_task_id).revoke(terminate=True)
        except Exception as e:
            logger.warning("api cancel: could not revoke %s: %s", job.celery_task_id, e)
    # [wave-41 T10] Spec 200 = $ref JobStatus — the full projection, not the
    # old {job_id, state, failure} summary (partner already has a status
    # parser; giving it a third shape was the audit's finding).
    return JsonResponse(_job_status_payload(job))


# ── restart [wave-84: fix-flow on the partner surface] ──────────────────────

# The web restart core (scraper/views.py job_restart) restarts exactly these
# terminal states; anything else is its non-terminal 409 class.
_RESTARTABLE_STATUSES = {
    models.ScrapeJob.STATUS_COMPLETED,
    models.ScrapeJob.STATUS_FAILED,
    models.ScrapeJob.STATUS_CANCELLED,
}

# JSON body keys copied onto the synthesized POST verbatim. Only keys the
# partner actually SENT are placed on the request — the web core's per-key
# fallbacks (inherited config when a key is absent) keep their semantics.
_RESTART_PASSTHRU_KEYS = (
    "prompt", "notes", "schema_text", "search_criteria", "search_url",
    "scope", "scope_value",
)


def _partner_restart_post(request) -> dict:
    """The JSON body → the fields the web restart core consumes (D6 note:
    this is a CHANNEL adapter, not a second restart implementation)."""
    body = _body(request)
    post: dict[str, str] = {}
    for key in _RESTART_PASSTHRU_KEYS:
        if key in body:
            post[key] = str(body[key])
    if "target_fields" in body:
        tf = body["target_fields"]
        if isinstance(tf, (list, tuple)):
            post["target_fields"] = ",".join(
                str(f).strip() for f in tf if str(f).strip()
            )
        else:
            post["target_fields"] = str(tf)
    for key in ("field_notes", "field_notes_json"):
        if key in body:
            v = body[key]
            post["field_notes_json"] = v if isinstance(v, str) else json.dumps(v)
    if body.get("force_full"):
        post["force_full"] = "1"
    if "dagster_enabled" in body:
        post["dagster_enabled"] = "1" if body["dagster_enabled"] else "0"
    return post


@api_view(["POST"])
def restart_job(request, job_id: int):
    """Re-run a TERMINAL job as a new child job (fix-flow, directive #4).

    Channel-agnostic BY CONSTRUCTION: the view is a thin adapter over the
    REAL ``scraper.views.job_restart`` — it checks ownership + terminal
    status, maps the JSON body onto the same request fields a web POST
    would produce, and delegates. The host gate, the missing-url-list
    gate, the wave-78 Layer-0 triage stamp + wave-79 Layer-1 gate, and the
    dispatch therefore fire IDENTICALLY to a web-UI restart (the classifier
    keys on the request shape, never on the intake channel).

    [wave-93.3 D4 — lifecycle WRITE widening] ``?all_users=1`` from an
    ADMIN-owned key may restart ANOTHER user's TERMINAL job (grammar =
    the read grammar via ``_wants_admin_write``, one gate, raised BEFORE
    the lookup). OWNERSHIP CONSEQUENCE — read before relying on this:
    the web core re-parents the child to ``request.user``
    (scraper/views.py job_restart ``user=request.user``), so the restart
    of ANOTHER user's job creates the child owned by the ADMIN's user
    (``dispatch_scrape_job`` does no ownership re-check). The PARENT row
    is never modified. The child therefore appears in the ADMIN's job
    list + admin's SSE and NOT in the original owner's list/SSE — the
    owner keeps only the untouched parent row (and loses list visibility
    AND SSE for the rerun). Same behavior as the web UI restarting a
    superuser-fetched foreign job; documented in sync_api.yaml's allUsers
    parameter.
    """
    job = _api_get_job(
        request, job_id, all_users=_wants_admin_write(request)
    )  # foreign key → 404 envelope (admin grammar may widen, D4)
    if job.status not in _RESTARTABLE_STATUSES:
        # The SAME 409 shape the web path returns for a non-terminal job.
        return JsonResponse(
            {"error": "job is not in a restartable state"}, status=409
        )

    from django.http import QueryDict

    from ..views import job_restart as web_restart

    q = QueryDict(mutable=True)
    for key, value in _partner_restart_post(request).items():
        q[key] = value
    request.method = "POST"
    request.POST = q
    request.user = request.api_user
    request.META["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
    # HttpRequest.headers is a cached_property and resolve_api_key (the
    # wrapper) already read it — refresh the cache so the delegated core's
    # is_ajax sees the header we just added.
    request.headers = HttpHeaders(request.META)
    resp = web_restart(request, job_id)

    if resp.status_code != 200:
        # 422 host gate / missing-url-list / 409 — the web bodies pass
        # through (same shape the web path returns, per the brief).
        try:
            body = json.loads(resp.content)
        except (ValueError, TypeError):
            body = {"error": f"restart refused (status {resp.status_code})"}
        return JsonResponse(body, status=resp.status_code)

    child = models.ScrapeJob.objects.get(pk=json.loads(resp.content)["job_id"])
    payload = _job_status_payload(child)
    payload.update(
        {
            "parent_job": child.parent_job_id,
            # directive #4 item 3: the response carries the triage lane
            # ("" → null — an untriaged rerun runs today's full path).
            "triage_lane": child.triage_lane or None,
            "status_url": f"/api/v1/jobs/{child.id}",
        }
    )
    return JsonResponse(
        payload,
        status=202,
        headers={"Location": f"/api/v1/jobs/{child.id}"},
    )


# ── callback read/patch ─────────────────────────────────────────────────────


def _callback_payload(cb) -> dict:
    pending = (
        models.EventOutbox.objects.filter(job_id=cb.job_id)
        .exclude(state=models.EventOutbox.STATE_DELIVERED)
        .count()
    )
    return {
        "status": cb.status,
        "url": cb.url,
        "disabled_reason": cb.disabled_reason or None,
        "last_failure": cb.last_failure or None,
        "delivered_count": cb.delivered_count,
        "pending_count": pending,
        "created_at": cb.created_at,
        "last_delivered_at": cb.last_delivered_at,
    }


@api_view(["GET"])
def get_job_callback(request, job_id: int):
    # [wave-86] ?all_users widens for admin-read keys (READ only — the
    # PATCH sibling below never widens).
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    cb = getattr(job, "callback", None)
    if cb is None:
        return JsonResponse({"callback": None})
    return JsonResponse(_callback_payload(cb))


@api_view(["PATCH"])
def patch_job_callback(request, job_id: int):
    job = _api_get_job(request, job_id)
    cb = getattr(job, "callback", None)
    if cb is None:
        raise errors.not_found(f"Callback registration for job {job.id}")
    body = _body(request)
    action = body.get("action")
    if action not in ("reenable", "rotate"):
        raise errors.ApiError(
            422, "validation_failed", "action must be reenable|rotate."
        )

    if action == "reenable":
        if cb.status == models.JobCallback.STATUS_ACTIVE:
            raise errors.ApiError(
                409,
                "callback_already_active",
                "Callback is active; use action=rotate to change it.",
            )
        # 60 s cooldown per job (spec: re-enable hardening)
        last = (
            models.EventOutbox.objects.filter(job=job, event_type="callback.reenabled")
            .order_by("-created_at")
            .first()
        )
        if last and (timezone.now() - last.created_at).total_seconds() < 60:
            raise errors.ApiError(
                429,
                "rate_limited",
                "Re-enable cooldown: 60 s between attempts.",
                {"retry_after": 60},
            )
        with transaction.atomic():
            cb.status = models.JobCallback.STATUS_ACTIVE
            cb.disabled_reason = ""
            cb.save(update_fields=["status", "disabled_reason"])
            emit(job, "callback.reenabled", {})  # no dedupe: cooldown counts these
        return JsonResponse(_callback_payload(cb))

    # rotate
    new_url = str(body.get("callback_url", "")).strip()
    new_secret = str(body.get("callback_secret", "")).strip()
    if not new_url and not new_secret:
        raise errors.ApiError(
            422,
            "validation_failed",
            "rotate requires callback_url and/or callback_secret.",
        )
    if new_url:
        from . import ssrf as _ssrf

        reason = validate_callback_url(new_url, resolver=_ssrf._resolve)
        if reason:
            raise errors.ApiError(422, "invalid_callback_url", reason)
    if new_secret and not (32 <= len(new_secret) <= 256):
        raise errors.ApiError(
            422, "validation_failed", "callback_secret must be 32-256 characters."
        )
    with transaction.atomic():
        if new_url:
            cb.url = new_url
        if new_secret:
            cb.secret = new_secret
        cb.status = models.JobCallback.STATUS_ACTIVE  # rotation re-arms
        cb.disabled_reason = ""
        cb.save(update_fields=["url", "secret", "status", "disabled_reason"])
    return JsonResponse(_callback_payload(cb))


# ── sample read ─────────────────────────────────────────────────────────────


def _fm_read_json(key: str):
    try:
        import src.artifacts as artifacts

        return artifacts.read_json(key)
    except Exception:
        return None


@api_view(["GET"])
def get_job_sample(request, job_id: int):
    # [wave-86] ?all_users widens for admin-read keys.
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    from ..models import Step
    from .state import sample_ready as gate

    testing_done = Step.objects.filter(
        job=job, phase="testing", completed_at__isnull=False
    ).exists()
    # m4 state-gate, wave-27 e2e correction: the gate's intent is "a job must
    # not claim a sample it never produced" — FILE EXISTENCE is the precise
    # test, so terminal jobs (completed/failed) now serve the artifact when
    # it exists (spec: terminal failed does not imply no data). Live jobs
    # still need testing stamped; anything else (pending forever, etc.) 404s
    # and the file check below backstops every branch.
    if not gate(job, testing_done) and job.status not in TERMINAL:
        raise errors.ApiError(404, "not_ready", "Sample is not available for this job.")
    slug = (job.site_folder or "").strip("/").split("/")[-1] if job.site_folder else ""
    if not slug:
        raise errors.ApiError(404, "not_ready", "Sample is not available for this job.")
    data = _fm_read_json(f"scrapers/{slug}/samples/sample-{job.id}.json")
    if not data or not data.get("records"):
        raise errors.ApiError(404, "not_ready", "Sample is not available for this job.")
    return JsonResponse(
        {
            "job_id": job.id,
            "records": data["records"],
            "record_count": len(data["records"]),
        }
    )


# ── output endpoints ────────────────────────────────────────────────────────


def _fm_read_text(key: str) -> str:
    import src.artifacts as artifacts

    return artifacts.read_text(key)


def _fm_read_bytes(key: str):
    try:
        import src.artifacts as artifacts

        return artifacts.read(key)  # artifacts API: read() → bytes
    except Exception:
        return None


@api_view(["GET"])
def get_job_output(request, job_id: int):
    # [wave-86] ?all_users widens for admin-read keys.
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    from .output_index import read_output_page

    try:
        page = int(request.GET.get("page", 1))
        page_size = int(request.GET.get("page_size", 100))
    except (TypeError, ValueError):
        from . import errors as _e

        raise _e.ApiError(422, "invalid_page", "page/page_size must be integers.")
    payload = read_output_page(job, page=page, page_size=page_size)
    return JsonResponse(payload)


def _stream_fm_file(key: str):
    """A7-1 (spec NORMATIVE): stream FM bytes, never buffer the whole file —
    a full read OOM'd 1 GB containers on aya-class outputs. httpx's
    stream() gives us chunked pass-through via the generator below."""
    import httpx

    import src.artifacts as artifacts

    url = artifacts.stream_url(key)
    return httpx.stream("GET", url, timeout=30.0)


@api_view(["GET"])
def download_job_output(request, job_id: int):
    # [wave-86] ?all_users widens for admin-read keys.
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    if not job.output_file:
        raise errors.ApiError(404, "output_not_found", "No output for this job.")
    filename = job.output_file.rsplit("/", 1)[-1]

    try:
        resp_stream = _stream_fm_file(job.output_file)
    except errors.ApiError:
        raise
    except Exception as exc:  # FM down/miss = fail-fast, never hang
        raise errors.ApiError(
            404, "output_not_found", "No output for this job."
        ) from exc

    def _chunks():
        with resp_stream as r:
            if r.status_code != 200:
                raise errors.ApiError(
                    404, "output_not_found", "No output for this job."
                )
            yield from r.iter_bytes()

    from django.http import StreamingHttpResponse

    resp = StreamingHttpResponse(_chunks(), content_type="application/json")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


# ── scraper-code ────────────────────────────────────────────────────────────


@api_view(["GET"])
def get_job_scraper_code(request, job_id: int):
    """GET /api/v1/jobs/{id}/scraper-code — the generated Python source.

    ?format=json (default): {code, filename, size_bytes}; ?format=raw:
    bare text/x-python with an attachment header.
    [wave-86] ?all_users widens the tenant filter for admin-read keys.
    """
    job = _api_get_job(request, job_id, all_users=_wants_all_users(request))
    if not job.scraper_file:
        raise errors.ApiError(404, "not_found", "No scraper was produced for this job.")
    try:
        code = _fm_read_text(job.scraper_file)
    except Exception:
        raise errors.ApiError(404, "not_found", "No scraper was produced for this job.")
    filename = job.scraper_file.rsplit("/", 1)[-1]
    if request.GET.get("format") == "raw":
        resp = HttpResponse(code, content_type="text/x-python")
        resp["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp
    return JsonResponse(
        {
            "code": code,
            "filename": filename,
            "size_bytes": len(code.encode("utf-8")),
            "url": f"/api/v1/jobs/{job.id}/scraper-code",
        }
    )
