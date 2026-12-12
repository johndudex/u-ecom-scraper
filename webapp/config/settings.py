from pathlib import Path

from celery.schedules import crontab
from decouple import config

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config("SECRET_KEY", default="dev-secret-key-change-in-production")
DEBUG = config("DEBUG", default=False)
DEBUG_AUTO_LOGIN = config("DEBUG_AUTO_LOGIN", default=False)

ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="*").split(",")

# Railway / reverse-proxy TLS. Railway terminates TLS at the proxy; Django sees
# HTTP. Without SECURE_PROXY_SSL_HEADER, request.is_secure() is always False →
# CSRF origin checks fail on every POST (login, job submit, approval) → 403.
# Gated on DEBUG so local dev (HTTP, no proxy) is unaffected.
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = config("SECURE_SSL_REDIRECT", default=True, cast=bool)

# CSRF — REQUIRED on Railway. Without CSRF_TRUSTED_ORIGINS, every form POST
# (which is ALL views — @login_required) returns 403 Forbidden because Django
# 5.x compares the Origin header against this list and ALLOWED_HOSTS does NOT
# auto-populate it (that mapping was removed in Django 4.0). Set to your Railway
# domain(s): https://yourapp.up.railway.app,https://custom.com
_csrf_origins = [o.strip() for o in config("CSRF_TRUSTED_ORIGINS", default="").split(",") if o.strip()]
if _csrf_origins:
    CSRF_TRUSTED_ORIGINS = _csrf_origins

# Cookie safety on TLS (opt-in — local HTTP dev stays unsecured)
SESSION_COOKIE_SECURE = config("SESSION_COOKIE_SECURE", default=not DEBUG, cast=bool)
CSRF_COOKIE_SECURE = config("CSRF_COOKIE_SECURE", default=not DEBUG, cast=bool)

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "scraper",
    "django_celery_beat",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "config.middleware.DebugAutoLoginMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "scraper" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "scraper.context_processors.dashboard_stats",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": config("DB_NAME", default="scraper"),
        "USER": config("DB_USER", default="scraper"),
        "PASSWORD": config("DB_PASSWORD", default="scraper"),
        "HOST": config("DB_HOST", default="localhost"),
        "PORT": config("DB_PORT", default="5432"),
        # F4: long-lived celery workers kept using connections the postmaster
        # had killed (postgres OOM restarts) — CONN_MAX_AGE keeps a connection
        # reusable across tasks and CONN_HEALTH_CHECKS pings it before each
        # checkout, replacing it when stale. (Celery skips the request-cycle
        # close_old_connections, so the health check is the load-bearing half.)
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}

# PgBouncer transaction-pooling friendly settings (Django 5.1+). Opt-in via
# DB_USE_PGBOUNCER=true on Railway (managed Postgres with PgBouncer enabled).
if config("DB_USE_PGBOUNCER", default=False, cast=bool):
    DATABASES["default"]["CONN_MAX_AGE"] = None  # persistent connections
    DATABASES["default"]["CONN_HEALTH_CHECKS"] = True
    DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = True

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REDIS_URL = config("REDIS_URL", default="redis://localhost:6379/0")
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
# [wave-90] DatabaseScheduler syncs last_run_at to the DB every beat_sync_every
# seconds (default 180). 30s keeps the DB within one fastest-period tick so the
# beat health check reads near-real-time staleness (the check's grace also
# absorbs the lag — views.BEAT_SCHEDULER_SYNC_LAG_SECONDS — belt and braces).
CELERY_BEAT_SYNC_EVERY = 30
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Explicit (Celery 5.0+ defaults True; make it loud so a future version flip
# doesn't break Railway's parallel-startup where the worker boots before Redis).
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
# Phase 3 (Per-Phase Execution Contract) — worker recycling. Reclaims leaked
# memory (abandoned threads, large contexts, aya's 26K-record parse) by warm-
# recycling the worker after a task if its RSS exceeds the ceiling, or after N
# tasks. Warm recycle = finish the current task, THEN recycle → no task loss,
# so acks_late is NOT required for this.
#
# [jobs 79/80] GEOMETRY: warm recycle can only fire BETWEEN tasks — it cannot
# intervene mid-task. With concurrency=2 the old 2.5g ceiling allowed
# 2 × 2.5g = 5g against the container's 3g mem_limit, so two long-lived tasks
# crossing the container limit together produced a near-simultaneous double
# child SIGKILL (jobs 79/80 died within 320 ms of each other at 14:00:01).
# 1.2g per child × 2 = 2.4g leaves the parent + headroom under 3g, and the
# (warm, lossless) recycle now fires before the kernel has to.
#
# [wave-96 A1b] PROD GEOMETRY — the 2 GB Railway container basis CORRECTS the
# jobs-79/80 framing above, which assumed the local compose 3g mem_limit
# (docs/railway-memory-optimization-review.md:39, :55, :100 — peaked 1.67/2 GB
# once in a week; the Dec-09/10 OOM RCAs ARE that multi-child peak arriving
# daily). The knob only protects prod if concurrency × ceiling + parent fits
# UNDER the kernel limit — otherwise the OOM-killer intervenes first:
#   --concurrency=3 (old Railway startCommand): 3 × 850 MB = 2550 MB + parent
#     ≈ 2.7-2.8 GB > 2 GB — the knob structurally cannot fire first, so 850 MB
#     alone does NOT fix prod geometry.
#   --concurrency=2 (REQUIRED PAIRED change, one atomic geometry change):
#     2 × 850 MB = 1700 MB + parent ≈ 1.85-1.95 GB < 2 GB — knob-first holds
#     (~50-150 MB headroom).
#   keeping concurrency 3 would need per-child ≤ (2048 − 200 parent − ~80
#     headroom)/3 ≈ 580-590 MB, which binds on nearly every scrape task
#     (observed child RSS reaches 1.2 GB+) → fork-bomb recycles at every
#     task boundary. RECOMMENDED AGAINST as first choice; viable only if the
#     live cgroup read verifies the limit is ≥3 GB.
# Rollback: CELERY_WORKER_MAX_MEMORY_PER_CHILD=1228800 env + concurrency back
# to 3. Cost when the ceiling fires: a fork at a task boundary; job state
# lives in postgres checkpoints/workspace, nothing is lost.
CELERY_WORKER_MAX_MEMORY_PER_CHILD = config(
    "CELERY_WORKER_MAX_MEMORY_PER_CHILD", default=870400, cast=int
)
CELERY_WORKER_MAX_TASKS_PER_CHILD = config(
    "CELERY_WORKER_MAX_TASKS_PER_CHILD", default=10, cast=int
)
# acks_late (at-least-once delivery) — DEFAULT OFF. Enabling changes delivery
# semantics: a hard-crashed/lost worker's task is redelivered. Correct ONLY with
# the cleanup_stuck_jobs "mark FAILED before revoke" reorder (so the dedup guard
# lets the redelivery resume from the langgraph checkpoint) + idempotent side
# effects. Keep off until that path is regression-verified; flip per-deploy.
CELERY_TASK_ACKS_LATE = config("CELERY_TASK_ACKS_LATE", default=False, cast=bool)
CELERY_TASK_REJECT_ON_WORKER_LOST = config(
    "CELERY_TASK_REJECT_ON_WORKER_LOST", default=False, cast=bool
)
# [wave-42b] Fair scheduling: celery's default prefetch_multiplier=4 pins up to
# 4 tasks per child process AT RECEIPT. With 20-40 min scrape tasks, tasks
# pinned to a busy child wait behind it while freshly published (newer) jobs
# flow to a freed child — jobs added later visibly ran before earlier queued
# ones (prod RCA 2026-09-25). prefetch=1 makes the pool pull one task per free
# slot, so execution order tracks submission order. The prefetch buffer buys
# nothing for tasks this long; broker round-trip cost is negligible.
CELERY_WORKER_PREFETCH_MULTIPLIER = config(
    "CELERY_WORKER_PREFETCH_MULTIPLIER", default=1, cast=int
)
# [wave-22 A1] Process-level deadline for run_scrape_task. tasks.py bakes
# these into the @shared_task decorator at import time; before wave-22 the
# attributes were never defined here, so the documented "tune via settings"
# knob was silently dead and the 3h getattr default was the only value ever
# in force (prod jobs 365/370/371/372 all died SoftTimeLimitExceeded at 3h).
# Defaults clear the full legal pipeline: EXECUTION_MAX_TIMEOUT (9600) +
# worst observed pre-exec (~2700: probe ladder + 3-4 LLM phases + tester)
# + finalize grace (360) = 12660 < 12960; hard = soft + 360 finalize window.
CELERY_TASK_SOFT_TIME_LIMIT = config(
    "CELERY_TASK_SOFT_TIME_LIMIT", default=12960, cast=int
)
CELERY_TASK_TIME_LIMIT = config("CELERY_TASK_TIME_LIMIT", default=13320, cast=int)
# [wave-22 D3] deploy identity — /api/version/ reads these so "what does prod
# run" is one authenticated GET (Railway injects the commit SHA; celery.py
# already consumes the same variable).
RAILWAY_GIT_COMMIT_SHA = config("RAILWAY_GIT_COMMIT_SHA", default="")
WAVE_TAG = config("WAVE_TAG", default="")
WAVE_BRANCH = config("WAVE_BRANCH", default="")
WAVE_BUILT_AT = config("WAVE_BUILT_AT", default="")
CELERY_BEAT_SCHEDULE = {
    "cleanup-stuck-jobs": {
        "task": "scraper.tasks.cleanup_stuck_jobs",
        "schedule": 300.0,
    },
    # [wave-15 1.2] Recover never-dispatched PENDING rows (keystone signature:
    # celery_task_id=""). [wave-88] default ON (precondition met: every
    # dispatch site stamps before publish) — scheduled BEFORE schedule-next-site
    # so a recovered row is visible to the same-site serializer in the same tick.
    "redispatch-abandoned-pending": {
        "task": "scraper.tasks.redispatch_abandoned_pending",
        "schedule": 300.0,
    },
    "schedule-next-site": {
        "task": "scraper.tasks.schedule_next_site",
        "schedule": 300.0,
    },
    "stuck-approved-watchdog": {
        "task": "scraper.tasks.redispatch_stuck_approved_interrupts",
        "schedule": 300.0,
    },
    # [wave-16 B3] Dependency-park resumer: poll browser_service /health and
    # re-dispatch parked jobs once it recovers. 120s cadence × batch 3 — the
    # 3-slot scrape pool can't absorb more anyway. Kill-switch:
    # BROWSER_RESUME_ENABLED=0 (off by default would strand parked jobs).
    "resume-browser-unavailable": {
        "task": "scraper.tasks.resume_browser_unavailable_jobs",
        "schedule": 120.0,
    },
    # [wave-53 candidate 10] Provider-dead park resumer: flips rows parked on
    # a provider Connection/429 episode back to PENDING after 25 min and
    # re-dispatches through the normal entry (preserved probe/traverse work).
    # Cap 2 re-drives, then the resumer finalizes FAILED honestly. 120s tick;
    # the delay gate is per-row so a tight tick costs nothing.
    "resume-provider-dead": {
        "task": "scraper.tasks.resume_provider_dead_jobs",
        "schedule": 120.0,
    },
    # [wave-67 Q4] Admission-park wall re-probe (park-not-kill): cheap
    # single-rung re-probe per tick, auto-promote on any method success,
    # honest FAILED at the 24h TTL, one canary re-probe of the most recently
    # completed host per tick (the measured false-positive guard).
    "resume-parked-jobs": {
        "task": "scraper.tasks.resume_parked_jobs",
        "schedule": 900.0,
    },
    # Partner event delivery (async_api.yaml): 30s sweep drives the < 1m
    # backoff legs + lost-task recovery; >= 1m legs self-schedule exact.
    "dispatch-pending-callbacks": {
        "task": "scraper.events.reconciler.dispatch_pending_callbacks",
        "schedule": 30.0,
    },
    # [wave-35] Daily retention purge — langgraph checkpoint_* + log tables
    # behind dead-end jobs (anchored on completed_at since wave-55; parked/
    # resumable statuses never). Off-peak single daily run; rides the events
    # pool (see CELERY_TASK_ROUTES). Kill-switch: RETENTION_ENABLED=0.
    "purge-retention": {
        "task": "scraper.tasks.purge_retention",
        "schedule": crontab(hour=3, minute=17),
    },
    # [wave-55 H13] Same windows, own entry: the workspace tombstone sweep
    # reads the FS under PROJECT_ROOT, and only celery-worker holds the volume
    # the tombstones are written to (events' workspace is a frozen snapshot —
    # trash_entries_purged was 0 on every prod send since wave-40 T11).
    # Scheduled after the DB purge so the two reports never interleave.
    "sweep-workspace-trash": {
        "task": "scraper.retention.sweep_workspace_trash",
        "schedule": crontab(hour=3, minute=43),
    },
    # [wave-89] MS Teams daily digest — 13:30 UTC = 19:00 IST (Railway runs
    # UTC; CELERY_TIMEZONE=UTC). Last-24h job stats to every webhook opted in
    # (notify_daily_digest). Webhooks are DB-configured (TeamsWebhook) — no
    # env vars; a day with zero configured webhooks makes this a no-op.
    "teams-daily-digest": {
        "task": "scraper.tasks.teams_daily_digest",
        "schedule": crontab(hour=13, minute=30),
    },
    # [wave-89] Hourly Teams health card — reuses the /api/health/ check
    # FUNCTIONS in-process (never HTTP-to-self). 60-min cadence.
    "teams-hourly-health": {
        "task": "scraper.tasks.teams_hourly_health",
        "schedule": 3600.0,
    },
}

# [wave-35] Retention windows (scraper/retention.py). Defaults match the
# 2026-09-16 manual console purge that reclaimed prod postgres from 25GB —
# failed/cancelled have no future, completed is kept a quarter for history.
# [railway-db-offload D2, 2026-11-11] completed window 90d -> 30d: the purge
# now ARCHIVES failed-job checkpoints to File-Master before deleting
# (RETENTION_ARCHIVE_ENABLED), so the short window gives nothing up.
RETENTION_ENABLED = config("RETENTION_ENABLED", default=True, cast=bool)
RETENTION_DAYS_FAILED = config("RETENTION_DAYS_FAILED", default=7, cast=int)
RETENTION_DAYS_COMPLETED = config("RETENTION_DAYS_COMPLETED", default=30, cast=int)
# [railway-db-offload P2] Archive failed-job checkpoint rows to File-Master
# (NDJSON+gzip, checkpoints/{job_id}-job-{job_id}.ndjson.gz) before the purge
# deletes them. Kill-switch: RETENTION_ARCHIVE_ENABLED=0. A job whose raw
# archive payload exceeds RETENTION_ARCHIVE_CAP_MB skips archiving but is
# still purged — disk safety outranks archival completeness (FM budget
# approved ~15 GB, 2026-11-11).
RETENTION_ARCHIVE_ENABLED = config(
    "RETENTION_ARCHIVE_ENABLED", default=True, cast=bool
)
RETENTION_ARCHIVE_CAP_MB = config("RETENTION_ARCHIVE_CAP_MB", default=200, cast=int)
# [wave-95] Bound on the STAGED compressed archive file (the on-disk gzip
# the streaming archiver writes before uploading). The raw cap above counts
# uncompressed bytes mid-stream; this one counts the compressed stage after
# gzip closes. 0 = reuse RETENTION_ARCHIVE_CAP_MB. Over the bound the job
# skips archiving (same "over_cap" disposition as the raw cap: purged
# unarchived, disk safety outranks archival completeness). NOTE: this bound
# narrows archival coverage INDEPENDENTLY of RETENTION_ARCHIVE_CAP_MB —
# raising the raw cap alone is silently defeated (staged > bound → over_cap
# → unarchived deletion); raise BOTH envs together to widen coverage.
# Rollback/widen dial: lower it (or set 0) to tie the bound to the raw cap.
RETENTION_ARCHIVE_STAGE_MAX_MB = config(
    "RETENTION_ARCHIVE_STAGE_MAX_MB", default=128, cast=int
)
# [railway-db-offload P1] Beat-side VACUUM FULL hook (purge_retention tail):
# after a successful sweep, if no non-terminal job exists, the database is
# over RETENTION_RECLAIM_MIN_GB and a table's dead-tuple share clears 20%,
# rewrite that table to reclaim the dead-tuple high-water mark (deleting
# rows alone never returns disk). Kill-switch: RETENTION_RECLAIM_AUTO=0.
# A job starting mid-vacuum waits on the exclusive lock (retries) rather
# than failing — approved risk, docs/plans/railway-db-offload-plan.md §6.
RETENTION_RECLAIM_AUTO = config("RETENTION_RECLAIM_AUTO", default=True, cast=bool)
RETENTION_RECLAIM_MIN_GB = config("RETENTION_RECLAIM_MIN_GB", default=8, cast=int)
# [wave-95] Quiet-coast dial for the beat-side reclaim (tri-state).
# -1 = strict legacy coast: any blocking job skips the run entirely
# (byte-identical rollback to the pre-wave-95 behavior — no wait, no
# headroom ceiling). 0 = never wait, proceed immediately. N > 0 = poll the
# coast (checkpoint-WRITING statuses only: pending/running/waiting_approval;
# the parked statuses write nothing while parked) for up to N minutes, then
# PROCEED ANYWAY — the ACCESS EXCLUSIVE lock makes a starting writer wait,
# not fail (same approved risk as above). Rollback dial: -1 (or gate #1
# RETENTION_RECLAIM_AUTO=0).
RETENTION_RECLAIM_MAX_WAIT_MINUTES = config(
    "RETENTION_RECLAIM_MAX_WAIT_MINUTES", default=15, cast=int
)
# [wave-95] Pre-vacuum headroom ceiling, applied PER CANDIDATE: a trio table
# is rewritten only when pg_database_size + ITS OWN pg_total_relation_size
# fits under the ceiling; over-ceiling names are reported in
# reclaim["tables_dropped_over_ceiling"] and the hard skip
# db_over_ceiling:... fires only when NO candidate fits. 0/negative
# disables in place. This is a DB-visible PROXY only — SQL cannot see the
# Railway host volume's free space — so derive it from the volume size
# (default 64 GiB = 80% of the current 80 GB volume; raise it only after a
# volume expansion). Runbook: docs/plans/wave95-db-shrink-plan.md §6.
RETENTION_RECLAIM_DB_CEILING_GB = config(
    "RETENTION_RECLAIM_DB_CEILING_GB", default=64, cast=int
)
# [checkpoint-diet] Completed/cancelled jobs' langgraph checkpoint trio is
# dead value (~98 MB/job of write-amplified superstep history, zero readers
# once terminal): the nightly purge deletes it after RETENTION_DIET_GRACE_HOURS,
# keeping job rows, SessionLog children, and /jobs/ history. Failed jobs are
# never dieted (D1 forensics — the purge FM-archives them first). Kill-switch:
# RETENTION_DIET_ENABLED=0.
RETENTION_DIET_ENABLED = config("RETENTION_DIET_ENABLED", default=True, cast=bool)
RETENTION_DIET_GRACE_HOURS = config("RETENTION_DIET_GRACE_HOURS", default=24, cast=int)
# [wave-95] Failed-trio diet window (DAYS): failed jobs whose terminal stamp
# sits in the band [purge_failed_cutoff, diet_failed_cutoff) — older than
# this dial but still inside RETENTION_DAYS_FAILED — have their checkpoint
# trio FM-ARCHIVED then trimmed (ScrapeJob row + children stay). The purge
# still owns everything older than RETENTION_DAYS_FAILED, so at the default
# 7 (= RETENTION_DAYS_FAILED) the band is empty by arithmetic and the leg
# does zero work, zero queries. Values BELOW the purge window shorten the
# trio's forensic lifetime (D1 insurance preserved: archived first; an FM
# outage keeps the rows and aborts the leg). 0 disables the failed leg;
# master kill switch RETENTION_DIET_ENABLED=0 kills both diet legs.
RETENTION_DIET_FAILED_DAYS = config("RETENTION_DIET_FAILED_DAYS", default=7, cast=int)

# Fold B5: delivery HTTP must never share the scrape workers' 3-slot pool —
# one hung partner endpoint ≈ 10 min of zero scrape capacity otherwise.
# [jobs 79/80] Same for the watchdog: cleanup_stuck_jobs is beat-scheduled on
# the scrape pool it polices — with both slots busy it queued for 8+ min
# (the "38 min" idle report for a 30-min threshold). The events worker is a
# separate 4-slot pool → true 5-min cadence.
CELERY_TASK_ROUTES = {
    "scraper.events.dispatcher.deliver_callback": "events",
    "scraper.events.dispatcher.dispatch_pending_callbacks": "events",
    "scraper.events.reconciler.dispatch_pending_callbacks": "events",
    "scraper.tasks.cleanup_stuck_jobs": "events",
    # [wave-15 1.2] Recovery/maintenance tasks ride the dedicated events pool:
    # the sweep must not wait behind scraping tasks on the 3-slot scrape pool
    # (redispatch_stuck_approved_interrupts was unrouted before — it worked
    # only by luck of the scrape pool's queueing).
    "scraper.tasks.redispatch_abandoned_pending": "events",
    "scraper.tasks.redispatch_stuck_approved_interrupts": "events",
    # [wave-16 B3] The park resumer polices the scrape pool — same reasoning
    # as the watchdog above, it must not queue behind the jobs it resuscitates.
    "scraper.tasks.resume_browser_unavailable_jobs": "events",
    # [wave-53 candidate 10] Same reasoning as the park resumer above.
    "scraper.tasks.resume_provider_dead_jobs": "events",
    # [wave-67 Q4] The admission-park resumer polices the scrape pool the
    # same way (DB + one out-of-band probe per row) — never queue behind
    # the jobs it would promote.
    "scraper.tasks.resume_parked_jobs": "events",
    # [wave-35] Retention purge is maintenance — must not occupy a scrape slot.
    "scraper.tasks.purge_retention": "events",
    # [wave-55 L1] The auto-scheduler tick is the same class of maintenance: it
    # touches only the DB and the File Master (an HTTP service), and no-ops on
    # the vast majority of its 5-min ticks, so those ticks must not queue
    # behind real scrape jobs on the 3-slot pool.
    "scraper.tasks.schedule_next_site": "events",
    # [wave-55 H13] The tombstone sweep is the opposite case: it must run in
    # the worker container (that is where workspace/_trash is real), so it is
    # pinned to the default queue celery-worker consumes. Kept explicit — an
    # unrouted task would follow whatever the default queue is renamed to.
    "scraper.retention.sweep_workspace_trash": "celery",
    # [wave-89] Teams notification HTTP must never share the scrape workers'
    # 3-slot pool (same reasoning as delivery HTTP, Fold B5 above): one slow
    # Teams endpoint would otherwise cost scrape capacity. The fan-out
    # dispatchers and the single-POST sender all ride the events pool.
    "scraper.tasks.teams_send_card": "events",
    "scraper.tasks.teams_notify_maintenance": "events",
    "scraper.tasks.teams_daily_digest": "events",
    "scraper.tasks.teams_hourly_health": "events",
}

# [wave-15 1.2] Master switch for the abandoned-PENDING redispatch sweep.
# DEFAULT OFF: the sweep's signature (PENDING ∧ celery_task_id="") is only
# sound once every dispatch path stamps the task id BEFORE publishing
# (dispatch_scrape_job). Flip on per-deploy after verifying the keystone is
# live (prod rows never carried a stamp before wave-15).
# [wave-88] default ON: the wave-15 precondition is long met (every dispatch
# site routes through dispatch_scrape_job, which stamps celery_task_id BEFORE
# publish), and 2026-12-05 proved the cost of the net being cold — 31 held
# rows sat stranded ~23h. Kill switch: REDISPATCH_SWEEP_ENABLED=false.
REDISPATCH_SWEEP_ENABLED = config("REDISPATCH_SWEEP_ENABLED", default=True, cast=bool)

# [wave-16 B3] Dependency-park resumer master switch. DEFAULT ON (unlike the
# sweep above): the resumer only acts when browser_service /health reports
# "ok", so it cannot do damage while the dependency is down — and leaving it
# off by default would strand parked jobs behind a deploy step.
BROWSER_RESUME_ENABLED = config("BROWSER_RESUME_ENABLED", default=True, cast=bool)

ZAI_API_KEY = config("ZAI_API_KEY", default="")
ZAI_BASE_URL = config("ZAI_BASE_URL", default="https://api.z.ai/api/coding/paas/v4/")
ZAI_MAIN_MODEL = config("ZAI_MAIN_MODEL", default="glm-5-turbo")
ZAI_SMALL_MODEL = config("ZAI_SMALL_MODEL", default="glm-5-turbo")
# Per-agent model override for code_writer. Defaults to the main model
# (glm-5-turbo) — the reasoning agents work well on it and code_writer benefits
# from the stronger model now that it gets complete-but-lean summaries instead
# of reading the full analysis JSONs. Set CODE_WRITER_MODEL=glm-4.7-flash to
# A/B test the faster flash model on codegen.
# T0.1: an EMPTY env value must fall through to the corpus default — compose
# exports CODE_WRITER_MODEL="" when .env doesn't set it (decouple returns ""
# for present-but-empty, it does NOT substitute the default).
CODE_WRITER_MODEL = config("CODE_WRITER_MODEL", default="glm-5-turbo") or "glm-5-turbo"
# [wave-68] deploy parachute for admin model overrides: =0 makes
# resolve_agent_model skip the DB entirely (env models only). Arming it is an
# env change + celery restart — it is the breaker-glass option, not the
# per-row instant rollback (enabled=False in admin).
AGENT_MODEL_CONFIG_ENABLED = config("AGENT_MODEL_CONFIG_ENABLED", default=True, cast=bool)
# LiteLLM proxy provider routing. A model name prefixed with one of
# LITELLM_MODEL_PREFIXES routes to LITELLM_BASE_URL with the prefix stripped
# client-side; the prefix IS the kill switch (unset it → back to Z.AI, no code
# change). The breaker key stays the full configured string (see llm.py).
# Sources of such names as of wave-68: the per-agent admin rows
# (AgentModelConfig, any stem — resolve_agent_model) and the legacy
# CODE_WRITER_MODEL override. Routing also requires LITELLM_ENABLED + key.
LITELLM_ENABLED = config("LITELLM_ENABLED", default=True, cast=bool)
LITELLM_BASE_URL = config("LITELLM_BASE_URL", default="https://llm.johnjf.xyz/v1")
LITELLM_API_KEY = config("LITELLM_API_KEY", default="")
LITELLM_MODEL_PREFIXES = config("LITELLM_MODEL_PREFIXES", default="litellm/")
LITELLM_FALLBACK_MODEL = config("LITELLM_FALLBACK_MODEL", default="")
# Empty = NO breaker fallback for litellm models (deliberate: the proxy exposes
# exactly one model, so any non-empty litellm fallback 404s; a GLM-name fallback
# would be sent to the wrong provider). Leave empty — not a knob.
# Per-agent LLM call timeout overrides (subagents._build_agent). code_writer
# needs a longer per-call budget than the 300s global default — reasoning
# models generating ~500-line drafts can exceed 300s on a single call, and the
# classified-retry layer would multiply that (3×300s) inside the 900s wall.
CODE_WRITER_LLM_TIMEOUT = config("CODE_WRITER_LLM_TIMEOUT", default=600, cast=int)
# [wave-23 W23-2] Draft-first forcing function: after this many code_writer
# tool calls with no write to scraper_draft.py, tool results carry a
# "[HARNESS NUDGE] write the draft NOW" line (0 disables).
CODE_WRITER_DRAFT_NUDGE_CALLS = config("CODE_WRITER_DRAFT_NUDGE_CALLS", default=12, cast=int)
# [wave-32 D5] Writer embed diet (BOUNDED embed of a huge edit-over-write
# base). [wave-25e E2a] flipped the default to bounded (see below) — a
# bounded request only applies when the D5 wiring makes it (EOW fix cycles
# on huge drafts); the sizing knobs below gate when the diet applies
# and how much survives the elision.
# [wave-25e E2a] THE FLIP (was "full" pre-25e): bounded applies when the
# D5 wiring requests it — EOW fix cycles on drafts >= CODE_WRITER_EMBED_FULL_MAX_CHARS.
# First-cycle templates stay full (an explicit "full" request always wins
# at the resolver); CODE_WRITER_EMBED_MODE=full env-restores pre-25e behavior.
CODE_WRITER_EMBED_MODE = config("CODE_WRITER_EMBED_MODE", default="bounded")
CODE_WRITER_EMBED_FULL_MAX_CHARS = config("CODE_WRITER_EMBED_FULL_MAX_CHARS", default=40_000, cast=int)
CODE_WRITER_EMBED_HEAD = config("CODE_WRITER_EMBED_HEAD", default=20_000, cast=int)
CODE_WRITER_EMBED_TAIL = config("CODE_WRITER_EMBED_TAIL", default=20_000, cast=int)
# [wave-25e E1] bounded-embed ast map cap (the only new setting E1 adds).
CODE_WRITER_EMBED_MAP_MAX_CHARS = config("CODE_WRITER_EMBED_MAP_MAX_CHARS", default=6_000, cast=int)
# [wave-25e E5] failure-targeted region pre-seed cap (0 disables).
CODE_WRITER_PRESEED_MAX_CHARS = config("CODE_WRITER_PRESEED_MAX_CHARS", default=12_000, cast=int)
# [wave-23 W23-1] Per-LLM-call no-chunk watchdog (seconds): a streaming call
# yielding no chunks for this long is abandoned mid-call and retried as a
# transient error (Z.AI keepalives defeat the httpx read timeout — prod 343/
# 377 burned whole 1800s phases on invisible hangs). 0 disables the guard.
LLM_NO_CHUNK_TIMEOUT = config("LLM_NO_CHUNK_TIMEOUT", default=240, cast=int)
# Fallback model when the primary trips the per-model circuit breaker (Phase 1,
# contract rollout). Defaults to the small model. The breaker bounds how long a
# bad/stalling model receives traffic: after LLM_CIRCUIT_BREAKER_THRESHOLD
# consecutive failures it routes to this model for LLM_CIRCUIT_BREAKER_COOLDOWN.
ZAI_FALLBACK_MODEL = config("ZAI_FALLBACK_MODEL", default="glm-5-turbo")
LLM_CIRCUIT_BREAKER_ENABLED = config("LLM_CIRCUIT_BREAKER_ENABLED", default=True, cast=bool)
LLM_CIRCUIT_BREAKER_THRESHOLD = config("LLM_CIRCUIT_BREAKER_THRESHOLD", default=4, cast=int)
LLM_CIRCUIT_BREAKER_COOLDOWN = config("LLM_CIRCUIT_BREAKER_COOLDOWN", default=60, cast=int)
# Phase 2 classified retry (Per-Phase Execution Contract). Kill-switch off →
# revert to pre-Phase-2 plain ChatOpenAI with the blind max_retries below.
LLM_CLASSIFIED_RETRY = config("LLM_CLASSIFIED_RETRY", default=True, cast=bool)
# [wave-68] request stream_options.include_usage on streamed calls. langchain-
# openai only auto-requests usage chunks on the DEFAULT OpenAI base_url; we
# always set a custom one, so without this no streamed lane reports
# usage_metadata. Parachute: a provider that 400s on stream_options kills every
# streaming call — LLM_STREAM_USAGE=0 escapes without a code change.
LLM_STREAM_USAGE = config("LLM_STREAM_USAGE", default=True, cast=bool)
# [wave-69 P0] per-call cache telemetry: the [LLM-CACHE] stdout line (one per
# SUCCESSFUL LLM call: input/output/cache-read tokens + hit ratio + provider
# tag). Fail-open end to end — telemetry must never break a call. Known blind
# spot: failed retry attempts report no usage, so aborted-prefill spend is
# bounded by the LiteLLM-spend / OpenRouter-activity reconciliation instead.
LLM_CACHE_TELEMETRY = config("LLM_CACHE_TELEMETRY", default=True, cast=bool)
LLM_MAX_RETRIES = config("LLM_MAX_RETRIES", default=5, cast=int)  # only used when classified retry OFF
LLM_RETRY_TRANSIENT_MAX = config("LLM_RETRY_TRANSIENT_MAX", default=2, cast=int)   # timeout/conn/5xx
# 429 class has its own ladder (job 12: 4× 429 in 8s burned 3 attempts in ~7.5s).
# Worst case 6×30s = 180s inside the 900s job wall. Rollback to the old budget:
# LLM_RETRY_RATELIMIT_MAX=3, LLM_RETRY_RATELIMIT_BASE=1.5, LLM_RETRY_BACKOFF_FLOOR=0.
LLM_RETRY_RATELIMIT_MAX = config("LLM_RETRY_RATELIMIT_MAX", default=6, cast=int)   # 429 attempts
LLM_RETRY_RATELIMIT_BASE = config("LLM_RETRY_RATELIMIT_BASE", default=2.0, cast=float)  # 429 backoff base
LLM_RETRY_BACKOFF_FLOOR = config("LLM_RETRY_BACKOFF_FLOOR", default=1.0, cast=float)   # 429 min sleep (s)
LLM_RETRY_BACKOFF_BASE = config("LLM_RETRY_BACKOFF_BASE", default=1.5, cast=float)     # transient class
LLM_RETRY_BACKOFF_CAP = config("LLM_RETRY_BACKOFF_CAP", default=30.0, cast=float)
# [wave-52 candidate 6] transient stretch for the react agents: Z.AI TTFB on
# big prefills spikes past ~60s in load windows and a middlebox resets
# connections after ~60s of silence — every writer call died at ~61s (jobs
# 514/515/517/518/519) while the 2-attempt global ladder (~2min total
# exposure) could not outlive even a short burst. First cut covered the
# writer only; job 521 (2026-10-02) showed the same ~61s deaths on
# product_analyzer/url_judge calls during a 25-min window, so the widened
# ladder now applies to EVERY react agent (subagents._agent_retry_overrides):
# 4 attempts, sleeps 15/30/60/90 (195s worst) — still leaves most of the 900s
# AGENT_INVOKE_TIMEOUT wall for the react loop. Global ladder above stays
# byte-identical (test-locked). Knob names keep the historic CODEWRITER
# spelling.
LLM_RETRY_CODEWRITER_TRANSIENT_MAX = config("LLM_RETRY_CODEWRITER_TRANSIENT_MAX", default=4, cast=int)
LLM_RETRY_CODEWRITER_BACKOFF_BASE = config("LLM_RETRY_CODEWRITER_BACKOFF_BASE", default=15.0, cast=float)
LLM_RETRY_CODEWRITER_BACKOFF_CAP = config("LLM_RETRY_CODEWRITER_BACKOFF_CAP", default=90.0, cast=float)
# Phase 2 deterministic context truncation. Replaces the headroom.compress-based
# pre-model hook (which made a SYNC LLM call inside the cancellation path + added
# run-to-run variance). 'deterministic' (default) | 'off' (no-op rollback).
LLM_TRUNCATION_MODE = config("LLM_TRUNCATION_MODE", default="deterministic")
LLM_TRUNCATION_MAX_CHARS = config("LLM_TRUNCATION_MAX_CHARS", default=180000, cast=int)
# [wave-69 P1] writer-lane deepseek prefix cap. DeepSeek caches request
# prefixes natively; the legacy 180K cap forced step-2 oldest-drop churn on
# ~half the writer turns (non-convergent when the newest-6 floor exceeded the
# budget — prod totals pinned ~190K vs cap 180K), re-breaking the prefix at
# history index 0 every time it fired. 1.2M chars binds ZERO times on
# observed writer windows (max 1,010,553) — the window grows append-only and
# every turn after the first is a cache hit. Scoped to (writer lane) AND
# (effective model id contains "deepseek"); everyone else keeps 180K.
# Rollback: set the env to 180000.
LLM_TRUNCATION_MAX_CHARS_DEEPSEEK = config("LLM_TRUNCATION_MAX_CHARS_DEEPSEEK", default=1200000, cast=int)
# [wave-96 A2] absolute pre-model input ceiling — an ANTI-REGROWTH guardrail
# against the 1.2M legal max, NOT the OOM fix (the Dec-2026 ratchet killer
# was tasks-since-spawn vs the recycle knob; the recycle geometry + rescue
# lane are that cure). Applied AFTER the wave-69 lane resolution inside the
# SAME walk (subagents._make_pre_model_hook): the ceiling only changes the
# budget number the existing walk targets — seed never trimmed, cascade
# hard-cap, forward-only floor, arg stubs untouched, so every wave-69
# prefix-stability property is inherited. 400000 = 1.3× the worst
# RCA-observed window (~310K) → binds on NOTHING observed today. An
# 80-100K cap (the RCA directive) was REJECTED: it binds on every observed
# window (150-310K pre-model peaks), forcing oldest-drop churn on every
# turn of every lane — reversing the measured wave-69 economics (205→64
# min, writer 4-14× cheaper, cache-hit 0.97+) — and it would NOT have
# prevented the incident (a 310K window is ~0.3 MB text ≈ single-digit MB
# heap; see plan §8.2). 0 = disabled (wave-69 byte-identical); >=1200000
# ≡ off (can never bind on the 1.2M deepseek writer cap).
LLM_INPUT_CAP_CHARS = config("LLM_INPUT_CAP_CHARS", default=400000, cast=int)
# [wave-96 A2] writer-lane escape hatch: 0 = follow the global cap; > 0 =
# the writer lane's ceiling instead. §3.3 escalation trigger: writer
# cache-hit < 0.9 OR writer $/window +20% for 2 consecutive days → set
# 1200000 (env flip, no redeploy; analysis lanes stay capped). Stated
# plainly: the hatch removes ALL input-size protection on the heaviest
# lane — a deliberate monitored trade; if it stays set for a week, re-tune
# the ceiling in code instead.
LLM_INPUT_CAP_CHARS_WRITER = config("LLM_INPUT_CAP_CHARS_WRITER", default=0, cast=int)
LLM_TRUNCATION_PER_MSG_CAP = config("LLM_TRUNCATION_PER_MSG_CAP", default=8000, cast=int)
# [wave-23 W23-3] Tool RESULT messages get a bigger in-context cap — an 8K
# view of a 50K read_file page drove the 22-read paging spiral (prod 374:
# "reads are being truncated to 8K chars each"). MAX_CHARS still bounds the
# whole prompt.
LLM_TRUNCATION_TOOL_MSG_CAP = config("LLM_TRUNCATION_TOOL_MSG_CAP", default=24000, cast=int)
# Async cancellation (Per-Phase Execution Contract). Default OFF. Resolution
# order in agents/graph.py:_async_execution_enabled: this all-phases override
# wins, else the phase must be named in AGENT_ASYNC_PHASES (the wave-15
# canary — e.g. AGENT_ASYNC_PHASES=code_writer; compose passes it through,
# empty by default). This var is deliberately NOT in docker-compose anymore:
# flipping it forces EVERY phase onto the async loop at once.
LLM_ASYNC_EXECUTION = config("LLM_ASYNC_EXECUTION", default=False, cast=bool)
# Phase 5 determinism A/B switch. When True, code-writer + product-analyzer use
# temperature 0 (narrows the codegen distribution; z.ai doesn't reliably honor
# seed, so this narrows but doesn't guarantee). Default False.
LLM_CODEGEN_DETERMINISTIC = config("LLM_CODEGEN_DETERMINISTIC", default=False, cast=bool)
# Phase 1 (JS-listing+pagination class fix): when navigation doesn't reach the
# listing (listing_reached=False), OMIT --listing-url so the scraper's
# DEFAULT_LISTING_URL drives discovery (not the sample detail URL). Default True.
RESPECT_LISTING_REACHED_FLAG = config("RESPECT_LISTING_REACHED_FLAG", default=True, cast=bool)
# CLI-contract L3 honesty floor (docs/cli-contract-plan.md): when discovery-
# critical flags are stripped AND the draft has no wired discovery trigger,
# run_execution refuses the silent seed-only run and fails honestly. A draft
# that reads SCRAPER_LISTING_URL (compliant) proceeds even with stripped flags.
DISCOVERY_CONTRACT_STRICT = config("DISCOVERY_CONTRACT_STRICT", default=True, cast=bool)
# Per-call HTTP timeout for every LLM call (llm.py ChatOpenAI). The PRIMARY hang
# guard — a stuck request dies here at 600s rather than hanging indefinitely.
# Explicitly defined (previously only referenced in comments; llm.py fell back to
# its getattr default, masking the intent). Override via env if needed.
LLM_REQUEST_TIMEOUT = config("LLM_REQUEST_TIMEOUT", default=300, cast=int)
PLAYWRIGHT_MCP_URL = config("PLAYWRIGHT_MCP_URL", default="http://browser_service:8111/sse")
# Explicit BROWSER_SERVICE_URL — views.py reads getattr(settings, ...) for the
# health dashboard + site_rerun. Without this, it falls through to the
# underscored default ("browser_service:8001") which doesn't resolve on Railway
# (Railway private DNS is hyphenated: "browser-service.railway.internal").
BROWSER_SERVICE_URL = config("BROWSER_SERVICE_URL", default="http://browser_service:8001")
# [wave-93.3 D2] Fast-lane /health override — ops rollback / deploy pinning
# ONLY. Default EMPTY: the primary path DERIVES the health URL from
# BROWSER_SERVICE_URL by swapping the port to the fast lane (8004; resolver
# in agents/tools/browser_http.py:_health_url). Set it explicitly only to
# pin the URL (e.g. roll back to http://browser-service:8001/health). Note
# the hyphenated hostname: there is deliberately NO underscore default here
# because Railway private DNS is hyphenated and an underscore would
# DNS-fail — the exact trap documented on BROWSER_SERVICE_URL above.
BROWSER_SERVICE_HEALTH_URL = config("BROWSER_SERVICE_HEALTH_URL", default="")
# MCP token pairing (scratch/mcp/plan_django.md §4.5, W2) — DEDICATED Fernet
# key for McpToken.paired_key_secret. NEVER MODEL_CONFIG_ENCRYPTION_KEY (no
# shared blast radius with the LLM provider keys). Fail-closed on empty: unset
# → the admin mint refuses entirely (scraper/mcp_pairing.py mirrors
# scraper/crypto.py — no fallback key, ever). DEPLOY PARITY: the same value
# must ride the env wherever the mint/introspect run (compose django env
# carries it, mirroring MODEL_CONFIG_ENCRYPTION_KEY; Railway parity likewise).
MCP_PAIRING_ENCRYPTION_KEY = config("MCP_PAIRING_ENCRYPTION_KEY", default="")
# MCP service seam auth (scratch/mcp/plan_contract.md §1, W3) — the shared
# secret the mcp_service container presents as X-MCP-Service-Secret on every
# seam request (introspect + usage). Compared constant-time and FAIL-CLOSED
# on empty: an unset secret never compares equal, so the seam 403s
# everything rather than silently accepting. NOT Authorization: Bearer —
# the seam secret must stay unconfusable with an MCP bearer token. DEPLOY
# PARITY: the SAME value must ride the env on django AND mcp_service (the
# MODEL_CONFIG_ENCRYPTION_KEY lesson; compose django env carries it below,
# W4's container gets it from the same var).
MCP_SERVICE_SECRET = config("MCP_SERVICE_SECRET", default="")
# Internal-only seam guard (contract §1, security B2 #4): a request is
# refused with the same generic 403 unless REMOTE_ADDR falls in one of
# these networks (compose networks live in the RFC1918 ranges; the
# loopbacks cover local/test runs). Parsed to ip_network objects in
# scraper/api/mcp_seam.py — REMOTE_ADDR only, never X-Forwarded-For
# (client-supplied = spoofable). These routes must never be exposed by the
# public Django host.
# [deploy 2026-11-28, prod+staging outage] Railway's private mesh is
# IPv6-ONLY at the wire (WireGuard; docs: "We don't support IPv4 private
# networking") — but Railway's mesh EDGE NATs it to v4 delivery: this
# project's django binds gunicorn 0.0.0.0 and still answers .internal
# curls. Either way the peer address is NOT RFC1918 — native ULA (fc00::/7)
# on v6 delivery, or CGNAT/link-local (RFC 6598 100.64/10, 169.254/16) on
# NAT'd v4 — and the v4-private-only default refused ALL of them, so every
# introspection 403'd and /health read degraded on BOTH envs while looking
# exactly like a secret mismatch. The default now admits EVERY unroutable
# range (RFC1918 + RFC6598 + ULA + both link-locals + both loopbacks) and
# nothing public — the guard's private-only meaning is unchanged.
MCP_SEAM_ALLOWED_CIDRS = config(
    "MCP_SEAM_ALLOWED_CIDRS",
    default=(
        "172.16.0.0/12,192.168.0.0/16,10.0.0.0/8,100.64.0.0/10,"
        "169.254.0.0/16,127.0.0.1/32,::1/128,fc00::/7,fe80::/10"
    ),
)
# McpToolCall retention window in days (contract §0.3 controller ruling,
# W3): the usage audit purges past this age from purge_retention — no new
# celery task, no new beat entry; the existing periodic purge owns it.
# Token rows themselves are retained forever (revoked-not-deleted).
RETENTION_DAYS_MCP_TOOL_CALLS = config(
    "RETENTION_DAYS_MCP_TOOL_CALLS", default=90, cast=int
)
# [mcp-dashboard W1, plan §4c] Enumeration-ping McpToolCall rows (the
# __list__ / __skills_list__ / __resources_list__ sentinels) age out
# faster than real calls — user amendment: "record but hide, clear after
# 7 days"; real calls keep the 90d window above. days <= 0 disables BOTH
# legs (the kill switch: the purge fold returns 0 AND the dry-run preview
# reports 0). Rides the same purge_retention beat as the siblings — no
# new celery task, no new beat entry.
RETENTION_DAYS_MCP_PING_ROWS = config(
    "RETENTION_DAYS_MCP_PING_ROWS", default=7, cast=int
)
# McpAdminAudit retention window (admin-API plan §1.2) — user-ratified 365d
# (Round 2): the admin-plane audit outlives the 90d usage window. days <= 0
# disables, same guard; rides the same purge_retention sweep.
RETENTION_DAYS_MCP_ADMIN_AUDIT = config(
    "RETENTION_DAYS_MCP_ADMIN_AUDIT", default=365, cast=int
)
# Where Django reaches the MCP service container (admin resync_catalog's
# server-side served-catalog fetch — BROWSER_SERVICE_URL pattern: compose
# service name, hyphenated Railway DNS overrides via env). Client-facing
# connection URLs are the docs page's business, never this one.
MCP_SERVICE_URL = config("MCP_SERVICE_URL", default="http://mcp_service:8003")
# CLIENT-facing MCP connection URL (W-DOCS, guardian ledger Row 3): the URL
# the /mcp/docs/ page tells users to paste into their MCP clients (streamable
# HTTP + bearer token). Local dev truth = the compose-published port. DEPLOY
# PARITY: prod overrides this to the public endpoint via env — it is NEVER
# the internal MCP_SERVICE_URL above (that one is service-to-service only,
# and the docs page must not name it).
MCP_PUBLIC_URL = config("MCP_PUBLIC_URL", default="http://localhost:8003/mcp")
# Scraper execution routing (browser_service-rework Step 3). Controls how
# run_execution + the run_scraper tool dispatch a generated scraper:
#   "auto" (default) — _needs_browser decides per-scraper (sniff imports).
#   "force_scrape"   — always route via browser_service POST /scrape (rollback
#                      lane to the subprocess model; rework plan §4).
#   "force_http"     — always run in-process via _run_in_process (forces the new
#                      HTTP navigation model even for legacy Playwright scrapers,
#                      post-migration Phase C).
SCRAPER_EXECUTION_MODE = config("SCRAPER_EXECUTION_MODE", default="auto")
# Execution fail-fast bounds (apply to ALL scrapers — template AND custom
# code_writer code). The template DISCOVERY_DEADLINE_SECONDS only governs
# template-based scrapers; custom scrapers had no bound and could hang for the
# full (multi-hour) subprocess timeout on a JS-blocked/rate-limited site.
#   EXECUTION_STALL_TIMEOUT — kill the scraper if it emits NO stderr output for
#       this many seconds (productive scrapers log page/item progress; a hang
#       stops). Default 300s (legit scrapes log every few seconds).
#   EXECUTION_TIMEOUT — base wall-clock budget. Default 3600s (1h).
#   EXECUTION_MAX_TIMEOUT — absolute ceiling the deadline may progress-extend
#       to (run_execution reads "Progress: [k/N]" off the scraper's stderr and
#       budgets the REMAINING items). Must stay under the celery task soft
#       time limit so a ceiling-capped run still finalizes inside the task.
#       [job-315 citybeach: a healthy 1,317-item extraction (Progress every
#       ~90s) died at 72% under the flat 3600s backstop.]
EXECUTION_STALL_TIMEOUT = config("EXECUTION_STALL_TIMEOUT", default=300, cast=int)
EXECUTION_TIMEOUT = config("EXECUTION_TIMEOUT", default=3600, cast=int)
EXECUTION_MAX_TIMEOUT = config("EXECUTION_MAX_TIMEOUT", default=9600, cast=int)
#   EXECUTION_ITEM_TIME_BUDGET — [wave-63] graceful per-execution time budget
#       (seconds), injected to scrapers as SCRAPER_EXEC_TIME_BUDGET. Templates
#       split it into two deadlines — discovery gets the budget minus a
#       clamped reserve, extraction may run to the full budget — so a
#       catalogue-scale walk FINISHES with rows instead of dying at the hard
#       runner wall with zero output (job 662). Default 3000 = 3600 wall −
#       600s finalize margin. 0 disables (unlimited, today's behavior).
EXECUTION_ITEM_TIME_BUDGET = config("EXECUTION_ITEM_TIME_BUDGET", default=3000, cast=int)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRAPERS_DIR = PROJECT_ROOT / "scrapers"
DATA_DIR = PROJECT_ROOT / "data"
SRC_DIR = PROJECT_ROOT / "src"
CONFIG_DIR = PROJECT_ROOT / "config"
TEMPLATES_DIR = PROJECT_ROOT / "templates"
LOGS_DIR = PROJECT_ROOT / "logs"
