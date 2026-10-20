import json
import logging
import os
import time
import urllib.request
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.db import models
from django.shortcuts import render
from django.utils import timezone

logger = logging.getLogger(__name__)

from .models import (  # noqa: E402
    AgentModelConfig,
    AgentPlayground,
    Approval,
    ContentType,
    Endpoint,
    EndpointModel,
    MaintenanceLock,
    MaintenanceLockEvent,
    ProbeCache,
    ScrapeJob,
    SessionLog,
    Site,
    Step,
    ToolCallLog,
)


def fetch_model_catalog():
    """GET {LITELLM_BASE_URL}/models once per call — the proxy's live
    allowlist as a sorted id list. Failure returns [] and the datalist simply
    stays empty — a dead proxy must not break editing model rows. (Shared by
    both model admins; keys stay in env and are never echoed.)"""
    base = str(getattr(settings, "LITELLM_BASE_URL", "") or "").rstrip("/")
    key = str(getattr(settings, "LITELLM_API_KEY", "") or "")
    if not base:
        return []
    try:
        req = urllib.request.Request(
            f"{base}/models", headers={"Authorization": f"Bearer {key}"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return sorted(
            str(m.get("id"))
            for m in payload.get("data", [])
            if m.get("id")
        )
    except Exception as exc:  # noqa: BLE001 — catalog is best-effort
        logger.warning("[MODEL-CONFIG] /models catalog fetch failed: %s", exc)
        return []


@admin.register(ContentType)
class ContentTypeAdmin(admin.ModelAdmin):
    list_display = ("group", "value", "label", "enabled", "sort_order")
    list_filter = ("group", "enabled")
    list_editable = ("enabled", "sort_order")
    ordering = ("sort_order", "group", "value")
    search_fields = ("value", "label", "group")


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "name",
        "url",
        "status",
        "platform",
        "has_scraper",
        "product_count",
    )
    list_filter = ("status", "has_scraper", "platform")
    search_fields = ("url", "name", "slug")
    ordering = ("-created_at",)


@admin.register(ScrapeJob)
class ScrapeJobAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "url",
        "status",
        "site_name",
        "product_count",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = ("url", "site_name")
    readonly_fields = (
        "created_at",
        "started_at",
        "completed_at",
        "site_name",
        "platform",
        "scraping_method",
        "product_count",
        "output_file",
        "error_message",
        "duration_seconds",
        "graph_thread_id",
        "celery_task_id",
    )
    ordering = ("-created_at",)

    fieldsets = (
        (None, {"fields": ("url", "product_url", "currency")}),
        ("Status", {"fields": ("status",)}),
        (
            "Results",
            {
                "fields": (
                    "site_name",
                    "platform",
                    "scraping_method",
                    "product_count",
                    "output_file",
                    "site_folder",
                )
            },
        ),
        ("Timing", {"fields": ("created_at", "started_at", "completed_at")}),
        ("Error", {"fields": ("error_message",)}),
    )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "model-report/",
                self.admin_site.admin_view(scraper_model_report),
                name="admin_scrapejob_model_report",
            ),
        ]
        return custom + urls


@admin.register(Step)
class StepAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "phase", "status", "started_at", "completed_at")
    list_filter = ("status", "phase")
    raw_id_fields = ("job",)


@admin.register(Approval)
class ApprovalAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "job",
        "approval_type",
        "status",
        "created_at",
        "resolved_at",
    )
    list_filter = ("status", "approval_type")
    actions = ["approve_selected", "reject_selected"]
    readonly_fields = ("created_at", "resolved_at")

    fieldsets = (
        (None, {"fields": ("job", "approval_type", "question", "status")}),
        ("Response", {"fields": ("response_data", "interrupt_value", "human_response")}),
        ("Timing", {"fields": ("created_at", "resolved_at")}),
    )

    def _build_decision(self, approval, approve: bool):
        """Build a decision-dict resume value (consistent with views.py and
        _auto_approve_stale_jobs) from the interrupt's decisions/options.
        Reads `decisions` (current payload) falling back to `options` (legacy).
        Returns (human_response_dict, label_for_display).
        """
        interrupt_data = approval.response_data or {}
        decisions = interrupt_data.get("decisions") or interrupt_data.get("options") or []
        # Cancel-ish labels for reject; approve-ish for approve.
        if approve:
            label = decisions[0] if isinstance(decisions, list) and decisions else "Approve"
        else:
            label = "Cancel"
            if isinstance(decisions, list):
                for d in decisions:
                    if isinstance(d, str) and d.lower() in ("cancel", "abort", "no", "reject", "stop"):
                        label = d
                        break
        return ({"decision": "approve" if approve else "reject",
                 "label": label, "feedback": ""}, label)

    def approve_selected(self, request, queryset):
        for approval in queryset:
            human_response, label = self._build_decision(approval, approve=True)
            # STATUS_APPROVED means "answered" (the resume-targeting lookup in
            # tasks.py filters on it); the approve intent lives in the dict.
            approval.status = Approval.STATUS_APPROVED
            approval.resolved_at = timezone.now()
            approval.human_response = label
            approval.save(update_fields=["status", "resolved_at", "human_response"])
            try:
                from .tasks import resume_scrape_task
                resume_scrape_task.delay(approval.job.id, human_response)
            except Exception as exc:
                logger.warning("approve_selected: resume dispatch failed for job %s: %s", approval.job_id, exc)
        self.message_user(request, f"Approved {queryset.count()} approval(s).")

    approve_selected.short_description = "Approve selected"

    def reject_selected(self, request, queryset):
        for approval in queryset:
            human_response, label = self._build_decision(approval, approve=False)
            # STATUS_APPROVED (NOT REJECTED): the targeted-resume lookup in
            # tasks.py filters on STATUS_APPROVED, so the graph must see this
            # resolved approval to route correctly (reject → re-analyze /
            # cleanup / __end__ depending on the gate). The reject intent
            # lives in the decision dict, not the status. Without dispatch
            # the job hangs in WAITING_APPROVAL forever.
            approval.status = Approval.STATUS_APPROVED
            approval.resolved_at = timezone.now()
            approval.human_response = label
            approval.save(update_fields=["status", "resolved_at", "human_response"])
            try:
                from .tasks import resume_scrape_task
                resume_scrape_task.delay(approval.job.id, human_response)
            except Exception as exc:
                logger.warning("reject_selected: resume dispatch failed for job %s: %s", approval.job_id, exc)
        self.message_user(request, f"Rejected {queryset.count()} approval(s).")

    reject_selected.short_description = "Reject selected"


@admin.register(ToolCallLog)
class ToolCallLogAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "agent", "tool_name", "call_seq", "created_at")
    list_filter = ("agent",)
    raw_id_fields = ("job",)
    search_fields = ("tool_name", "args_summary")


@admin.register(SessionLog)
class SessionLogAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "role", "agent", "seq", "created_at")
    list_filter = ("role", "agent")
    raw_id_fields = ("job",)
    search_fields = ("content", "agent")


@admin.register(ProbeCache)
class ProbeCacheAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "domain",
        "method",
        "needs_akamai_bypass",
        "captcha_detected",
        "cached_at",
        "last_used_at",
    )
    list_filter = ("method", "needs_akamai_bypass", "captcha_detected")
    search_fields = ("domain",)


@admin.register(AgentPlayground)
class AgentPlaygroundAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "agent_name",
        "status",
        "tool_call_count",
        "created_at",
        "completed_at",
    )
    list_filter = ("status", "agent_name")
    search_fields = ("agent_name", "url", "prompt")
    readonly_fields = ("created_at", "started_at", "completed_at")



# ── Partner API (docs/specs/*_api.yaml) ─────────────────────────────────────
from .models import ApiKey, EventOutbox, JobCallback  # noqa: E402


@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    list_display = ("prefix", "user", "label", "created_at", "last_used_at", "revoked_at", "is_active")
    search_fields = ("prefix", "user__username", "label")
    list_filter = ("revoked_at",)
    readonly_fields = ("key_hash", "created_at", "last_used_at")

    @admin.display(boolean=True, description="Active")
    def is_active(self, obj):
        return obj.revoked_at is None and obj.user.is_active


@admin.register(JobCallback)
class JobCallbackAdmin(admin.ModelAdmin):
    list_display = ("job", "status", "url", "delivered_count", "last_delivered_at", "disabled_reason")
    list_filter = ("status",)
    search_fields = ("url", "job__id")
    raw_id_fields = ("job",)
    # The secret is RAW at rest (HMAC signing requires it) — never render it.
    exclude = ("secret",)


@admin.register(EventOutbox)
class EventOutboxAdmin(admin.ModelAdmin):
    """The partner event timeline — the support surface for 'what did this
    job's partner receive?' (fold m10)."""

    list_display = ("event_id", "job", "event_type", "state", "attempts", "created_at", "next_attempt_at")
    list_filter = ("state", "event_type")
    search_fields = ("event_id", "job__id")
    raw_id_fields = ("job", "user")
    date_hierarchy = "created_at"
    readonly_fields = ("payload",)


# ── Date-reliability recompute (a66e33f data repair) ────────────────────────
from django.contrib import admin as _admin  # noqa: E402
from django.http import HttpResponseRedirect  # noqa: E402
from django.urls import path  # noqa: E402
from django.urls import reverse as _reverse  # noqa: E402


@_admin.site.admin_view
def joblisting_recompute(request):
    """Phase 11 §5, as a button: preview (no param) or apply (?write=1).

    Replaces the start-command-flip procedure — the stack runs web-UI-only.
    Superuser-only via admin_view + the staff required check.
    """
    from io import StringIO

    from django.contrib import messages
    from django.core.management import call_command

    if not request.user.is_superuser:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("superuser only")
    write = request.GET.get("write") == "1"
    out = StringIO()
    call_command("recompute_date_reliability", *(["--write"] if write else []), stdout=out)
    messages.success(request, out.getvalue().strip().replace("\n", " | "))
    return HttpResponseRedirect(_reverse("admin:scraper_joblisting_changelist"))


from .models import JobListing  # noqa: E402


@admin.register(JobListing)
class JobListingAdmin(admin.ModelAdmin):
    list_display = ("title", "site_slug", "posted_date", "date_posted_reliable", "scraped_at")
    list_filter = ("date_posted_reliable", "site_slug")
    search_fields = ("title", "url")
    date_hierarchy = "scraped_at"

    def get_urls(self):

        urls = super().get_urls()
        custom = [
            path(
                "recompute-dates/",
                self.admin_site.admin_view(joblisting_recompute),
                name="admin_joblisting_recompute",
            ),
        ]
        return custom + urls

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["recompute_url"] = "recompute-dates/"
        return super().changelist_view(request, extra_context)


# [wave-24 W24-8] The lock is a singleton with no history of its own; the
# append-only MaintenanceLockEvent rows are the audit trail (2026-09-07: an
# enabling superuser was unrecoverable after the lift overwrote the singleton).
# Events are read-only here — they are only ever written by the toggle view.
class MaintenanceLockEventInline(admin.TabularInline):
    model = MaintenanceLockEvent
    extra = 0
    can_delete = False
    readonly_fields = ("enabled", "reason", "lock", "updated_by", "created_at")
    ordering = ("-created_at", "-id")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(MaintenanceLock)
class MaintenanceLockAdmin(admin.ModelAdmin):
    list_display = ("enabled", "reason", "updated_by", "updated_at")
    inlines = [MaintenanceLockEventInline]


class EndpointModelInline(admin.TabularInline):
    """Models registered under an endpoint — the litellm add-model shape."""
    model = EndpointModel
    fields = ("model_name", "display_name", "is_active")
    extra = 1


def resolve_endpoint_key(ep) -> tuple[str, str]:
    """(key, key_source_label) for an endpoint: env var named by api_key_env,
    falling back to the global LITELLM_API_KEY. The LABEL (a var name) is
    safe for display; the VALUE must never be echoed."""
    env_name = (ep.api_key_env or "").strip()
    if env_name:
        value = os.environ.get(env_name, "")
        if value:
            return value, env_name
        return str(getattr(settings, "LITELLM_API_KEY", "") or ""), (
            f"{env_name} not set — global LITELLM_API_KEY"
        )
    return str(getattr(settings, "LITELLM_API_KEY", "") or ""), "LITELLM_API_KEY"


@admin.register(Endpoint)
class EndpointAdmin(admin.ModelAdmin):
    """Endpoint registry (litellm-style): a connection is a URL + the env
    var that holds its key; models are registered under it (inline) and
    pointed at agents from the Agent Model Config page. Verify-before-use
    catches the allowlist-mismatch class (the 403 key_model_access_denied
    lesson)."""

    list_display = (
        "name", "base_url", "api_key_env", "models_count", "is_active",
        "verify_badge", "verified_at",
    )
    list_editable = ("base_url", "is_active")
    list_display_links = ("name",)
    list_filter = ("is_active", "verify_ok")
    search_fields = ("name", "base_url", "models__model_name")
    readonly_fields = (
        "verify_ok", "verified_at", "verify_detail", "created_at", "updated_at",
    )
    actions = ("verify_selected",)
    inlines = (EndpointModelInline,)
    fieldsets = (
        (None, {
            "fields": ("name", "base_url", "api_key_env", "is_active", "notes"),
        }),
        ("Verification", {
            "fields": ("verify_ok", "verified_at", "verify_detail"),
            "classes": ("collapse",),
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _models_count=models.Count("models", distinct=True)
        )

    @admin.display(description="models", ordering="_models_count")
    def models_count(self, obj):
        return obj._models_count

    def verify_badge(self, obj):
        if obj.verify_ok is None:
            return "—"
        return "✓" if obj.verify_ok else "✗"

    verify_badge.short_description = "verify"

    def verify_selected(self, request, queryset):
        """Check each endpoint's registered models against its live /models
        allowlist, authenticating with the endpoint's own resolved key.
        verify_detail stores failure CLASSES + env var NAMES only — never
        headers or key material."""
        for ep in queryset[:10]:
            base = (
                ep.base_url
                or str(getattr(settings, "LITELLM_BASE_URL", "") or "")
            ).rstrip("/")
            key, key_label = resolve_endpoint_key(ep)
            model_names = list(
                ep.models.filter(is_active=True).values_list(
                    "model_name", flat=True
                )
            )
            if not base:
                ep.verify_ok, ep.verify_detail = False, "no base URL configured"
            elif not key:
                ep.verify_ok = False
                ep.verify_detail = f"no API key ({key_label} empty)"
            else:
                try:
                    req = urllib.request.Request(
                        f"{base}/models",
                        headers={"Authorization": f"Bearer {key}"},
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    ids = {
                        str(m.get("id"))
                        for m in payload.get("data", [])
                        if m.get("id")
                    }
                    hits = sum(1 for n in model_names if n in ids)
                    ep.verify_ok = bool(model_names) and hits == len(model_names)
                    if not model_names:
                        ep.verify_detail = (
                            f"no models registered; {len(ids)} ids visible; "
                            f"key: {key_label}"
                        )
                    elif ep.verify_ok:
                        ep.verify_detail = (
                            f"{hits}/{len(model_names)} models in /models "
                            f"allowlist; key: {key_label}"
                        )
                    else:
                        ep.verify_detail = (
                            f"{hits}/{len(model_names)} models NOT in "
                            f"allowlist ({len(ids)} ids visible); "
                            f"key: {key_label}"
                        )
                except Exception as exc:  # noqa: BLE001 — class name only
                    ep.verify_ok = False
                    ep.verify_detail = f"fetch failed: {type(exc).__name__}"
            ep.verified_at = timezone.now()
            ep.save(update_fields=[
                "verify_ok", "verified_at", "verify_detail", "updated_at",
            ])
            self.message_user(
                request, f"{ep.name}: {ep.verify_detail}",
                level=messages.SUCCESS if ep.verify_ok else messages.WARNING,
            )


@admin.register(EndpointModel)
class EndpointModelAdmin(admin.ModelAdmin):
    """Flat view over registered models + the one-click fleet flip."""

    list_display = (
        "__str__", "endpoint", "model_name", "is_active", "updated_at",
    )
    list_editable = ("is_active",)
    list_filter = ("is_active", "endpoint")
    search_fields = ("model_name", "display_name", "endpoint__name")
    readonly_fields = ("created_at", "updated_at")
    actions = ("apply_to_all_agents",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        widgets = kwargs.setdefault("widgets", {})
        widgets.setdefault(
            "model_name", forms.TextInput(attrs={"list": "model_catalog"})
        )
        return super().get_form(request, obj, change, **kwargs)

    def render_change_form(self, request, context, add=False, change=False,
                           form_url="", obj=None):
        context["model_catalog"] = fetch_model_catalog()
        return super().render_change_form(
            request, context, add, change, form_url, obj
        )

    def apply_to_all_agents(self, request, queryset):
        """One-click fleet flip — the ×10 admin-row rewrite, without shell.
        Mirrors runtime_model into every agent row; enabled flags untouched
        (arm/disarm stays an explicit per-agent decision)."""
        if queryset.count() != 1:
            self.message_user(
                request,
                "Select exactly ONE model to apply.",
                level=messages.ERROR,
            )
            return
        em = queryset.first()
        rows = AgentModelConfig.objects.all()
        for row in rows:
            row.model_ref = em
            row.model = em.runtime_model
            row.save(update_fields=["model_ref", "model", "updated_at"])
        self.message_user(
            request,
            f"{rows.count()} agent rows now use {em.runtime_model} "
            f"(enabled flags untouched).",
            level=messages.SUCCESS,
        )


@admin.register(AgentModelConfig)
class AgentModelConfigAdmin(admin.ModelAdmin):
    """[wave-68 D4] Per-agent model control surface.

    The admin lives in the WEB process, but every agent client is built in
    the CELERY worker — the two may disagree on LITELLM_* env. Warnings here
    are computed from the web process's view and say so; the effective-now
    column shows the live resolution (env fallthrough visible = zero drift).
    """

    list_display = ("agent", "model_ref", "model", "enabled", "effective_now", "updated_at")
    # "model" stays display-only: it mirrors model_ref.runtime_model when a
    # model is linked, and a second wide widget per row overlaps the select
    # inside the theme's 220px cells (user-reported).
    list_editable = ("model_ref", "enabled")
    list_display_links = ("agent",)  # list_editable members must not be links
    ordering = ("agent",)
    search_fields = ("agent", "model")
    readonly_fields = ("updated_at", "updated_by")
    actions = ("run_model_test",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        widgets = kwargs.setdefault("widgets", {})
        widgets.setdefault(
            "model", forms.TextInput(attrs={"list": "model_catalog"})
        )
        form = super().get_form(request, obj, change, **kwargs)
        if "model_ref" in form.base_fields:
            # "clear" reads as the deliberate manual-string path, not a wipe:
            # SET_NULL leaves the last mirrored id in place.
            form.base_fields["model_ref"].empty_label = "(manual model string)"
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # The changelist formset builds its fields via formfield_callback
        # (formfield_for_dbfield), NOT from get_changelist_form's
        # base_fields — this is the seam that actually controls the
        # per-row <select> options (2026-10-20 seam lesson).
        if getattr(db_field, "name", None) == "model_ref":
            kwargs["queryset"] = EndpointModel.objects.select_related(
                "endpoint"
            ).order_by("endpoint__name", "model_name")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def render_change_form(self, request, context, add=False, change=False,
                           form_url="", obj=None):
        context["model_catalog"] = self._model_catalog()
        return super().render_change_form(
            request, context, add, change, form_url, obj
        )

    def _model_catalog(self):
        """GET {LITELLM_BASE_URL}/models once per change-form render."""
        return fetch_model_catalog()

    def effective_now(self, obj):
        # One indexed query per row; the table is bounded by
        # AGENT_MODEL_REGISTRY (10 rows) so this stays trivial per render.
        from agents.llm import resolve_agent_model

        model, source = resolve_agent_model(obj.agent)
        return f"{model} ({source})"

    effective_now.short_description = "effective now (web process)"

    def save_model(self, request, obj, form, change):
        # form.instance arrives PRE-mutated, so Django's automatic diff would
        # compare new against new — re-fetch the TRUE old row for the audit.
        old = (
            type(obj).objects.filter(pk=obj.pk).first()
            if change and obj.pk
            else None
        )
        obj.updated_by = request.user
        super().save_model(request, obj, form, change)
        if old is not None:
            self.log_change(
                request, obj,
                f"model: {old.model!r} → {obj.model!r}; "
                f"enabled: {old.enabled} → {obj.enabled}",
            )
        self._emit_warnings(request, obj)

    def _emit_warnings(self, request, obj):
        model = (obj.model or "").strip()
        from agents.llm import _is_litellm_model

        litellm_prefixed = model.startswith("litellm/")
        routing_on = bool(model) and _is_litellm_model(model)
        if obj.enabled and not model:
            self.message_user(
                request,
                f"{obj.agent}: enabled with a blank model — resolution falls "
                f"through to env, so this row has no effect until a model id "
                f"is set.",
                level=messages.WARNING,
            )
        if litellm_prefixed and not routing_on:
            self.message_user(
                request,
                f"{obj.agent}: litellm/ model, but LiteLLM routing is "
                f"unavailable IN THIS WEB PROCESS (LITELLM_ENABLED=false or "
                f"LITELLM_API_KEY missing) — such requests raise at runtime. "
                f"The celery worker is configured separately; check compose "
                f"env for BOTH services.",
                level=messages.WARNING,
            )
        if obj.enabled and obj.agent in ("field-map", "utility-small") and litellm_prefixed:
            self.message_user(
                request,
                f"{obj.agent}: proxy models add latency to the designed-20s "
                f"one-shot path — a slow proxy model silently degrades field "
                f"mapping.",
                level=messages.WARNING,
            )
        fallback = str(getattr(settings, "LITELLM_FALLBACK_MODEL", "") or "").strip()
        if obj.enabled and routing_on and not fallback:
            self.message_user(
                request,
                f"{obj.agent}: armed on LiteLLM with LITELLM_FALLBACK_MODEL "
                f"empty — after 4 breaker failures calls silently complete "
                f"on the incumbent (settings fallback). Set "
                f"LITELLM_FALLBACK_MODEL=none to hard-fail instead.",
                level=messages.WARNING,
            )

    def run_model_test(self, request, queryset):
        """[wave-68 D4] Fire ONE real tool-call at the row's model, from this
        web process. Catches the failures that otherwise surface mid-job:
        proxy 400 on tools=, reasoning-drown (sub-512 max_tokens — measured
        on glm-5.3-flash: a 64-token budget was consumed entirely by
        reasoning), streaming instability. Bounded to 3 rows and timeout=60
        (the classified ladder can sleep ~195s on transients — a hung test
        would otherwise pin a gunicorn worker for minutes)."""
        from langchain_core.messages import HumanMessage
        from langchain_core.tools import tool

        @tool
        def noop_probe() -> str:
            """No-op probe used by the admin model-test action."""
            return "ok"

        for row in list(queryset)[:3]:
            try:
                from agents.llm import get_llm, resolve_agent_model

                model, source = resolve_agent_model(row.agent)
                started = time.monotonic()
                client = get_llm(
                    model=model, temperature=0.0, timeout=60,
                    streaming=True, max_tokens=1024,
                )
                ai = client.bind_tools([noop_probe]).invoke(
                    [HumanMessage(
                        content="Call the noop_probe tool now, then stop."
                    )]
                )
                elapsed = time.monotonic() - started
                usage = getattr(ai, "usage_metadata", None) or {}
                out_details = (usage.get("output_token_details") or {}) or {}
                usage_txt = (
                    f" in={usage.get('input_tokens', 'na')}"
                    f" out={usage.get('output_tokens', 'na')}"
                    f" reasoning={out_details.get('reasoning', 'na')}"
                )
                if getattr(ai, "tool_calls", None):
                    self.message_user(
                        request,
                        f"{row.agent}: OK in {elapsed:.1f}s — tool call "
                        f"issued{usage_txt}",
                        level=messages.SUCCESS,
                    )
                else:
                    finish = (getattr(ai, "response_metadata", None) or {}).get(
                        "finish_reason"
                    )
                    self.message_user(
                        request,
                        f"{row.agent}: completed WITHOUT a tool call in "
                        f"{elapsed:.1f}s (finish={finish}){usage_txt} — "
                        f"reasoning may have eaten the budget or the model "
                        f"ignored the tool contract",
                        level=messages.WARNING,
                    )
            except Exception as exc:  # noqa: BLE001 — named diagnosis below
                self.message_user(
                    request,
                    self._diagnose_model_test(row.agent, exc),
                    level=messages.ERROR,
                )

    run_model_test.short_description = "Run model test on selected"

    @staticmethod
    def _diagnose_model_test(agent_key: str, exc: Exception) -> str:
        text = str(exc)
        cls = type(exc).__name__
        if "routing is unavailable" in text or "routing unavailable" in text:
            return (
                f"{agent_key}: routing unavailable in the web process — set "
                f"LITELLM_BASE_URL + LITELLM_API_KEY (+LITELLM_ENABLED=true) "
                f"on the django service, then recreate it."
            )
        if cls == "PermissionDeniedError" or "403" in text:
            return (
                f"{agent_key}: 403 from the proxy — unknown/forbidden model "
                f"id (key allowlist) or a bad key; check the id against the "
                f"catalog datalist."
            )
        if cls in ("APITimeoutError", "TimeoutError") or "timed out" in text.lower():
            return (
                f"{agent_key}: timed out at 60s — the model may be reasoning "
                f"past the budget or the proxy is slow; retry or pick a "
                f"smaller model."
            )
        return f"{agent_key}: {cls}: {text[:300]}"


_MODEL_ROW_PREFIX = "[MODEL] "
_MODEL_ROW_DEFAULTS = {
    "requested": "", "source": "", "effective": "",
    "ok": "1",  # legacy rows predate ok= — the report header discloses this
    "swapped": "0", "agent": "", "ladder": "default",
    "llm_calls": "na", "tokens_in": "na", "tokens_out": "na",
    "tokens_reasoning": "na",
}


def _parse_model_row(content: str) -> dict | None:
    """[wave-68 D6.5] Parse one [MODEL] SessionLog row. Keys parse
    unordered, each on the FIRST '='; missing keys take the defaults
    (dead rows never fabricate numbers). Non-[MODEL] rows → None."""
    if not content.startswith(_MODEL_ROW_PREFIX):
        return None
    out = dict(_MODEL_ROW_DEFAULTS)
    for tok in content[len(_MODEL_ROW_PREFIX):].split():
        key, sep, val = tok.partition("=")
        if sep and key in out:
            out[key] = val
    return out


def _sum_tokens(values):
    """Sum numeric token values; 'na' poisons to partial (never a fake 0)."""
    nums = []
    for v in values:
        if v == "na":
            continue
        try:
            nums.append(int(v))
        except (TypeError, ValueError):
            continue
    if not nums:
        return "na"
    if len(nums) < len([v for v in values if v != "na"] or []):
        pass  # unparseable-but-present values fall through to the sum
    total = sum(nums)
    if any(v == "na" for v in values):
        return f"{total} (partial)"
    return str(total)


def scraper_model_report(request):
    """[wave-68 D6.5] Read-only [MODEL] report — 7-day rolling window,
    per-(job, agent) groups, per-site breakout, legacy-stripped model
    buckets. Read-only: no mutation anywhere, staff-gated via admin_view."""
    cutoff = timezone.now() - timedelta(days=7)
    logs = list(
        SessionLog.objects.filter(
            role=SessionLog.ROLE_SYSTEM,
            content__startswith=_MODEL_ROW_PREFIX,
            job__created_at__gte=cutoff,
        )
        .select_related("job")
        .order_by("job_id", "id")
    )

    groups: dict = {}
    sites: dict = {}
    buckets: dict = {}

    for log in logs:
        parsed = _parse_model_row(log.content)
        if parsed is None:
            continue
        job = log.job
        agent = log.agent or "(unknown)"
        site = job.site_name or job.site_folder or "(unknown)"
        g = groups.setdefault(
            (job.id, agent),
            {"job": job, "agent": agent, "site": site, "rows": []},
        )
        g["rows"].append(parsed)

        s = sites.setdefault(
            site,
            {"site": site, "jobs": set(), "rows": 0, "not_ok": 0, "swapped": 0},
        )
        s["jobs"].add(job.id)
        s["rows"] += 1
        s["not_ok"] += parsed["ok"] == "0"
        s["swapped"] += parsed["swapped"] == "1"

        requested = parsed["requested"]
        legacy = parsed["source"] == ""
        bucket_key = (
            requested[len("litellm/"):] if requested.startswith("litellm/")
            else requested
        ) or "(unknown)"
        b = buckets.setdefault(
            bucket_key,
            {"bucket": bucket_key, "rows": 0, "llm_calls": 0, "legacy": False,
             "tokens_out": []},
        )
        b["rows"] += 1
        b["legacy"] = b["legacy"] or legacy
        if parsed["llm_calls"] != "na":
            try:
                b["llm_calls"] += int(parsed["llm_calls"])
            except ValueError:
                pass
        b["tokens_out"].append(parsed["tokens_out"])

    group_rows = []
    for (job_id, agent), g in sorted(groups.items(), key=lambda kv: -kv[0][0]):
        rows = g["rows"]
        requested_set = {r["requested"] for r in rows}
        effective_set = {r["effective"] for r in rows}
        group_rows.append({
            "job_id": job_id,
            "agent": agent,
            "site": g["site"],
            "n": len(rows),
            "requested": " / ".join(sorted(requested_set)),
            "effective": " / ".join(sorted(effective_set)),
            "source": " / ".join(sorted({r["source"] or "legacy" for r in rows})),
            "ladder": " / ".join(sorted({r["ladder"] for r in rows})),
            "homogeneous": len(requested_set) == 1 and len(effective_set) == 1,
            "greyed": len(rows) < 3,
            "swapped": any(r["swapped"] == "1" for r in rows),
            "not_ok": any(r["ok"] == "0" for r in rows),
            "llm_calls": _sum_tokens([r["llm_calls"] for r in rows]),
            "tokens_in": _sum_tokens([r["tokens_in"] for r in rows]),
            "tokens_out": _sum_tokens([r["tokens_out"] for r in rows]),
            "tokens_reasoning": _sum_tokens(
                [r["tokens_reasoning"] for r in rows]
            ),
        })

    site_rows = sorted(
        (
            {**s, "jobs": len(s["jobs"])}
            for s in sites.values()
        ),
        key=lambda s: -s["rows"],
    )

    bucket_rows = sorted(
        (
            {**b, "tokens_out": _sum_tokens(b["tokens_out"])}
            for b in buckets.values()
        ),
        key=lambda b: -b["llm_calls"],
    )

    context = {
        "title": "[MODEL] telemetry report (7-day window)",
        "generated_at": timezone.now(),
        "window_days": 7,
        "groups": group_rows,
        "sites": site_rows,
        "model_buckets": bucket_rows,
        "totals": {
            "rows": len(logs),
            "jobs_with_rows": len({(job_id, agent)[0] for job_id, agent in groups}),
            "groups": len(group_rows),
            "homogeneous_groups": sum(g["homogeneous"] for g in group_rows),
            "mixed_groups": sum(not g["homogeneous"] for g in group_rows),
            "greyed_groups": sum(g["greyed"] for g in group_rows),
            "swapped_rows": sum(1 for g in group_rows if g["swapped"]),
            "not_ok_rows": sum(1 for g in group_rows if g["not_ok"]),
        },
        "changelist_url": "admin:scraper_scrapejob_changelist",
    }
    return render(
        request, "admin/scraper/scrapejob/model_report.html", context
    )
