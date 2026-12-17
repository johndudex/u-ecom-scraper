import json
import logging
import secrets
import urllib.request
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import widgets
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.shortcuts import render
from django.utils import timezone

# [wave-96 P6] Django 6.0 flips forms.URLField's scheme-less default from
# http:// to https://. models.URLField itself has no scheme parameter (the
# form layer is the only normalization point), so every admin ModelForm over
# a URLField column is preserved byte-identically via formfield_overrides —
# which fire at form CLEANING (changelist GETs never exercise them; the pins
# live in tests/test_p6_urlfield_scheme.py, which constructs forms).
URLFIELD_HTTP_FORM_OVERRIDES = {
    models.URLField: {"assume_scheme": "http"},
}

logger = logging.getLogger(__name__)

from .models import (  # noqa: E402
    AgentPlayground,
    Approval,
    ContentType,
    MaintenanceLock,
    MaintenanceLockEvent,
    ProbeCache,
    ScrapeJob,
    SessionLog,
    Site,
    Step,
    TeamsDeliveryLog,
    TeamsWebhook,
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
    formfield_overrides = URLFIELD_HTTP_FORM_OVERRIDES  # [wave-96 P6]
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
    formfield_overrides = URLFIELD_HTTP_FORM_OVERRIDES  # [wave-96 P6]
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
    actions = ["redispatch_ghosts"]

    @admin.action(description="Re-dispatch selected PENDING jobs (deploy ghosts)")
    def redispatch_ghosts(self, request, queryset):
        """[wave-90-hotfix] Recover DEPLOY GHOSTS: rows left PENDING with a
        stale stamp when a celery restart killed their acked-but-unstarted
        messages (acks_late is off — 2026-12-05 post-merge incident stranded
        10 such rows no recovery path could see: resume/sweep need "", the
        restart flow needs terminal). The keystone helper makes this safe:
        dispatch_scrape_job stamps a FRESH id BEFORE publish, so the orphan
        stale message (if the broker still holds one) dies at the wave-15
        entry claim's id-mismatch arm instead of double-running. Explicit
        human action, never automatic — a stamped PENDING row is
        indistinguishable from a legitimately queued one from the outside."""
        from .tasks import _reuse_eligible, dispatch_scrape_job

        ghosts = queryset.filter(status="pending")
        skipped = queryset.count() - ghosts.count()
        done = []
        for job in ghosts:
            try:
                dispatch_scrape_job(job.id, rescrape=_reuse_eligible(job))
                done.append(job.id)
            except Exception:
                logger.warning(
                    "Ghost re-dispatch failed for job %s (left untouched)",
                    job.id,
                )
        if done:
            self.message_user(
                request,
                f"Re-dispatched {len(done)} ghost job(s): {done}"
                + (f"; skipped {skipped} non-PENDING selection(s)." if skipped else ""),
            )
        else:
            self.message_user(
                request, "Nothing re-dispatched (no PENDING rows selected).",
                messages.WARNING,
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
    # [wave-87b] the legacy admin_read column is REMOVED (migration 0061) —
    # it is gone from display, filters and the form alike; cross-user reads
    # derive from the key owner's superuser role.
    list_display = ("prefix", "user", "label", "created_at", "last_used_at", "revoked_at", "is_active")
    search_fields = ("prefix", "user__username", "label")
    list_filter = ("revoked_at",)
    readonly_fields = ("key_hash", "created_at", "last_used_at")

    @admin.display(boolean=True, description="Active")
    def is_active(self, obj):
        return obj.revoked_at is None and obj.user.is_active


@admin.register(JobCallback)
class JobCallbackAdmin(admin.ModelAdmin):
    formfield_overrides = URLFIELD_HTTP_FORM_OVERRIDES  # [wave-96 P6]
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


# ── MCP server surfaces (scratch/mcp/plan_django.md §3 — W2) ────────────────
# Catalog management, token mint/revoke, and the append-only usage audit.
# Credential model (plan_contract.md §4): the paired ApiKey's RAW value is
# Fernet-encrypted in McpToken.paired_key_secret under the DEDICATED
# MCP_PAIRING_ENCRYPTION_KEY and is EXCLUDED from the admin entirely — both
# raws are shown exactly ONCE, in the single no-store response_add, and are
# never persisted, logged, or re-derivable afterwards.
from . import mcp_pairing, mcp_usage  # noqa: E402
from .models import McpToken, McpTool, McpToolCall  # noqa: E402

# The MCP service's served-catalog endpoint (W4 builds the service; until it
# exists the resync fetch is simply unreachable — that is the expected path
# today, reported as a note, never an error). URL comes from settings
# (MCP_SERVICE_URL, the BROWSER_SERVICE_URL pattern) — this fetch runs INSIDE
# the django container, where the compose service name resolves and localhost
# does NOT reach the sibling container.
MCP_SERVICE_CATALOG_URL = f"{settings.MCP_SERVICE_URL.rstrip('/')}/internal/catalog"


def _fetch_served_tool_names():
    """SERVER-SIDE fetch of the MCP service's served catalog, best-effort, for
    resync drift reporting only. Returns ``(names | None, note)``:
      - ``(None, note)`` when the secret is unset / service unreachable /
        payload unexpected — the admin never blocks on the service, and the
        note carries the exception CLASS NAME only (never the seam secret,
        never a URL).
      - ``(set[str], "")`` with the served tool names otherwise.
    """
    secret = str(getattr(settings, "MCP_SERVICE_SECRET", "") or "")
    if not secret:
        return None, "not checked (MCP_SERVICE_SECRET unset)"
    try:
        req = urllib.request.Request(
            MCP_SERVICE_CATALOG_URL, headers={"X-MCP-Service-Secret": secret}
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — drift reporting is best-effort
        return None, f"unreachable ({exc.__class__.__name__}); DB-only sync"
    if isinstance(payload, dict) and isinstance(payload.get("tools"), list):
        names = {
            str(t.get("name"))
            for t in payload["tools"]
            if isinstance(t, dict) and t.get("name")
        }
        return names, ""
    return None, "unexpected payload shape; DB-only sync"


@admin.register(McpTool)
class McpToolAdmin(admin.ModelAdmin):
    """The catalog (plan §3.1). ``is_active`` is the GLOBAL kill switch —
    introspection filters on it, so deactivating a row revokes that tool from
    EVERY token instantly, and the seed never touches it."""

    list_display = (
        "name",
        "route",
        "operation_id",
        "source",
        "is_mutating",
        "enabled_by_default",
        "is_active",
        "updated_at",
    )
    list_filter = ("source", "is_mutating", "enabled_by_default", "is_active")
    search_fields = ("name", "route", "operation_id")
    readonly_fields = ("created_at", "updated_at")
    actions = ("deactivate_selected", "resync_catalog")

    @admin.action(description="Deactivate selected (global kill switch)")
    def deactivate_selected(self, request, queryset):
        count = queryset.update(is_active=False)
        self.message_user(
            request,
            f"Deactivated {count} tool(s) — introspection excludes them for "
            "EVERY token immediately.",
        )

    @admin.action(description="Resync catalog from snapshot (superuser)")
    def resync_catalog(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(
                request, "Catalog resync is superuser-only.", messages.ERROR
            )
            return
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("seed_mcp_tools", stdout=out)
        report = " | ".join(out.getvalue().strip().splitlines())

        served, note = _fetch_served_tool_names()
        if served is None:
            self.message_user(
                request,
                f"seed_mcp_tools: {report}. Service catalog: {note}.",
                messages.WARNING,
            )
            return
        db_active = set(
            McpTool.objects.filter(is_active=True, source="partner")
            .values_list("name", flat=True)
        )
        served_only = sorted(served - db_active)
        db_only = sorted(db_active - served)
        if served_only or db_only:
            self.message_user(
                request,
                f"seed_mcp_tools: {report}. SERVICE/DB DRIFT — served but "
                f"not in active DB rows: {served_only}; in active DB rows "
                f"but not served: {db_only}.",
                messages.WARNING,
            )
        else:
            self.message_user(
                request,
                f"seed_mcp_tools: {report}. Service catalog matches the "
                "active DB rows.",
            )


class McpTokenAddForm(forms.ModelForm):
    """The mint form (wave-87 two-tier): the paired ApiKey is minted under
    the MINTER — ``save_model`` stamps ``service_user := request.user``; no
    picker exists. Minting is superuser-gated (``has_add_permission``)."""

    class Meta:
        model = McpToken
        fields = ("name", "expires_at", "enabled_tools", "enabled_skills")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # [mcp-skills W2] The mint form's skills shuttle — checkbox per
        # manifest skill, PRE-CHECKED default-all (the W0 b1 default-ON
        # posture; mirrors McpTokenAdminForm). Repair note: the add
        # fieldsets referenced this field from W2 but the ADD form (this
        # class, returned by get_form on the add path) only gained it in W4
        # — caught by the full gate (TestAdminMint renders the add page).
        from .mcp_skills import SKILLS_MANIFEST, full_skill_set

        self.fields["enabled_skills"] = forms.MultipleChoiceField(
            choices=[(name, name) for name in sorted(SKILLS_MANIFEST)],
            widget=forms.CheckboxSelectMultiple,
            required=False,
            help_text="Skills visible to the minted token; default-ON.",
        )
        self.initial.setdefault("enabled_skills", full_skill_set())

    def clean(self):
        cleaned = super().clean()
        try:
            mcp_pairing.assert_configured()
        except mcp_pairing.PairingKeyNotConfigured as exc:
            # Fail-closed: refuse the ENTIRE mint before anything is created
            # — never a plaintext or fallback-key pairing.
            raise forms.ValidationError(str(exc))
        return cleaned


class McpTokenAdminForm(forms.ModelForm):
    """[mcp-skills W2] Checkbox shuttle over the frozen manifest — the
    enabled_tools UX for the skills plane. Pre-checks EVERYTHING on add
    (the default-ON mint posture, W0 decision 1); existing rows keep their
    stored set (migration 0058 backfilled full). Stale stored names simply
    don't render as choices and drop on the next save — the same silent
    degradation the seam/service intersections apply."""

    class Meta:
        model = McpToken
        fields = ["name", "expires_at", "enabled_tools", "enabled_skills"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .mcp_skills import SKILLS_MANIFEST, full_skill_set

        self.fields["enabled_skills"] = forms.MultipleChoiceField(
            choices=[(name, name) for name in sorted(SKILLS_MANIFEST)],
            widget=forms.CheckboxSelectMultiple,
            required=False,
            help_text="Skills visible to this token (server-side skills "
            "surface); unchecked names are invisible to the token, never an "
            "error.",
        )
        if not self.instance.pk:
            self.initial["enabled_skills"] = full_skill_set()


@admin.register(McpToken)
class McpTokenAdmin(admin.ModelAdmin):
    """Mint + lifecycle (plan §3.2). Deletion is OFF — revoke is the
    lifecycle (and PROTECT blocks usage-bearing deletes anyway). The change
    surface is prefix-only; ``paired_key_secret`` is excluded entirely (not
    even readonly), and the paired ApiKey's RAW value exists in exactly one
    place after mint: the single no-store response_add."""

    list_display = (
        "prefix",
        "name",
        "created_by",
        "tool_count",
        "created_at",
        "expires_at",
        "last_used_at",
        "revoked_at",
        "is_active",
    )
    search_fields = ("prefix", "name", "created_by__username")
    list_filter = ("revoked_at",)
    date_hierarchy = "created_at"
    filter_horizontal = ("enabled_tools",)
    readonly_fields = (
        "prefix",
        "key_hash",
        "created_at",
        "created_by",
        "last_used_at",
        "revoked_at",
    )
    actions = ("revoke_selected",)
    form = McpTokenAdminForm
    # Change surface: NEVER api_key / paired_key_secret (contract §4 — the
    # upstream key never appears in the admin, not even as a reference).
    fieldsets = (
        (None, {"fields": ("name", "expires_at", "enabled_tools", "enabled_skills")}),
        (
            "Minted (read-only)",
            {
                "fields": (
                    "prefix",
                    "key_hash",
                    "created_by",
                    "created_at",
                    "last_used_at",
                    "revoked_at",
                )
            },
        ),
    )
    add_fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "expires_at",
                    "enabled_tools",
                    "enabled_skills",
                )
            },
        ),
    )

    @admin.display(boolean=True, description="Active")
    def is_active(self, obj):
        return obj.is_active

    def check(self, **kwargs):
        # DEVIATION FROM STOCK CHECKS, narrow and deliberate: admin.E013
        # ("cannot include the ManyToManyField … because that field manually
        # specifies a relationship model") predates Django 2.2's through-M2M
        # `.set()` support — the ModelForm + filter_horizontal shuttle
        # round-trips enabled_tools through McpTokenTool correctly at runtime
        # (the junction's only extra field is the auto enabled_at audit
        # stamp). Suppressed for THIS admin and THIS check id ONLY, so the
        # plan's §1.2/§3.2 shape (explicit through + checkbox shuttle) can
        # stand. Any other check still fires.
        return [e for e in super().check(**kwargs) if e.id != "admin.E013"]

    @admin.display(description="Tools")
    def tool_count(self, obj):
        return obj.enabled_tools.count()

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            return McpTokenAddForm
        return super().get_form(request, obj, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        # Companion to the check() override above: stock
        # formfield_for_manytomany refuses ANY through-M2M (returns None →
        # the field silently vanishes from the form). For enabled_tools we
        # build exactly what stock would build for an auto-through M2M in
        # filter_horizontal — the FilteredSelectMultiple checkbox shuttle
        # over the catalog — because the junction's only extra field is the
        # auto enabled_at stamp and .set() round-trips it.
        if db_field.name == "enabled_tools":
            kwargs.setdefault(
                "widget",
                widgets.FilteredSelectMultiple(db_field.verbose_name, False),
            )
            return db_field.formfield(**kwargs)
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return self.add_fieldsets
        return super().get_fieldsets(request, obj)

    def get_changeform_initial_data(self, request):
        # Pre-check the catalog's enabled_by_default rows (plan §3.2).
        initial = super().get_changeform_initial_data(request)
        initial.setdefault(
            "enabled_tools",
            list(
                McpTool.objects.filter(enabled_by_default=True).values_list(
                    "pk", flat=True
                )
            ),
        )
        return initial

    def save_model(self, request, obj, form, change):
        if change:
            return super().save_model(request, obj, form, change)
        # MINT — the PAIR atomically (contract §4): a NEW ApiKey under the
        # minter (wave-87 two-tier: service_user := request.user — no
        # on-behalf-of minting) + this McpToken, both raws shown exactly
        # once. encrypt raises (fail-closed) BEFORE anything is created.
        service_user = request.user
        raw_api_key = "pk_" + secrets.token_urlsafe(32)
        raw_token = "mcp_" + secrets.token_urlsafe(32)
        cipher = mcp_pairing.encrypt_paired_key(raw_api_key)
        with transaction.atomic():
            api_key = ApiKey.objects.create(
                user=service_user,
                prefix=raw_api_key[:8],
                key_hash=ApiKey.hash_key(raw_api_key),
                label=f"mcp-pairing: {obj.name or '(unnamed)'}",
            )
            obj.api_key = api_key
            obj.prefix = raw_token[:8]
            obj.key_hash = McpToken.hash_key(raw_token)
            obj.created_by = request.user
            obj.paired_key_secret = cipher
            super().save_model(request, obj, form, change)
        # The raws live ONLY on this in-memory object until response_add
        # renders them into the single no-store response — never persisted,
        # never logged.
        obj._minted_raw_token = raw_token
        obj._minted_raw_api_key = raw_api_key

    def response_add(self, request, obj, post_url_continue=None):
        raw_token = getattr(obj, "_minted_raw_token", None)
        raw_api_key = getattr(obj, "_minted_raw_api_key", None)
        if not (raw_token and raw_api_key):
            return super().response_add(request, obj, post_url_continue)
        context = {
            **self.admin_site.each_context(request),
            "title": "MCP token created",
            "token": obj,
            "raw_token": raw_token,
            "raw_paired_key": raw_api_key,
            "enabled_tools": list(
                obj.enabled_tools.order_by("name").values_list("name", flat=True)
            ),
        }
        response = render(
            request, "admin/scraper/mctoken/created.html", context
        )
        response["Cache-Control"] = "no-store"
        return response

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        # wave-87 two-tier: minting is an admin power — a token always acts
        # as its minter, and only admins may mint from the admin.
        return request.user.is_superuser

    @admin.action(description="Revoke selected (and their paired ApiKeys)")
    def revoke_selected(self, request, queryset):
        now = timezone.now()
        tokens = keys = 0
        for token in queryset.filter(revoked_at__isnull=True):
            token.revoked_at = now
            token.save(update_fields=["revoked_at"])
            tokens += 1
            paired = token.api_key
            if paired is not None and paired.revoked_at is None:
                paired.revoked_at = now
                paired.save(update_fields=["revoked_at"])
                keys += 1
        self.message_user(
            request,
            f"Revoked {tokens} MCP token(s) and {keys} paired ApiKey(s) — "
            "introspection reports active:false immediately.",
        )


class PingToggleFilter(admin.SimpleListFilter):
    """Consumes the ?pings param so the changelist never applies it as a
    leftover field lookup (Django 5.2 → IncorrectLookupParameters → ?e=1
    bounce — reproduced 2026-11-30) and renders the visible 'show' toggle.
    The exclusion itself lives in McpToolCallAdmin.get_queryset."""

    title = "ping rows"
    parameter_name = "pings"

    def lookups(self, request, model_admin):
        return (("1", "show"),)

    def queryset(self, request, queryset):
        return queryset  # no-op: get_queryset owns the exclusion


@admin.register(McpToolCall)
class McpToolCallAdmin(admin.ModelAdmin):
    """The usage audit (plan §3.3) — fully read-only and append-only: rows
    are written only by the service seam (W3), never from the admin."""

    list_display = (
        "created_at",
        "token",
        "tool",
        "ok",
        "error_class",
        "latency_ms",
        "call_id",
    )
    list_filter = ("ok", "tool", "error_class", PingToggleFilter)
    search_fields = ("tool", "call_id", "token__prefix")
    raw_id_fields = ("token",)
    date_hierarchy = "created_at"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if mcp_usage.wants_pings(request.GET.get("pings")):
            return qs                   # ?pings=1 (the facet toggle's link)
        tool = request.GET.get("tool") or request.GET.get("tool__exact") or ""
        if tool and mcp_usage.is_ping_tool(tool):
            return qs                   # explicit ping-name filter = intent
        return qs.exclude(tool__in=mcp_usage.PING_TOOL_NAMES)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ── MCP admin plane (scratch/mcp_admin_api/plan.md §1, W1) ───────────────────
# The operator-key mint surface (W0 decision 8: Django admin add form ONLY —
# no API path and no management command creates operator keys; an operator
# key can never mint another). The raw opk_ exists in exactly ONE place
# after mint: the single no-store response_add — never persisted (only the
# SHA-256 hash is), never logged.
from html import escape as _html_escape  # noqa: E402

from django.core.exceptions import ValidationError  # noqa: E402
from django.http import HttpResponse  # noqa: E402

from .models import McpAdminAudit, OperatorKey  # noqa: E402

# Max ACTIVE (unrevoked) operator keys per owner — the /intake/tokens
# MAX_ACTIVE_KEYS precedent (plan §1.1). Revoked keys don't count: revoke
# frees a slot. Enforced in the add-form clean AND re-checked inside the
# save transaction (best-effort race closure, security F8).
MAX_OPERATOR_KEYS_PER_OWNER = 3


class OperatorKeyAddForm(forms.ModelForm):
    """The operator-key mint form (wave-87 two-tier): no scope field —
    enforcement derives scope at call time from ``owner.is_superuser`` and
    ``save_model`` writes the derived value for display. The only remaining
    validation is the MAX-3 ACTIVE keys per owner cap."""

    class Meta:
        model = OperatorKey
        fields = ("owner", "name")

    def clean(self):
        cleaned = super().clean()
        owner = cleaned.get("owner")
        if owner is not None:
            active = OperatorKey.objects.filter(
                owner=owner, revoked_at__isnull=True
            ).count()
            if active >= MAX_OPERATOR_KEYS_PER_OWNER:
                raise forms.ValidationError(
                    f"Owner already has the maximum of "
                    f"{MAX_OPERATOR_KEYS_PER_OWNER} active operator keys "
                    "(revoke one first — a revoked key frees its slot)."
                )
        return cleaned


@admin.register(OperatorKey)
class OperatorKeyAdmin(admin.ModelAdmin):
    """Mint + lifecycle for operator keys — a lean copy of the McpTokenAdmin
    mint pattern (admin.py:599-647): raws live ONLY on the in-memory object
    until response_add renders them into the single no-store response.
    Deletion is OFF — revoke is the lifecycle."""

    list_display = (
        "prefix",
        "name",
        "owner",
        "scope",
        "created_at",
        "last_used_at",
        "revoked_at",
        "is_active",
    )
    search_fields = ("prefix", "name", "owner__username")
    list_filter = ("scope", "revoked_at")
    # Change surface: name only — scope/owner edits would silently change
    # the key's authority; the minted facts are read-only forever.
    readonly_fields = (
        "owner",
        "scope",
        "prefix",
        "created_by",
        "created_at",
        "last_used_at",
        "revoked_at",
    )
    actions = ("revoke_selected",)
    fieldsets = (
        (None, {"fields": ("name",)}),
        (
            "Minted (read-only)",
            {
                "fields": (
                    "owner",
                    "scope",
                    "prefix",
                    "created_by",
                    "created_at",
                    "last_used_at",
                    "revoked_at",
                )
            },
        ),
    )
    add_fieldsets = ((None, {"fields": ("owner", "name")}),)

    def has_add_permission(self, request):
        # wave-87 two-tier: minting is an admin power (vocabulary parity
        # with McpTokenAdmin.has_add_permission).
        return request.user.is_superuser

    @admin.display(boolean=True, description="Active")
    def is_active(self, obj):
        return obj.revoked_at is None

    def get_readonly_fields(self, request, obj=None):
        # The add form supplies owner/name (wave-87: scope is derived, not
        # chosen); readonly applies to the change surface only.
        if obj is None:
            return ()
        return self.readonly_fields

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            return OperatorKeyAddForm
        return super().get_form(request, obj, **kwargs)

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return self.add_fieldsets
        return super().get_fieldsets(request, obj)

    def save_model(self, request, obj, form, change):
        if change:
            return super().save_model(request, obj, form, change)
        # MINT — plan §1.1: raw format "opk_" + token_urlsafe(32), prefix
        # raw[:8]; the row stores ONLY the hash. The stored scope is the
        # DERIVED value (wave-87 two-tier: scope = owner.is_superuser ?
        # staff : self — the form no longer supplies it; the column is
        # advisory/display but must carry a truthful value). The cap is
        # re-checked INSIDE the transaction (best-effort race closure,
        # security F8): select_for_update on the owner row serializes two
        # concurrent adds, then the count check runs. A lost race raises
        # and the transaction rolls back — the guarantee is that no 4th
        # active key ever lands, not a graceful second render of that
        # vanishing case.
        obj.scope = (
            OperatorKey.SCOPE_STAFF
            if obj.owner.is_superuser
            else OperatorKey.SCOPE_SELF
        )
        raw = "opk_" + secrets.token_urlsafe(32)
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=obj.owner_id)
            active = OperatorKey.objects.filter(
                owner=obj.owner, revoked_at__isnull=True
            ).count()
            if active >= MAX_OPERATOR_KEYS_PER_OWNER:
                raise ValidationError(
                    f"Owner already has the maximum of "
                    f"{MAX_OPERATOR_KEYS_PER_OWNER} active operator keys."
                )
            obj.prefix = raw[:8]
            obj.key_hash = OperatorKey.hash_key(raw)
            obj.created_by = request.user
            super().save_model(request, obj, form, change)
        # The raw lives ONLY on this in-memory object until response_add
        # renders it into the single no-store response — never persisted,
        # never logged.
        obj._minted_raw = raw

    def response_add(self, request, obj, post_url_continue=None):
        raw = getattr(obj, "_minted_raw", None)
        if not raw:
            return super().response_add(request, obj, post_url_continue)
        body = (
            "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<title>Operator key created</title></head>"
            "<body style=\"font-family: sans-serif; max-width: 46rem; "
            "margin: 2rem auto;\">"
            "<h1>Operator key created</h1>"
            "<p><strong>Copy the raw key now.</strong> It is shown ONCE and "
            "can never be recovered — the row stores only a SHA-256 "
            "hash.</p>"
            f"<p><code style=\"font-size: 1.1em;\">{raw}</code></p>"
            f"<p>Prefix for later reference: <code>{obj.prefix}</code> — "
            f"scope <code>{obj.scope}</code>, owner "
            f"<code>{_html_escape(obj.owner.username)}</code>.</p>"
            "<p>Use it as <code>Authorization: Bearer &lt;key&gt;</code> on "
            "the /api/mcp/admin/* endpoints.</p>"
            "<p><a href=\"../\">Back to the list</a></p></body></html>"
        )
        response = HttpResponse(body)
        response["Cache-Control"] = "no-store"
        return response

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Revoke selected operator keys")
    def revoke_selected(self, request, queryset):
        count = queryset.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
        self.message_user(
            request,
            f"Revoked {count} operator key(s) — the admin API refuses them "
            "immediately.",
        )


@admin.register(McpAdminAudit)
class McpAdminAuditAdmin(admin.ModelAdmin):
    """The admin-plane audit (plan §1.2) — fully read-only and append-only,
    like McpToolCallAdmin: rows are written only by the admin API (W2),
    never from the admin. Reads are never audited."""

    list_display = ("created_at", "actor", "operator_prefix", "action", "target")
    list_filter = ("action",)
    search_fields = ("operator_prefix", "target")
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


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
    formfield_overrides = URLFIELD_HTTP_FORM_OVERRIDES  # [wave-96 P6]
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

    def save_model(self, request, obj, form, change):
        """[wave-88] The admin edit is a FIRST-CLASS lock door — same contract
        as the toggle view (views.py intake_maintenance), no bypass.

        2026-12-05 incident: the Dec-04 lock was lifted by unticking the
        singleton here, which (a) wrote NO MaintenanceLockEvent (audit hole)
        and (b) skipped resume_maintenance_held_jobs (drain hole) — 31 held
        jobs sat PENDING ~23h while dispatch worked for NEW intake. Now a
        real flip appends the audit row BEFORE the mutation (wave-24 W24-8
        ordering — authorship survives a mid-save crash), stamps
        ``updated_by``, and a True→False lift drains the held rows."""
        prior = MaintenanceLock.objects.filter(pk=obj.pk).first()
        was_enabled = prior.enabled if prior is not None else False
        if not change or obj.enabled == was_enabled:
            # add path or a save that doesn't flip the flag: plain save —
            # not a toggle, so no audit row and no drain (no event spam).
            super().save_model(request, obj, form, change)
            return

        posted_reason = obj.reason or ""
        obj.updated_by = request.user
        if not obj.enabled:
            obj.reason = ""  # lift semantics: clear reason (toggle parity)
        MaintenanceLockEvent.objects.create(
            enabled=obj.enabled,
            reason=posted_reason,  # the lift note survives in the audit
            updated_by=request.user,
            lock=obj,
        )
        super().save_model(request, obj, form, change)
        # [wave-89] Fire-and-forget Teams card on real flips (BOTH
        # directions) — same contract as the toggle view; queue_teams_
        # maintenance tolerates a dead broker, so the save still succeeds.
        from .tasks import queue_teams_maintenance

        queue_teams_maintenance(
            obj.enabled, request.user.username, posted_reason
        )
        if was_enabled and not obj.enabled:
            from .tasks import resume_maintenance_held_jobs

            resume_maintenance_held_jobs()


_MODEL_ROW_PREFIX = "[MODEL] "
_MODEL_ROW_DEFAULTS = {
    "requested": "", "source": "", "effective": "",
    "ok": "1",  # legacy rows predate ok= — the report header discloses this
    "swapped": "0", "agent": "", "ladder": "default",
    "llm_calls": "na", "tokens_in": "na", "tokens_out": "na",
    "tokens_reasoning": "na",
    # [wave-69 P0] rows predating the cache-telemetry wave read "na" — the
    # key MUST live here or the parser's `key in out` gate silently drops it.
    "tokens_cache_read": "na",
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


def _cache_hit_ratio(cache_values, in_values):
    """[wave-69 P0] cache_read / tokens_in from parallel token lists ('na'
    aware). Returns a 0-1 ratio string, or 'na' when either side has no
    numbers — never a fabricated 0."""
    def _total(values):
        nums = []
        for v in values:
            if v == "na":
                continue
            try:
                nums.append(int(v))
            except (TypeError, ValueError):
                continue
        return sum(nums) if nums else None

    c, i = _total(cache_values), _total(in_values)
    if not c or not i:
        return "na"
    return f"{c / i:.2f}"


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
            # [wave-69 P0] group-level hit ratio — cache_read / tokens_in,
            # 'na' when either side is unknown (never a fabricated 0).
            "cache_hit": _cache_hit_ratio(
                [r["tokens_cache_read"] for r in rows],
                [r["tokens_in"] for r in rows],
            ),
            "llm_calls": _sum_tokens([r["llm_calls"] for r in rows]),
            "tokens_in": _sum_tokens([r["tokens_in"] for r in rows]),
            "tokens_out": _sum_tokens([r["tokens_out"] for r in rows]),
            "tokens_reasoning": _sum_tokens(
                [r["tokens_reasoning"] for r in rows]
            ),
            # [wave-69 P0] cache-hit tokens + derived hit ratio for the group.
            "tokens_cache_read": _sum_tokens(
                [r["tokens_cache_read"] for r in rows]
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


class TeamsWebhookForm(forms.ModelForm):
    """[wave-89] Secret-safe webhook form.

    The stored URL is a capability secret and is NEVER re-rendered: the
    change view drops the ``url`` field entirely (the McpTokenAdmin
    secret-exclusion precedent) and offers ``new_url`` — blank keeps the
    stored secret, a pasted value rotates it. PasswordInput(render_value=
    False) so even a half-typed rotation never echoes back through a
    validation error. The ADD view keeps a plain (empty) ``url`` entry
    widget — the admin IS the config UI.
    """

    new_url = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="Rotate URL",
        help_text=(
            "Paste a NEW webhook URL to replace the stored secret "
            "(blank = keep the current one). Never shown again after saving."
        ),
    )

    class Meta:
        model = TeamsWebhook
        fields = [
            "name", "url", "enabled", "notify_maintenance",
            "notify_daily_digest", "notify_health",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields.pop("url", None)  # never re-render the stored secret

    def _require_scheme(self, raw: str, field: str) -> None:
        """[wave-89 hotfix] A scheme-less paste stores a URL httpx refuses
        with UnsupportedProtocol — the delivery log shows the failure but
        the card never lands. Validate AT the form so the mistake is caught
        while the URL is still on the clipboard (first live entry tripped
        exactly this)."""
        url = (raw or "").strip()
        if url and not url.startswith(("http://", "https://")):
            self.add_error(field, "URL must start with http:// or https://.")

    def clean(self):
        cleaned = super().clean()
        self._require_scheme(cleaned.get("url"), "url")
        self._require_scheme(cleaned.get("new_url"), "new_url")
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        new = (self.cleaned_data.get("new_url") or "").strip()
        if new:
            obj.url = new
        if commit:
            obj.save()
        return obj


@admin.register(TeamsWebhook)
class TeamsWebhookAdmin(admin.ModelAdmin):
    form = TeamsWebhookForm
    list_display = (
        "name", "enabled", "notify_maintenance", "notify_daily_digest",
        "notify_health", "masked_url", "created_at",
    )
    list_filter = ("enabled",)
    search_fields = ("name",)
    readonly_fields = ("masked_url", "created_at")
    actions = ("send_digest_now", "send_test_maintenance")

    def get_fields(self, request, obj=None):
        """Never render the stored secret: on change, ``url`` is dropped at
        the FIELD level (the form pops it too — belt and braces — but admin
        renders from get_fields, so this is the load-bearing exclusion)."""
        fields = list(super().get_fields(request, obj))
        if obj is not None and "url" in fields:
            fields.remove("url")
        return fields

    @admin.action(description="Send digest now (selected webhooks)")
    def send_digest_now(self, request, queryset):
        """[wave-89] Manual digest trigger (owner spec point 4): run the
        daily-digest task for the selected ENABLED webhooks immediately."""
        from .tasks import teams_daily_digest

        ids = list(queryset.filter(enabled=True).values_list("id", flat=True))
        if not ids:
            self.message_user(
                request, "No enabled webhooks selected.", messages.WARNING
            )
            return
        try:
            teams_daily_digest.delay(webhook_ids=ids)
        except Exception:
            logger.warning("teams digest trigger failed", exc_info=True)
            self.message_user(
                request, "Could not queue the digest (broker down?).",
                messages.ERROR,
            )
            return
        self.message_user(
            request, f"Digest queued for {len(ids)} webhook(s).",
            messages.SUCCESS,
        )

    @admin.action(description="Send test maintenance card (selected webhooks)")
    def send_test_maintenance(self, request, queryset):
        """[wave-89 spec-optional] One test card per selected webhook so the
        owner can prove a freshly pasted URL works without flipping the lock."""
        from .tasks import teams_send_card
        from .teams_cards import maintenance_card

        envelope = maintenance_card(
            enabled=True,
            actor=request.user.username,
            reason="admin test send",
            when=timezone.localtime().strftime("%Y-%m-%d %H:%M %Z"),
        )
        sent = 0
        for webhook in queryset.filter(enabled=True):
            try:
                teams_send_card.delay(
                    webhook_id=webhook.id, kind="maintenance", envelope=envelope
                )
                sent += 1
            except Exception:
                logger.warning(
                    "teams test send failed webhook=%s", webhook.id, exc_info=True
                )
        self.message_user(
            request, f"Test card queued for {sent} webhook(s).", messages.SUCCESS
        )


@admin.register(TeamsDeliveryLog)
class TeamsDeliveryLogAdmin(admin.ModelAdmin):
    """Read-only debugging aid — rows are written only by the send task."""

    list_display = ("webhook", "kind", "ok", "error_class", "created_at")
    list_filter = ("kind", "ok")
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
