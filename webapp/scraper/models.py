import re
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models

from .mcp_skills import full_skill_set


def _site_type_choices():
    try:
        from src.content_types import SITE_TYPE_CHOICES as choices

        return choices
    except ImportError:
        return [
            ("shopping", "Shopping"),
            ("articles", "Articles"),
            ("jobs", "Jobs"),
            ("forum", "Forum"),
            ("general", "General"),
        ]


def _input_mode_choices():
    try:
        from src.content_types import INPUT_MODE_CHOICES as choices

        return choices
    except ImportError:
        return [
            ("url_list", "URL List"),
            ("list_page", "List Page"),
            ("navigation", "Navigation"),
            ("search_term", "Search Term"),
        ]


def _normalize_url(url: str) -> str:
    if not url:
        return url
    p = urlparse(url)
    clean_path = re.sub(r"/{2,}", "/", p.path)
    return p._replace(path=clean_path).geturl()


def _sync_input_urls_file(instance):
    urls = instance.input_urls or []
    if not urls or not instance.slug:
        return
    # [wave-14 job-133] Seed hygiene: the FM file is a seed contract — filter
    # it with the shared full-host rule before the shrink guard sees it, so a
    # gap.com-family link saved onto the Site row can't ride into production.
    try:
        import logging

        from src.seed_urls import dropped_summary, seed_report

        urls, _dropped = seed_report(urls, getattr(instance, "url", "") or "")
        if _dropped:
            logging.getLogger("scraper.models").warning(
                "input_urls sync for %s: dropped %s",
                instance.slug, dropped_summary(_dropped),
            )
    except Exception:
        pass
    if not urls:
        return
    try:


        import logging

        import src.artifacts as artifacts

        key = artifacts.scrapers_key(instance.slug, "input_urls.json")
        # Shrinkage guard: never overwrite the production file with FEWER urls
        # than it already has. A job can briefly hold a subset (e.g. a 1-URL
        # sample) on the Site row; syncing that would silently truncate the
        # user's full list (the wildsecrets 50→1 / dollartree 5→1 / vistastaff
        # 5→1 truncation). Skip + log instead.
        if artifacts.exists(key):
            try:
                _existing = (artifacts.read_json(key) or {}).get("urls") or []
                if len(_existing) > len(urls):
                    logging.getLogger("scraper.models").warning(
                        "input_urls sync skipped for %s: file has %d urls, new list "
                        "has %d (refusing to shrink the production file)",
                        instance.slug, len(_existing), len(urls),
                    )
                    return
            except Exception:
                pass
        artifacts.write_json(key, {"urls": urls})
    except Exception:
        pass


class ContentType(models.Model):
    value = models.CharField(max_length=50, unique=True)
    label = models.CharField(max_length=100)
    group = models.CharField(max_length=50)
    enabled = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        app_label = 'scraper'
        ordering = ["sort_order", "group", "value"]
        verbose_name = "Content Type"
        verbose_name_plural = "Content Types"

    def __str__(self):
        return f"{self.group} > {self.label}"


class ScrapeJob(models.Model):
    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_WAITING_APPROVAL = "waiting_approval"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CAPTCHA_BLOCKED = "captcha_blocked"
    STATUS_AKAMAI_BLOCKED = "akamai_blocked"
    # [wave-16 B3] Dependency park: browser_service is down/degraded, so the
    # job cannot make honest progress. NOT terminal — the beat resumer
    # (tasks.resume_browser_unavailable_jobs) re-dispatches these rows once
    # /health recovers. Deliberately NOT in _TERMINAL_JOB_STATUSES.
    STATUS_BROWSER_UNAVAILABLE = "browser_unavailable"
    # [wave-53 candidate 10] Provider park: the code_writer died twice with no
    # draft on a provider-class error (connection reset / 429 rate+usage
    # limits) — the LLM gateway window is closed, not the site. NOT terminal:
    # the beat resumer (tasks.resume_provider_dead_jobs) re-dispatches the row
    # after PROVIDER_REDRIVE_DELAY_S; provider outages are time-slices, and the
    # re-run resumes from the preserved probe/traverse/strategy artifacts.
    STATUS_PROVIDER_DEAD = "provider_dead"
    # [wave-67 Q4] Admission park: the submission-time conviction probe found
    # a challenge wall on EVERY rung — the site is walled, not the queue.
    # Park-not-kill: the beat resumer (tasks.resume_parked_jobs) re-probes
    # cheaply, auto-promotes on any method success, honest-FAILs at the 24h
    # TTL. Walls persist days; 0/7 of the doomed census re-submitted within
    # the window. NOT terminal.
    STATUS_PARKED = "parked"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_RUNNING, "Running"),
        (STATUS_WAITING_APPROVAL, "Waiting for Approval"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_CAPTCHA_BLOCKED, "Captcha Blocked"),
        (STATUS_AKAMAI_BLOCKED, "Akamai Blocked"),
        (STATUS_BROWSER_UNAVAILABLE, "Browser Service Unavailable"),
        (STATUS_PROVIDER_DEAD, "Provider Dead (auto re-drive)"),
        (STATUS_PARKED, "Parked (wall detected, auto re-probe)"),
    ]

    # 1000 per sync_api.yaml (was default 200) — catalog-only widen on Postgres
    url = models.URLField(max_length=1000)
    product_url = models.URLField(max_length=1000, blank=True, default="")
    currency = models.CharField(max_length=10, blank=True, default="")
    page_type = models.CharField(max_length=30, default="product")
    input_mode = models.CharField(
        max_length=15,
        choices=_input_mode_choices(),
        default="url_list",
    )
    # TextField per sync_api.yaml C3: 50 listing URLs newline-joined overflow 500
    search_criteria = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    graph_thread_id = models.CharField(max_length=100, blank=True, default="")
    celery_task_id = models.CharField(max_length=100, blank=True, default="")
    # [wave-15 1.2] Redispatch attempts spent by the abandoned-PENDING sweep
    # (tasks.redispatch_abandoned_pending). Claimed with F() increment so two
    # racing sweeps can't both fire a republish; cap = PENDING_REDISPATCH_CAP.
    redispatch_count = models.IntegerField(default=0)
    # [wave-67 Q5] Pre-graph re-drives spent by the stuck-job watchdog
    # (cleanup_stuck_jobs): a claimed child that provably died before graph
    # start is re-queued PENDING instead of failed — cap 2, then honest
    # FAILED. Reset to 0 by the graph-start stamp (reaching the graph proves
    # the dispatch path works).
    redrive_count = models.IntegerField(default=0)
    # [wave-67 Q4] User override for the admission gate: stamped at
    # submission when the caller forces past a parked-dedupe 422 — the gate
    # never re-judges an explicitly forced submission.
    admission_override = models.BooleanField(default=False)
    # [wave-67 Q3] Broker queue this job's task was published to ("micro" or
    # "" = main). Stamp travels WITH celery_task_id in the same atomic
    # update; the watchdog's micro-stranded rescue discriminates on it.
    queue_name = models.CharField(max_length=32, blank=True, default="")

    site_name = models.CharField(max_length=200, blank=True, default="")
    platform = models.CharField(max_length=100, blank=True, default="")
    scraping_method = models.CharField(max_length=100, blank=True, default="")
    product_count = models.IntegerField(default=0)
    output_file = models.CharField(max_length=500, blank=True, default="")
    # Per-job scraper/dagster artifact paths (attributed — each job remembers its
    # own generated files, independent of the shared scrapers/{slug}/scraper.py
    # which later jobs can overwrite). [per-job-attribution]
    scraper_file = models.CharField(max_length=500, blank=True, default="")
    dagster_file = models.CharField(max_length=500, blank=True, default="")
    # Dagster conversion is OPT-IN (intake checkbox, partner-API flag): the
    # dagster_converter phase is skipped unless explicitly requested. It used
    # to run unconditionally on every successful job — even when nobody wanted
    # the artifact (job 302: 34 LLM calls / 7m05s of wall time burned on a
    # module the client never asked for). Default False = off. [dagster-opt-in]
    dagster_enabled = models.BooleanField(default=False)
    site_folder = models.CharField(max_length=500, blank=True, default="")
    full_extraction = models.BooleanField(default=False)
    auto_queued = models.BooleanField(default=False)
    # Jobs created from the intake UI skip ALL human-approval gates (they run
    # unattended); homepage jobs keep the approval stage. [intake-ui]
    skip_approvals = models.BooleanField(default=False)
    # User-facing display name (rename) + library bookmark. Title falls back to
    # "Job #<id>" in the UI when empty. [intake-revision]
    title = models.CharField(max_length=200, blank=True, default="")
    is_saved = models.BooleanField(default=False)
    # Per-user ownership (nullable for system/auto-queued jobs).
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.CASCADE, related_name="scrape_jobs",
    )

    # Intake UI (templates/scraper-intake.html) — user-facing knobs surfaced to
    # product_analyzer / code_writer as advisory hints. All default empty so
    # legacy jobs and the home view are unaffected. [intake-ui]
    target_fields = models.JSONField(default=list, blank=True)
    # [wave-72] Core fields the pipeline empirically proved unavailable
    # (dead on every live row after a remap attempt, or analyzer-documented
    # with probe evidence). Job still COMPLETEDs — the flag tells the UI/
    # partner API those columns are null BY SITE, not by bug.
    fields_unavailable = models.JSONField(default=list, blank=True)
    scope = models.CharField(max_length=20, blank=True, default="")
    scope_value = models.CharField(max_length=200, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    # The raw JSON schema the user pasted/uploaded on /intake (byte-exact round-trip
    # for re-display on the dashboard deep-link + re-run). Advisory to the pipeline —
    # only the derived field names (target_fields) are enforced; types/nesting are
    # flattened. [intake-ui]
    schema_text = models.TextField(blank=True, default="")
    # search_term jobs: the search results page URL the user entered (distinct
    # from `search_criteria`, which holds the keywords). [intake-ui]
    search_url = models.URLField(max_length=1000, blank=True, default="")
    # Per-field guidance from the user ({field_name: text}) — surfaced to
    # product_analyzer / code_writer as advisory hints. [wave-27 W27-4]
    field_notes = models.JSONField(default=dict, blank=True)
    # [wave-36] Resolved chip→canonical mapping persisted on the row:
    # {"mapping": {chip: {target, confidence, rationale, source}},
    #  "resolved_fields": [...], "content_hash": "..."} — the finalize prune
    # reads THIS (not raw target_fields) so the output contract is the one the
    # pipeline enforced. Null = unmapped legacy job (identity behavior).
    field_mapping = models.JSONField(null=True, blank=True)
    # Cumulative browser-service park time [wave-37 W37-3b]. parked_seconds =
    # finished episodes; last_parked_at = current episode's start epoch (set
    # by park_job_for_browser_service, cleared by the beat resumer on flip).
    # Past PARKED_TIME_BUDGET_S total the resumer finalizes instead of
    # re-dispatching — park/resume exists to survive SHORT outages, not to
    # fund unbounded flapping.
    parked_seconds = models.PositiveIntegerField(default=0)
    last_parked_at = models.FloatField(null=True, blank=True)
    # Rerun lineage [wave-27 W27-8]: parent = the immediate source job;
    # origin = the chain root (restart-of-restart chains read one row, not a
    # walk). Set ONLY by job_restart — fresh-create paths stay unlinked.
    parent_job = models.ForeignKey(
        "self", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="reruns",
    )
    origin_job = models.ForeignKey(
        "self", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )

    # [wave-78] Rerun-triage lane. Flat char column — no new tables. "" =
    # untriaged (today's path, byte-identical); the values are stamped by
    # Layer 0 (deterministic, in job_restart) / Layer 1 (one cheap LLM call,
    # in the celery task — wave 79). Rationale lives in SessionLog (the audit
    # model), NOT in a column. Lanes 3-5 are choices only until waves 80/81.
    LANE_PROJECT = "1_project"      # re-project prior output; no pipeline
    LANE_REEXTRACT = "2_reextract"  # run existing scraper + projection
    LANE_PATCH = "3_patch"          # tester-first patch cycle (wave 81)
    LANE_SELECTIVE = "4_selective"  # today's selective rescrape diff
    LANE_FULL = "5_full"            # force_full wipe + regenerate
    LANE_CHOICES = [
        (LANE_PROJECT, "Project-Only"),
        (LANE_REEXTRACT, "Re-Extract"),
        (LANE_PATCH, "Patch"),
        (LANE_SELECTIVE, "Selective"),
        (LANE_FULL, "Full Rebuild"),
    ]
    triage_lane = models.CharField(
        max_length=12, blank=True, default="", choices=LANE_CHOICES
    )

    # [wave-94 consent] Explicit reuse authorization riding the row (plan_v3
    # C5). Tri-state: None = never asked / not applicable (non-eligible, or
    # pre-consent legacy rows); True = reuse consented; False = fresh consented
    # (explicit). Re-dispatch lanes read THIS column — a consented row never
    # re-prompts, an unconsented one never implicitly reuses.
    reuse_consent = models.BooleanField(null=True, default=None)

    error_message = models.TextField(blank=True, default="")
    # Provenance for the event outbox: only created_via="api" (partner API)
    # jobs emit events — internal intake traffic stays out of the outbox
    # (critique M4: user_id is non-null for internal jobs too).
    created_via = models.CharField(
        max_length=10,
        choices=[("intake", "Intake UI"), ("api", "Partner API")],
        default="intake",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # [wave-67 T1] When the CURRENT celery task claimed the row (receipt) —
    # started_at lags this by the claim→graph gap (8-51min observed), which
    # is exactly the silent window the queue watchdogs need to see.
    claimed_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.url} ({self.status})"

    @property
    def duration_seconds(self):
        if self.started_at and self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return 0

    @property
    def is_full_extraction(self) -> bool:
        """[wave-54] Display truth for the Mode badge: does this run extract
        everything, or a narrowed sample?

        Intake-born rows always carry ``full_extraction=False`` (only the
        legacy /home form has that checkbox), while delivery is driven by
        ``scope`` — so rendering the raw flag labeled every full-scope job
        "Sample" (job-1200 RCA). This derives the verdict instead: the flag
        OR a scope that covers everything, with the same narrowed predicate
        the graph uses (scope in firstn/filter, or a non-empty scope_value,
        means narrowed even under scope=all).

        Deliberately display-only: ``sample_only = not full_extraction``
        gates field_confirmation's skip and the pre-execution-approval
        bypass, so flipping the stored flag at creation would activate HITL
        interrupts on every scope=all job. The flag keeps its semantics;
        only rendering derives.
        """
        if self.full_extraction:
            return True
        if (self.scope or "").strip().lower() != "all":
            return False
        return not (self.scope_value or "").strip()

    @property
    def page_type_display(self) -> str:
        labels = {
            "product": "Product",
            "product_list": "Product List",
            "product_navigation": "Product Navigation",
            "article": "Article",
            "article_list": "Article List",
            "article_navigation": "Article Navigation",
            "job_posting": "Job Posting",
            "job_navigation": "Job Navigation",
            "forum_thread": "Forum Thread",
            "serp": "SERP",
            "page_content": "Page Content",
        }
        return labels.get(self.page_type, self.page_type)


class Step(models.Model):
    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    # [wave-30 W30-9] never-run ≠ done: a phase that never started (resume
    # skips, early death) finalizes SKIPPED, not DONE.
    STATUS_SKIPPED = "skipped"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_RUNNING, "Running"),
        (STATUS_DONE, "Done"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    PHASE_CHOICES = [
        ("accessibility_check", "Accessibility Check"),
        ("site_analysis", "Site Analysis"),
        ("browser_traverse", "Browser Navigation"),
        ("navigation_skill_review", "Navigation Skill Review"),
        ("navigation_analysis", "Navigation Analysis"),
        ("content_analysis", "Content Analysis"),
        ("product_analysis", "Product Analysis"),
        ("scraper_analysis", "Scraper Analysis"),
        ("code_generation", "Code Generation"),
        ("code_review", "Code Review"),
        ("testing", "Testing"),
        ("field_confirmation", "Field Confirmation"),
        ("execution", "Execution"),
        ("cleanup", "Cleanup"),
        ("skill_learning", "Skill Learning"),
        ("dagster_converter", "Dagster Conversion"),
        ("store_job_listings", "Store Listings"),
    ]

    job = models.ForeignKey(ScrapeJob, related_name="steps", on_delete=models.CASCADE)
    phase = models.CharField(max_length=50, choices=PHASE_CHOICES)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    notes = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.job.id}/{self.phase} ({self.status})"


class Approval(models.Model):
    TYPE_RESCRAPE = "re_scrape"
    TYPE_CONFIDENCE = "confidence"
    TYPE_MECHANISM = "mechanism"
    TYPE_FIELD_COVERAGE = "field_coverage"
    TYPE_VALIDATION = "validation"
    TYPE_FIELD_CONFIRM = "field_confirm"
    TYPE_EXECUTION = "execution"
    TYPE_SKILL_UPDATE = "skill_update"
    # [wave-79 A4] lane 3→4 / 4→5 triage escalation — the approval gate that
    # authorizes full-workflow spend without minting a job silently.
    TYPE_TRIAGE_ESCALATION = "triage_escalation"

    TYPE_CHOICES = [
        (TYPE_RESCRAPE, "Re-scrape Confirmation"),
        (TYPE_CONFIDENCE, "Low Confidence Warning"),
        (TYPE_MECHANISM, "Scraping Mechanism Choice"),
        (TYPE_FIELD_COVERAGE, "Low Field Coverage"),
        (TYPE_VALIDATION, "Validation Retry/Fail"),
        (TYPE_FIELD_CONFIRM, "Field Confirmation"),
        (TYPE_EXECUTION, "Execution Approval"),
        (TYPE_SKILL_UPDATE, "Skill File Update"),
        (TYPE_TRIAGE_ESCALATION, "Triage Escalation"),
    ]

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_SUPERSEDED = "superseded"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_SUPERSEDED, "Superseded (job ended)"),
    ]

    job = models.ForeignKey(
        ScrapeJob, related_name="approvals", on_delete=models.CASCADE
    )
    approval_type = models.CharField(max_length=30, choices=TYPE_CHOICES)
    question = models.TextField(blank=True, default="")
    response_data = models.JSONField(null=True, blank=True, default=dict)
    # The LangGraph interrupt_id this approval corresponds to. Needed to
    # resume ONLY this specific interrupt (not stale ones from earlier nodes
    # that accumulate in the checkpoint). Set when _check_and_create_approval
    # creates the approval from the snapshot.
    interrupt_id = models.CharField(max_length=200, blank=True, default="", db_index=True)
    # P0-10: stuck-approved watchdog fields. resume_value stores the exact
    # decision dict passed to resume_scrape_task (so the watchdog can replay
    # it if the resume failed to consume the interrupt). resume_attempts
    # counts watchdog re-dispatches (capped at STUCK_APPROVED_MAX_RETRIES).
    resume_value = models.JSONField(null=True, blank=True, default=dict)
    resume_attempts = models.IntegerField(default=0)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    interrupt_value = models.JSONField(null=True, blank=True, default=dict)
    human_response = models.CharField(max_length=200, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.status}] {self.get_approval_type_display()} (Job {self.job_id})"


class SessionLog(models.Model):
    ROLE_USER = "user"
    ROLE_ASSISTANT = "assistant"
    ROLE_SYSTEM = "system"
    ROLE_TOOL = "tool"

    ROLE_CHOICES = [
        (ROLE_USER, "User"),
        (ROLE_ASSISTANT, "Assistant"),
        (ROLE_SYSTEM, "System"),
        (ROLE_TOOL, "Tool"),
    ]

    job = models.ForeignKey(
        ScrapeJob, related_name="session_logs", on_delete=models.CASCADE
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_ASSISTANT)
    agent = models.CharField(max_length=100, blank=True, default="")
    content = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    seq = models.IntegerField(default=0)

    class Meta:
        ordering = ["seq"]
        indexes = [
            models.Index(fields=["job", "seq"]),
        ]

    def __str__(self):
        preview = self.content[:60] if self.content else "(empty)"
        return f"[{self.role}] Job {self.job_id}: {preview}"


class ToolCallLog(models.Model):
    job = models.ForeignKey(
        ScrapeJob, related_name="tool_call_logs", on_delete=models.CASCADE
    )
    agent = models.CharField(max_length=100)
    tool_name = models.CharField(max_length=200)
    tool_call_id = models.CharField(max_length=200, blank=True, default="")
    call_seq = models.IntegerField(default=0)
    args_summary = models.TextField(blank=True, default="")
    result_summary = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["call_seq"]
        indexes = [
            models.Index(fields=["job", "call_seq"]),
            models.Index(fields=["job", "agent"]),
        ]

    def __str__(self):
        return f"[{self.agent}] #{self.call_seq} {self.tool_name}"


class Site(models.Model):
    # max_length: Django's URLField default is 200 — prod 626 died at intake
    # on a 215-char PDP seed (`value too long for type character varying(200)`
    # in check_tracker's auto-create). ScrapeJob.url already carries 1000.
    url = models.URLField(max_length=1000, unique=True)
    name = models.CharField(max_length=200, blank=True, default="")
    slug = models.CharField(max_length=200, blank=True, default="")
    sample_url = models.URLField(max_length=1000, blank=True, default="")
    input_urls = models.JSONField(default=list, blank=True)
    currency = models.CharField(max_length=10, blank=True, default="")

    site_type = models.CharField(
        max_length=20,
        choices=_site_type_choices(),
        default="shopping",
    )
    output_schema = models.JSONField(default=dict, blank=True)
    # [wave-36] (chips-hash → resolved mapping) reuse cache across jobs on this
    # site. Separate from output_schema (which is contract-bearing — read AS
    # the schema at finalize; round-2 M6).
    field_mapping_cache = models.JSONField(null=True, blank=True)

    platform = models.CharField(max_length=100, blank=True, default="")
    scraping_method = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(max_length=20, default="new")
    product_count = models.IntegerField(default=0)
    fields_extracted = models.JSONField(default=list, blank=True)
    has_scraper = models.BooleanField(default=False)
    default_scraper_path = models.CharField(max_length=500, blank=True, default="")
    last_scraped_at = models.DateTimeField(null=True, blank=True)
    # Archive = the supported removal path (hard delete stays superuser-only).
    # Null = active; list views filter on it by default. [wave-27 W27-3]
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Site"
        constraints = [
            # [wave-55 H14] One row per slug — check_tracker keys the Site row
            # on the submitted URL, so two sample PDPs of one host minted
            # duplicate slugs (101 groups in prod) and every
            # filter(slug=...).first() read an arbitrary member. Partial on
            # purpose: an unparseable URL yields slug="", which was legal
            # long before this constraint existed.
            models.UniqueConstraint(
                fields=["slug"], condition=~models.Q(slug=""),
                name="site_slug_unique",
            ),
        ]

    def __str__(self):
        return f"{self.slug or self.url} ({self.status})"

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    def save(self, **kwargs):
        self.url = _normalize_url(self.url)
        self.sample_url = _normalize_url(self.sample_url)
        if self.input_urls:
            self.input_urls = [_normalize_url(u) for u in self.input_urls]
        result = super().save(**kwargs)
        _sync_input_urls_file(self)
        return result


# ── Partner API (docs/specs/sync_api.yaml + async_api.yaml) ─────────────────
# The partner-facing surface: API-key auth, callback registration, and the
# event outbox. See docs/plans/api-plans-fold.md + api-plans-fold-r2.md for
# the decisions these encode.


class ApiKey(models.Model):
    """A partner's API key. Maps 1:1 to a non-superuser service-account user.

    The key itself is stored as a SHA-256 hex digest; the raw key exists only
    at creation (management command / admin) and is never recoverable. The
    `prefix` (first 8 chars) is display-only — lookups go through the hash,
    so authentication never depends on the prefix.
    """

    # FK (not OneToOne): users may hold multiple keys (max enforced at the
    # API layer: MAX_ACTIVE_KEYS) — rotation overlaps + separate keys per
    # integration. Reverse access is user.api_keys (plural).
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_keys",
    )
    prefix = models.CharField(max_length=8, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    label = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # [wave-87b] the wave-86 admin_read flag is REMOVED (migration 0061):
    # cross-user reads derive from the OWNER's superuser role only.

    def __str__(self):
        return f"{self.prefix}… ({self.user.username})"

    @staticmethod
    def hash_key(raw: str) -> str:
        import hashlib

        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class JobCallback(models.Model):
    """Per-job callback registration for the event API (async_api.yaml).

    The secret is stored RAW (fold decision 2): HMAC-SHA256 signing needs the
    raw value at every delivery attempt, so hashed storage is impossible. The
    column is never serialized by any endpoint, log line, or admin view —
    test-locked. Rotation is PATCH action=rotate (sync spec).
    """

    STATUS_ACTIVE = "active"
    STATUS_DISABLED = "disabled"
    STATUS_CHOICES = [(STATUS_ACTIVE, "Active"), (STATUS_DISABLED, "Disabled")]

    job = models.OneToOneField(
        ScrapeJob, on_delete=models.CASCADE, related_name="callback"
    )
    url = models.URLField(max_length=1000)
    secret = models.CharField(max_length=256)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    disabled_reason = models.TextField(blank=True, default="")
    last_failure = models.TextField(blank=True, default="")
    delivered_count = models.IntegerField(default=0)
    last_delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"job#{self.job_id} → {self.url} ({self.status})"


class EventOutbox(models.Model):
    """Outbox pattern for partner events (async_api.yaml, Planner B).

    Events are written in the same transaction as the state change they
    describe; a beat sweep + self-scheduled tasks deliver them as signed
    HTTPS callbacks. Doubles as the Phase-2.5 replay log (ULID cursor).
    Only jobs with created_via="api" produce rows (emit() gates).

    Lifecycle: pending → leased (locked_until) → delivered
                              ↘ pending (retry, next_attempt_at, attempts+1)
                              ↘ permanently_failed (SSRF violation / exhausted)
    """

    STATE_PENDING = "pending"
    STATE_LEASED = "leased"
    STATE_DELIVERED = "delivered"
    STATE_PERMANENTLY_FAILED = "permanently_failed"

    STATE_CHOICES = [
        (STATE_PENDING, "Pending"),
        (STATE_LEASED, "Leased"),
        (STATE_DELIVERED, "Delivered"),
        (STATE_PERMANENTLY_FAILED, "Permanently failed"),
    ]

    # ULID — lexicographically sortable, the spec's event_id format
    event_id = models.CharField(max_length=26, unique=True)
    job = models.ForeignKey(
        ScrapeJob, on_delete=models.CASCADE, related_name="outbox_events"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="outbox_events"
    )
    event_type = models.CharField(max_length=50)
    dedupe_key = models.CharField(max_length=100, blank=True, default="")
    payload = models.JSONField()
    state = models.CharField(max_length=20, choices=STATE_CHOICES, default=STATE_PENDING)
    attempts = models.IntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            # dispatcher sweep: pending/retry rows due now
            models.Index(fields=["state", "next_attempt_at"]),
        ]
        constraints = [
            # idempotent emit: (job, type, dedupe_key) unique where non-empty
            models.UniqueConstraint(
                fields=["job", "event_type", "dedupe_key"],
                name="uniq_outbox_dedupe",
                condition=~models.Q(dedupe_key=""),
            ),
        ]

    def __str__(self):
        return f"{self.event_id} job#{self.job_id} {self.event_type} ({self.state})"


# ── MCP server surface (scratch/mcp/plan_django.md §1) ──────────────────────
# Four flat entities backing the MCP tool-server build: the tool catalog, the
# token (mirrors ApiKey's hash-at-rest idiom above), the explicit enablement
# M2M, and the append-only usage audit. The FastMCP service itself lives in
# its own container (scratch/mcp/plan_architecture.md) and reaches these
# tables ONLY over the HTTP seam — nothing here knows about the service.


def _reject_sentinel_tool_name(value):
    """[mcp-dashboard W1, REV 2 sec-F4] The three enumeration sentinels
    are RESERVED for usage-audit rows: a catalog tool named exactly like
    one (the spec-legal regex accepts them) would have its REAL rows
    hidden by default and purged at 7d — silent real-usage loss.
    Call-time import keeps a single source of truth with
    ``scraper.mcp_usage`` (no circularity — that module imports this one
    at load time; the W1 suite pins the rejected set == PING_TOOL_NAMES).

    Invoked from ``McpTool.clean()`` — deliberately NOT a field
    ``validators=`` entry: Django deconstructs field validators into
    migration state, so a validators-list change generates a spurious
    ``AlterField`` migration (caught live by the D10 full gate:
    makemigrations --check wanted 0059_alter_mcptool_name). clean() runs
    at the same full_clean() enforcement boundary with zero migration
    footprint — the wave's §0 no-migrations non-goal stays intact."""
    from scraper.mcp_usage import PING_TOOL_NAMES

    if value in PING_TOOL_NAMES:
        raise ValidationError(
            "%(value)s is reserved for usage-audit enumeration rows.",
            params={"value": value},
        )


class McpTool(models.Model):
    """One MCP tool the service serves — the catalog (user requirement 1.2).

    Seeded from the frozen snapshot in ``scraper/mcp_catalog.py`` (18 partner
    rows — wave-84 appended restart_job; migration 0056 / seed_mcp_tools /
    0059) plus optional app-surface extras.
    ``description`` is CLIENT-VISIBLE: hand-vetted only — never generated
    from view docstrings — and must carry no internal URLs, hostnames, or
    implementation names (D6 leak scan). ``is_active`` is the GLOBAL kill
    switch: introspection filters on it, so an operator can revoke a leaky
    tool from EVERY token instantly, and re-seeding never touches it.
    """

    SOURCE_PARTNER = "partner"
    SOURCE_APP = "app"
    SOURCE_CHOICES = [
        (SOURCE_PARTNER, "Partner API route"),
        (SOURCE_APP, "App surface (optional)"),
    ]

    name = models.CharField(
        max_length=64,
        unique=True,
        validators=[
            RegexValidator(
                regex=r"^[a-zA-Z0-9_-]{1,64}$",
                message="Tool names must be MCP-spec legal: [a-zA-Z0-9_-] only.",
            )
        ],
        help_text="Client-visible snake_case name, e.g. check_site.",
    )
    operation_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="camelCase spec operationId when one exists (checkSite); "
        "blank for app-surface rows. Provenance anchor for the D1 "
        "derivation test.",
    )
    route = models.CharField(
        max_length=200,
        db_index=True,
        help_text='Django route pattern verbatim, e.g. jobs/<int:job_id>/cancel. '
        "Anchors the row against scraper/api/urls.py. Indexed, NOT unique — "
        "dual-method routes (jobs, extractors/<str:slug>) legitimately carry "
        "a read AND a write tool row (plan §2); name is the unique key.",
    )
    description = models.TextField(
        help_text="Client-visible — never include internal URLs, hostnames, "
        "or implementation names (leak scan)."
    )
    is_mutating = models.BooleanField(
        default=False, help_text="Feeds readOnlyHint/destructiveHint at the service."
    )
    enabled_by_default = models.BooleanField(
        default=False,
        help_text="Pre-checks new tokens' enablement in the admin add form.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="GLOBAL kill switch — introspection filters on it; the seed "
        "command never touches it.",
    )
    source = models.CharField(
        max_length=12, choices=SOURCE_CHOICES, default=SOURCE_PARTNER
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("source", "name")
        verbose_name = "MCP Tool"

    def __str__(self):
        return f"{self.name} ({self.route})"

    def clean(self):
        """[mcp-dashboard W1, sec-F4] Reject the three enumeration
        sentinel names at the full_clean() boundary — see
        ``_reject_sentinel_tool_name`` for why this is clean() and not a
        field validators= entry (migration-state footprint)."""
        super().clean()
        _reject_sentinel_tool_name(self.name)


class McpToken(models.Model):
    """An MCP-server token — mirrors :class:`ApiKey` (hash at rest, prefix
    display-only, raw shown exactly once at mint and never recoverable).

    ``raw = "mcp_" + secrets.token_urlsafe(32)``, ``prefix = raw[:8]`` (the
    ``mcp_`` prefixing keeps presentations distinct from ``pk_`` ApiKeys, and
    the separate hash table means a cross-presentation never resolves).
    Lookups ALWAYS go through :meth:`hash_key` — the prefix never
    authenticates. Paired REQUIRED-at-mint with an :class:`ApiKey` whose raw
    value is stored Fernet-encrypted in ``paired_key_secret`` under the
    DEDICATED ``MCP_PAIRING_ENCRYPTION_KEY`` — the service forwards that key
    upstream as ``X-API-Key``, so tenancy comes from the pairing, never from
    anything the client forwards.
    """

    name = models.CharField(max_length=100, blank=True, default="")
    prefix = models.CharField(max_length=8, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="mcp_tokens",
        help_text="Staff audit trail only.",
    )
    # Column nullable for migration elasticity; the admin form + save_model
    # (W2) enforce the required pairing at mint. PROTECT, not SET_NULL —
    # silently stripping tenancy from live tokens is worse than blocking.
    api_key = models.ForeignKey(
        ApiKey,
        null=True,
        on_delete=models.PROTECT,
        related_name="mcp_tokens",
        help_text="REQUIRED at mint. The paired partner key used for "
        "upstream /api/v1/* calls.",
    )
    paired_key_secret = models.TextField(
        help_text="Fernet-encrypted RAW paired ApiKey value (dedicated "
        "MCP_PAIRING_ENCRYPTION_KEY). Never serialized, never logged, never "
        "in the admin — decrypts only for the introspect response."
    )
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="Optional expiry (default: none)."
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(
        null=True, blank=True, help_text="Throttled stamp (300s) on introspection."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    enabled_tools = models.ManyToManyField(
        McpTool,
        through="McpTokenTool",
        blank=True,
        related_name="tokens",
        help_text="Per-token tool enablement (requirement 1.2).",
    )
    # [mcp-skills W2, W0 decision 1 (b1)] Per-token skill visibility. The
    # served truth is the mcp_service FILESYSTEM (other container) — this is
    # the claim source the seam intersects with the frozen manifest
    # (scraper.mcp_skills). JSONField, not a through-model: 5 static names
    # need no seed/resync apparatus (plan §2 b2 rejection). Default-ON:
    # migration 0058's AddField applied the full set to EVERY row
    # deliberately — revoked rows carry it INERT (revoked is terminal), an
    # expired-then-extended token reactivates FULL (the decided posture).
    enabled_skills = models.JSONField(
        default=full_skill_set,
        blank=True,
        help_text="Skill names enabled for this token (validated against "
        "the frozen SKILLS_MANIFEST; stale names degrade to invisible at "
        "the service-side intersection, never an error).",
    )

    class Meta:
        verbose_name = "MCP Token"

    def __str__(self):
        # Never the raw — prefix + label only.
        return f"{self.prefix}… {self.name}"

    @staticmethod
    def hash_key(raw: str) -> str:
        import hashlib

        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def is_active(self) -> bool:
        from django.utils import timezone

        return self.revoked_at is None and (
            self.expires_at is None or self.expires_at > timezone.now()
        )


class McpTokenTool(models.Model):
    """Explicit through for :attr:`McpToken.enabled_tools` — a real, auditable
    row per (token, tool) enablement rather than an implicit junction."""

    token = models.ForeignKey(McpToken, on_delete=models.CASCADE)
    tool = models.ForeignKey(
        McpTool,
        on_delete=models.CASCADE,
        help_text="Catalog row deleted → its enablement rows go with it.",
    )
    enabled_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("token", "tool")
        verbose_name = "token↔tool enablement"

    def __str__(self):
        return f"{self.token.prefix}… → {self.tool.name}"


class McpToolCall(models.Model):
    """Usage audit — one row per tools/call INCLUDING failures (user
    requirement 1.3 / D4: failing calls counted).

    PIN (plan §1.4): NO payload fields — no args, no result, no response
    body. The exact field-name set is pinned by
    ``webapp/tests/test_mcp_models_admin.py`` so no future "helpful" payload
    column can creep in. ``token`` is PROTECT — usage history blocks token
    deletion; revoke is the lifecycle. ``tool`` is deliberately NOT a FK:
    renamed/removed catalog rows and calls to unknown names must still
    record.
    """

    token = models.ForeignKey(
        McpToken, on_delete=models.PROTECT, related_name="tool_calls"
    )
    tool = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Tool NAME snapshot at call time (not a FK). '__list__' is "
        "a first-class value — a tools/list row.",
    )
    ok = models.BooleanField()
    error_class = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Coarse vocabulary: tool_error | authz_denied | "
        "upstream_error | timeout | internal. Staff-only, never "
        "client-visible.",
    )
    latency_ms = models.IntegerField(null=True, blank=True)
    call_id = models.CharField(
        max_length=128,
        blank=True,
        default="",
        db_index=True,
        help_text="JSON-RPC / request id for audit correlation.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, db_index=True, help_text="Server timestamp only."
    )

    class Meta:
        indexes = [
            models.Index(fields=("token", "-created_at")),
            models.Index(fields=("tool", "-created_at")),
        ]
        verbose_name = "MCP Tool Call"

    def __str__(self):
        return f"{self.tool}({'ok' if self.ok else 'error'}) token#{self.token_id}"


# ── MCP admin plane (scratch/mcp_admin_api/plan.md §1, W1) ────────────────────
# The operator-key credential + the append-only admin audit. The admin plane
# mounts at /api/mcp/admin/* (W2); these two models are its data half.


class OperatorKey(models.Model):
    """A bearer operator key for the MCP admin plane — mirrors
    :class:`ApiKey` (hash at rest, prefix display-only, raw shown exactly once
    at the Django-admin mint and never recoverable).

    ``raw = "opk_" + secrets.token_urlsafe(32)``, ``prefix = raw[:8]`` (the
    ``opk_`` prefixing keeps presentations distinct from ``pk_`` ApiKeys and
    ``mcp_`` tokens, and the separate hash table means a cross-presentation
    never resolves). Lookups ALWAYS go through :meth:`hash_key` — the prefix
    never authenticates.

    Bootstrap is the Django admin add form ONLY (W0 decision 8): no API path
    and no management command creates operator keys, and an operator key can
    never mint another — the privilege-escalation guard. Scope model (§2.3):
    ``self`` = self-service plane (own tokens/service users only; refuses
    superuser owners — a self-scope key owned by a superuser could only ever
    mint-refuse, so it is refused at the source); ``staff`` = global MCP
    management powers (requires ``owner.is_staff`` at every call).
    """

    SCOPE_SELF = "self"
    SCOPE_STAFF = "staff"
    SCOPE_CHOICES = [
        (SCOPE_SELF, "Self-scope (own tokens / service users only)"),
        (SCOPE_STAFF, "Staff-scope (global MCP management)"),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="operator_keys",
        help_text="The authenticated principal this key resolves to.",
    )
    name = models.CharField(max_length=100, blank=True, default="")
    prefix = models.CharField(
        max_length=8,
        db_index=True,
        help_text="Display-only (first 8 chars). NEVER authenticates — "
        "lookups go through the hash.",
    )
    key_hash = models.CharField(max_length=64, unique=True)
    scope = models.CharField(
        max_length=8,
        choices=SCOPE_CHOICES,
        default=SCOPE_SELF,
        help_text="§2.3 matrix: self = self-service plane, staff = global "
        "management powers.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="operator_keys_created",
        help_text="Staff audit trail only (admin mint surface stamps it).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Throttled stamp (300s) on the auth path.",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Operator Key"

    def __str__(self):
        # Never the raw — prefix + owner only.
        return f"{self.prefix}… ({self.owner.username})"

    @staticmethod
    def hash_key(raw: str) -> str:
        import hashlib

        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class McpAdminAudit(models.Model):
    """Append-only who/what/when for the MCP admin plane (W0 decision 4).

    PIN: READS are NEVER audited (list/get endpoints leave no row) and
    ``detail`` NEVER carries raw credential material — ``mcp_``/``pk_``/
    ``opk_`` shapes are regex-swept out of every write path and pinned by
    tests (plan §1.2 / D8-as-amended). ``action`` is the closed vocabulary
    below; ``target`` names the object as ``<model>:<id|name>`` (e.g.
    ``mcp_token:42``, ``operator_key:7``). Both FKs are SET_NULL so audit
    survives user/key deletion.
    """

    ACTION_MINT_TOKEN = "mint_token"
    ACTION_PATCH_TOKEN = "patch_token"
    ACTION_REVOKE_TOKEN = "revoke_token"
    ACTION_PATCH_TOOL = "patch_tool"
    ACTION_DEACTIVATE_TOOL = "deactivate_tool"
    ACTION_ACTIVATE_TOOL = "activate_tool"
    ACTION_RESYNC_CATALOG = "resync_catalog"
    ACTION_CHOICES = [
        (ACTION_MINT_TOKEN, "Mint MCP token pair"),
        (ACTION_PATCH_TOKEN, "Patch MCP token"),
        (ACTION_REVOKE_TOKEN, "Revoke MCP token (and paired ApiKey)"),
        (ACTION_PATCH_TOOL, "Patch catalog tool row"),
        (ACTION_DEACTIVATE_TOOL, "Deactivate tool (global kill switch)"),
        (ACTION_ACTIVATE_TOOL, "Activate tool"),
        (ACTION_RESYNC_CATALOG, "Resync tool catalog from snapshot"),
    ]

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="mcp_admin_actions",
        help_text="The operator key's owner at call time.",
    )
    operator_key = models.ForeignKey(
        OperatorKey,
        null=True,
        on_delete=models.SET_NULL,
        related_name="audit_rows",
        help_text="SET_NULL: audit survives key revocation/deactivation.",
    )
    operator_prefix = models.CharField(
        max_length=8,
        blank=True,
        default="",
        help_text="Readable snapshot after the FK nulls.",
    )
    action = models.CharField(max_length=64, choices=ACTION_CHOICES)
    target = models.CharField(
        max_length=128, help_text="e.g. mcp_token:42, mcp_tool:get_job_output."
    )
    detail = models.TextField(
        blank=True,
        default="",
        help_text="Short sanitized summary. NEVER raws (mcp_/pk_/opk_ "
        "shapes are swept out at write time).",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="Server time only. The created_at index is the field-level "
        "db_index (McpToolCall idiom); (actor, -created_at) is a Meta index.",
    )

    class Meta:
        indexes = [models.Index(fields=("actor", "-created_at"))]
        verbose_name = "MCP Admin Audit"

    def __str__(self):
        return f"{self.action} {self.target} ({self.operator_prefix}…)"


class ProbeCache(models.Model):
    domain = models.CharField(max_length=253, unique=True, db_index=True)
    method = models.CharField(max_length=50)
    needs_akamai_bypass = models.BooleanField(default=False)
    captcha_detected = models.BooleanField(default=False)
    cached_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-cached_at"]
        verbose_name = "Probe Cache"
        verbose_name_plural = "Probe Cache"

    def __str__(self):
        return f"{self.domain} ({self.method})"

    @property
    def is_expired(self):
        from datetime import timedelta

        from django.utils import timezone

        return timezone.now() > self.cached_at + timedelta(hours=4)


class AgentPlayground(models.Model):
    """Tracks individual agent runs from the Agent Playground UI.

    Allows testing agents in isolation without creating a ScrapeJob or
    running the full graph workflow.
    """

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_RUNNING, "Running"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    ]

    # Playable playground agents — every entry MUST resolve in
    # AGENT_PROMPT_MAP (webapp/agents/subagents.py): the dispatch is a bare
    # dict index, so a choice outside the map KeyErrors the run. The old
    # browser_traverse (never wired anywhere) and scraper_analyzer (dropped
    # from the map when the node went deterministic, a66e33f) were removed
    # here [wave-68-bonus]; the invariant is pinned by
    # tests/test_playground_agent_choices.py.
    AGENT_CHOICES = [
        ("site_analyzer", "Site Analyzer"),
        ("nav_skill_review", "Navigation Skill Review"),
        ("product_analyzer", "Product Analyzer"),
        ("code_writer", "Code Writer"),
        ("code_tester", "Code Tester"),
        ("cleanup", "Cleanup"),
    ]

    @classmethod
    def playable_agents(cls) -> list[str]:
        """Choices that can actually dispatch = entries resolving in
        AGENT_PROMPT_MAP. Computed rather than assumed, so any future drift
        between this list and the dispatch map fails safe at the guards
        (views POST + run_agent_task) instead of KeyErroring a run."""
        from agents.subagents import AGENT_PROMPT_MAP

        return [
            name for name, _label in cls.AGENT_CHOICES if name in AGENT_PROMPT_MAP
        ]

    agent_name = models.CharField(max_length=50, choices=AGENT_CHOICES)
    prompt = models.TextField(help_text="Custom prompt for the agent")
    url = models.CharField(
        max_length=500, blank=True, default="", help_text="Target URL (optional)"
    )
    search_criteria = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Search criteria for navigation agents (optional)"
    )
    site_slug = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Site slug for workspace scoping",
    )
    celery_task_id = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    output_summary = models.TextField(blank=True, default="")
    output_artifacts = models.JSONField(
        default=list, blank=True, help_text="Files written by the agent"
    )
    tool_call_count = models.IntegerField(default=0)
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Agent Playground Run"
        verbose_name_plural = "Agent Playground"

    def __str__(self):
        return f"#{self.id} {self.agent_name} ({self.status})"


# ─────────────────────────────────────────────────────────────────────────────
# Close pending approvals when a job reaches a terminal state.
#
# A job that ends (completed/failed/cancelled/blocked) can no longer act on its
# open approvals — leaving them "pending" pollutes the approval queue with ghost
# entries.  This generic post_save hook closes them so the queue only shows
# approvals that are genuinely actionable (i.e. on waiting_approval jobs).
# Idempotent: only ever touches status=pending rows.  [goal: human-interaction]
# ─────────────────────────────────────────────────────────────────────────────
from django.db.models.signals import post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402

_TERMINAL_JOB_STATUSES = frozenset({
    ScrapeJob.STATUS_COMPLETED,
    ScrapeJob.STATUS_FAILED,
    ScrapeJob.STATUS_CANCELLED,
    ScrapeJob.STATUS_CAPTCHA_BLOCKED,
    ScrapeJob.STATUS_AKAMAI_BLOCKED,
})


@receiver(post_save, sender=ScrapeJob)
def _close_open_approvals_on_terminal_job(sender, instance: "ScrapeJob", **kwargs):
    """Supersede any still-pending approvals the moment a job ends."""
    if instance.status not in _TERMINAL_JOB_STATUSES:
        return
    open_approvals = instance.approvals.filter(status=Approval.STATUS_PENDING)
    if not open_approvals.exists():
        return
    import logging as _logging

    from django.utils import timezone

    count = open_approvals.count()
    open_approvals.update(
        status=Approval.STATUS_SUPERSEDED,
        resolved_at=timezone.now(),
    )
    _logging.getLogger("scraper.models").info(
        "Job %s: superseded %d open approval(s) (job ended: %s)",
        instance.id, count, instance.status,
    )


class JobListing(models.Model):
    """A single scraped job listing, stored for the jobs dashboard.

    Populated by the `store_job_listings` graph node (post-completion, non-breaking)
    from the output JSON of job_navigation / job_posting scrapes. Enables the
    dashboard to show "all jobs posted in the last N days" across all sites without
    re-reading JSON files.
    """

    # Identity + source
    scrape_job = models.ForeignKey(
        ScrapeJob, on_delete=models.CASCADE, related_name="listings", null=True, blank=True
    )
    site = models.ForeignKey(
        Site, null=True, blank=True, on_delete=models.SET_NULL, related_name="listings"
    )
    site_name = models.CharField(max_length=200, blank=True, default="")
    site_slug = models.CharField(max_length=200, blank=True, default="")
    url = models.URLField(max_length=1000, blank=True, default="")
    job_source_id = models.CharField(max_length=200, blank=True, default="")

    # Core fields (from content_types JOB_FIELDS)
    title = models.CharField(max_length=500, blank=True, default="")
    company = models.CharField(max_length=300, blank=True, default="")
    location = models.CharField(max_length=300, blank=True, default="")
    description = models.TextField(blank=True, default="")
    salary = models.CharField(max_length=300, blank=True, default="")
    job_type = models.CharField(max_length=100, blank=True, default="")
    employment_type = models.CharField(max_length=100, blank=True, default="")

    # Date filtering (the key field for the dashboard)
    posted_date = models.DateField(null=True, blank=True, db_index=True)
    date_posted_reliable = models.BooleanField(default=True)
    valid_through = models.DateField(null=True, blank=True)

    # Extra fields (flexible — store any site-specific fields not covered above)
    extra_data = models.JSONField(default=dict, blank=True)

    # Metadata — scraped_at is auto_now_add (fires on INSERT only), so it
    # IS first_seen_at (the first scrape run that discovered this job). It
    # survives update_or_create (auto_now_add is INSERT-only). The system's
    # authoritative freshness signal when posted_date is unreliable.
    scraped_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-scraped_at", "-posted_date"]
        indexes = [
            models.Index(fields=["posted_date"]),
            models.Index(fields=["company"]),
            models.Index(fields=["location"]),
            models.Index(fields=["site_slug"]),
        ]

    def __str__(self):
        return f"{self.title} @ {self.company} ({self.posted_date})"



class MaintenanceLock(models.Model):
    """Singleton (pk=1): when ``enabled``, ``dispatch_scrape_job`` refuses to
    publish new scrape tasks — rows keep the "never dispatched" signature
    (PENDING + celery_task_id="") until an admin lifts the lock, at which
    point ``resume_maintenance_held_jobs`` drains everything that queued up.

    DB-backed on purpose: the flag must survive Railway deploys (the whole
    point is holding work across a deploy window). Enforced at the single
    choke point every dispatch site already routes through [wave-15 1.0].
    """
    enabled = models.BooleanField(default=False)
    reason = models.CharField(max_length=200, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="maintenance_locks",
    )

    class Meta:
        app_label = "scraper"
        verbose_name = "Maintenance Lock"

    def __str__(self):
        return f"maintenance {'ON' if self.enabled else 'off'} ({self.reason or 'no reason'})"

    @classmethod
    def load(cls) -> "MaintenanceLock":
        return cls.objects.get_or_create(pk=1)[0]

    @classmethod
    def is_enabled(cls) -> bool:
        return cls.load().enabled


class MaintenanceLockEvent(models.Model):
    """[wave-24 W24-8] Append-only audit row, one per maintenance-lock toggle.

    The singleton can only remember its LATEST flip — on 2026-09-07 a lift
    overwrote ``updated_by``/``reason`` before anyone captured who had enabled
    the lock 34 minutes earlier. Every POST to /intake/maintenance/ appends one
    of these BEFORE mutating the singleton, so authorship survives every
    subsequent flip. Rows are never updated.
    """
    enabled = models.BooleanField()
    reason = models.CharField(max_length=200, blank=True, default="")
    # FK to the singleton purely for the admin inline history — there is
    # exactly one lock (pk=1), so this is always that row.
    lock = models.ForeignKey(
        MaintenanceLock, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="events",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="maintenance_lock_events",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "scraper"
        ordering = ["-created_at", "-id"]
        verbose_name = "Maintenance Lock Event"

    def __str__(self):
        actor = self.updated_by.username if self.updated_by_id else "unknown"
        return f"{'enable' if self.enabled else 'lift'} by {actor} at {self.created_at:%Y-%m-%d %H:%M}"


# [wave-68] The configurable LLM consumers: the 8 react-agent prompt stems
# plus the two utility keys. LITERAL frozenset — this module must not import
# agents.* at module level (Django loads models before the agent graph is
# safe to import; subagents.py likewise imports scraper.models at function
# level only). Sync against AGENT_PROMPT_MAP is pinned by
# tests/test_wave68_model_config.py via a function-level import.
AGENT_MODEL_REGISTRY = frozenset({
    "site-analyzer",
    "product-analyzer",
    "nav-skill-review",
    "code-writer",
    "code-tester",
    "cleanup",
    "skill-learner",
    "dagster-converter",
    "field-map",
    "utility-small",
})


def agent_model_choices():
    """Callable choices over AGENT_MODEL_REGISTRY — new registry keys are
    picked up by admin forms without touching migration state (Django 5
    serializes the callable by reference, not its value)."""
    return [(k, k) for k in sorted(AGENT_MODEL_REGISTRY)]


class ModelCredential(models.Model):
    """A provider API key, encrypted at rest (user spec, 2026-10-20: "keys
    in DB, but encrypt it … decrypt key can be env variable which backend
    gets").

    ``encrypted_key`` is a Fernet token; the key material lives in the
    ``MODEL_CONFIG_ENCRYPTION_KEY`` env var (see ``scraper.crypto`` — fail
    closed, no derived fallback). ``key_hint`` is last-4 only, set at save
    time for masked display. Plaintext never touches a model field.
    Optionally referenced by :class:`ModelConfig` rows.
    """

    name = models.CharField(max_length=100, unique=True)
    provider = models.CharField(
        max_length=100, blank=True, default="",
        help_text="Optional label, e.g. zai, openrouter, litellm.",
    )
    encrypted_key = models.BinaryField()
    key_hint = models.CharField(
        max_length=40, blank=True, default="",
        help_text="Masked display (last 4). Set at save time; never the key.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "scraper"
        ordering = ["name"]
        verbose_name = "Model Credential"

    def __str__(self):
        return self.name


class ModelConfig(models.Model):
    """A callable model: id + its OWN URL + optional credential.

    There is NO default/global endpoint: every row names the ``base_url`` it
    is called at, and ``model_id`` is the EXACT id that URL expects, typed
    verbatim (e.g. ``openrouter/z-ai/glm-5.3-flash`` behind the LiteLLM
    proxy, ``glm-5.3`` at Z.AI direct). ``runtime_model`` is that bare id —
    no routing prefix is ever prepended; ``agents.llm`` routes the id to the
    row's own URL. ``credential`` is optional — blank → the env
    ``LITELLM_API_KEY`` (the env-key fallback is deliberate; only the URL
    default was removed).

    ``AgentModelConfig.model`` stays the single runtime string the pipeline
    reads (``agents.llm.resolve_agent_model`` is untouched) — selecting a
    model mirrors ``runtime_model`` into the linked agent rows (denormalized
    on purpose; a deleted row leaves the last mirrored string behind as a
    manual fallback).
    """

    name = models.CharField(
        max_length=100, unique=True,
        help_text="Display name, e.g. GLM 5.3 flash.",
    )
    model_id = models.CharField(
        max_length=200,
        help_text="Exact model id this URL expects, sent verbatim — e.g. "
        "openrouter/z-ai/glm-5.3-flash behind the LiteLLM proxy, glm-5.3 "
        "at Z.AI direct.",
    )
    base_url = models.CharField(
        max_length=300,
        help_text="REQUIRED — the API URL this model is called at, e.g. "
        "https://llm.johnjf.xyz/v1 or https://api.z.ai/api/coding/paas/v4. "
        "There is no default URL.",
    )
    credential = models.ForeignKey(
        "ModelCredential", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="models",
        help_text="Optional. Blank → the env LITELLM_API_KEY.",
    )
    is_active = models.BooleanField(default=True)
    last_tests = models.JSONField(
        default=dict, blank=True,
        help_text="Latest Test-button results: {kind: {ok, detail, at, ms}}.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "scraper"
        ordering = ["name"]
        verbose_name = "Model"

    def __str__(self):
        return self.name

    @property
    def runtime_model(self) -> str:
        """The exact string handed to get_llm: the model_id verbatim."""
        return self.model_id

    def clean(self):
        if not self.model_id or self.model_id.split() != [self.model_id]:
            raise ValidationError(
                {"model_id": "Model id must not contain whitespace."}
            )
        if self.base_url:
            self.base_url = self.base_url.rstrip("/")
            if self.base_url.split() != [self.base_url]:
                raise ValidationError(
                    {"base_url": "Base URL must not contain whitespace."}
                )
        # "litellm/" (any configured prefix) is the pipeline's reserved
        # routing marker — legacy mirrored strings start with it, so it can
        # never be a real model id typed by the admin.
        raw = getattr(settings, "LITELLM_MODEL_PREFIXES", "litellm/")
        prefixes = raw.split(",") if isinstance(raw, str) else list(raw)
        for p in (x.strip() for x in prefixes):
            if p and self.model_id.startswith(p):
                raise ValidationError(
                    {"model_id": f"Store the id WITHOUT the '{p}' routing "
                     "prefix — the id is sent to this row's URL verbatim."}
                )

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Refresh the denormalized mirror on linked agent rows so the string
        # the pipeline reads always matches this model's runtime id.
        mirrored = self.runtime_model
        for row in self.agent_configs.all():
            if row.model != mirrored:
                row.model = mirrored
                row.save(update_fields=["model", "updated_at"])


class AgentModelConfig(models.Model):
    """Per-agent LLM model override, editable in Django admin, no restart.

    Resolution happens at agent-build time (``agents.resolve_agent_model``,
    called fresh on every build — agents are built per node-run, so an admin
    flip is effective at the next phase). The read is deliberately UNCached:
    no ``django.core.cache`` (LocMem is per-process — the micro-lane
    heartbeat bug class, wave-68-bonus) and no select_for_update (single-row
    read vs single-row UPDATE; Postgres MVCC + READ COMMITTED make torn
    reads impossible). Blank ``model`` or ``enabled=False`` → resolution
    follows the env (current setup stays visible as the default posture).
    """

    agent = models.CharField(max_length=64, unique=True, choices=agent_model_choices)
    # The exact string handed to get_llm: plain ("glm-5-turbo") or
    # LiteLLM-prefixed ("litellm/openrouter/deepseek/deepseek-v4.1-flash").
    # Auto-mirrored from ``model_ref`` when one is selected — callers using
    # save(update_fields=[...]) must include "model" for the mirror to land.
    model = models.CharField(max_length=200, blank=True, default="")
    # Registry link (Model Config section, 2026-10-20 reshape): pick a
    # registered Model (which carries its URL + credential) instead of
    # typing raw strings. SET_NULL leaves the last mirrored string behind
    # as a manual fallback.
    model_ref = models.ForeignKey(
        "ModelConfig", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="agent_configs",
    )
    enabled = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="agent_model_configs",
    )

    class Meta:
        app_label = "scraper"
        ordering = ["agent"]
        verbose_name = "Agent Model Config"
        verbose_name_plural = "Agent Model Configs"

    def __str__(self):
        return f"{self.agent}: {self.model or '(env)'}{' [on]' if self.enabled else ' [off]'}"

    def clean(self):
        # The [MODEL] telemetry row is parsed by whitespace-splitting; a
        # model id containing whitespace would poison every downstream
        # parse. Reject at the form layer (admin), not save().
        if self.model and self.model.split() != [self.model]:
            raise ValidationError(
                {"model": "Model id must not contain whitespace."}
            )

    def save(self, *args, **kwargs):
        if self.model_ref_id:
            self.model = self.model_ref.runtime_model
        super().save(*args, **kwargs)


class TeamsWebhook(models.Model):
    """[wave-89] An MS Teams incoming-webhook destination for platform cards.

    The URL is a CAPABILITY SECRET — anyone holding it can post to the
    channel (owner-validated Power Automate workflow URL, and the legacy O365
    connector shape behaves the same). Rules enforced across admin/tasks:
    the full URL is never rendered on any GET (``masked_url`` only), never
    logged, never stored in TeamsDeliveryLog; rotation happens through the
    admin's optional ``new_url`` field (blank = keep). Per-event toggles
    default True — the owner opts OUT per card type, not in.
    """

    MASK_PREFIX = 16
    MASK_SUFFIX = 6

    name = models.CharField(max_length=100)
    url = models.CharField(max_length=1000)
    enabled = models.BooleanField(default=True)
    notify_maintenance = models.BooleanField(default=True)
    notify_daily_digest = models.BooleanField(default=True)
    notify_health = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Teams Webhook"

    def __str__(self):
        return self.name

    @property
    def masked_url(self) -> str:
        """prefix…suffix — the ONLY representation any surface may show."""
        if len(self.url) <= self.MASK_PREFIX + self.MASK_SUFFIX:
            return "…"
        return f"{self.url[:self.MASK_PREFIX]}…{self.url[-self.MASK_SUFFIX:]}"


class TeamsDeliveryLog(models.Model):
    """[wave-89] One row per webhook POST attempt (admin debugging aid).

    Deliberately LEAN and CLOSED (McpToolCall precedent): webhook FK, kind,
    ok, coarse error_class, created_at. No URL, no card payload — the
    envelope content is reconstructible from the card builders, and the URL
    must never land in a second table. Purged by
    ``retention._purge_teams_delivery_log`` (default 30d).
    """

    KIND_MAINTENANCE = "maintenance"
    KIND_DAILY_DIGEST = "daily_digest"
    KIND_HEALTH = "health"
    KIND_CHOICES = [
        (KIND_MAINTENANCE, "Maintenance"),
        (KIND_DAILY_DIGEST, "Daily Digest"),
        (KIND_HEALTH, "Hourly Health"),
    ]

    webhook = models.ForeignKey(
        TeamsWebhook, on_delete=models.CASCADE, related_name="deliveries"
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    ok = models.BooleanField()
    error_class = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Teams Delivery Log"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.webhook_id}/{self.kind}:{'ok' if self.ok else self.error_class}"
