import json
import logging
import urllib.request
from datetime import timedelta

from django.conf import settings
from django.contrib import admin, messages
from django.shortcuts import render
from django.utils import timezone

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
