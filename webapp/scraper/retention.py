"""[wave-35] Database retention: purge heavy rows behind dead-end jobs.

Why: prod postgres hit 25GB (2026-09-16) — ~97% of it the LangGraph
checkpoint tables. PostgresSaver writes the FULL serialized ScrapeState per
superstep (``checkpoints`` + ``checkpoint_blobs`` + ``checkpoint_writes``)
for every job and nothing ever deleted them; SessionLog / ToolCallLog / Step
and django_session grow the same way. All the byte hogs anchor on the job:
checkpoints by ``thread_id = "job-{ScrapeJob.pk}"``
(``scraper/services.get_thread_id``), the log tables by job FK.

Retention windows (dead-end only — see ``_PURGEABLE_FAILED_GROUP``), anchored
on the dead end itself: ``completed_at``, falling back to ``created_at`` only
for rows that never got a terminal stamp (the UI cancel path leaves it NULL).
  failed, cancelled  → ``completed_at`` older than ``days_failed``  (default 7)
  completed          → ``created_at`` older than ``days_completed`` (default 30
  since the railway-db-offload wave — the window that used to be 90)

[railway-db-offload P2, 2026-11-11] Failed/cancelled jobs are now ARCHIVED
before their checkpoint rows are deleted: the trio streams to File-Master as
NDJSON+gzip (``checkpoints/{job_id}-job-{job_id}.ndjson.gz``), one key per
job, ``load_checkpoint_archive`` reinserts it for re-drive/forensics.
Completed jobs purge unarchived (their outputs already live in FM — user
decision D1). Kill switch ``RETENTION_ARCHIVE_ENABLED``; a job whose raw
payload exceeds ``RETENTION_ARCHIVE_CAP_MB`` (200 default) skips archiving
but is still purged — disk safety outranks archival completeness. An
File-Master outage logs and purges anyway: retention must never fail
because its insurance failed. The reports carry ``database_size_bytes`` so
the beat log shows the size trend forever.

[railway-db-offload P1] Deleting rows never shrinks the volume — Postgres
keeps the dead-tuple high-water mark until ``VACUUM FULL`` rewrites the
relation. The beat hook ``_maybe_reclaim`` runs that rewrite at the tail of
a successful purge, under four gates: kill switch
(``RETENTION_RECLAIM_AUTO``), quiet coast (no non-terminal job — the
exclusive lock would stall its writes), size floor
(``RETENTION_RECLAIM_MIN_GB``, so a healthy small DB never pays a rewrite),
and a per-table dead-tuple bar (only tables that are actually bloated get
rewritten, blobs first). A reclaim failure is reported, never raised — the
purge already succeeded. ``reclaim_checkpoint_space`` stays as the manual
path for an operator-directed run.

[wave-55 C5] the failed window used to key ``created_at``, so a job that sat
parked/pending for weeks and then failed yesterday was already past the line
at birth — the first effective prod purge (2026-10-05 03:17Z) destroyed 481
such rows' evidence hours after they failed.

Never touched, ever: pending / running / waiting_approval and the parked
statuses (captcha_blocked, akamai_blocked, browser_unavailable, provider_dead).
These are
NOT the model's ``_TERMINAL_JOB_STATUSES`` — that set counts captcha/akamai
as "job ended", but a parked row may still be re-driven (park/resume, manual
re-drive), so retention keeps its state. Interrupt/approval resume reads
checkpoints back too. [wave-55] the all-fail probe rows that only *looked*
blocked are reclassified to ``failed`` by the H1 fix (prod backfill) and age
out on the failed window below — the audit's "78 blocked rows retained on a
false premise" closes through that reclassification, not by widening this
group (only browser_unavailable / provider_dead have automatic resumers).

Deliberately kept: the ScrapeJob row itself + JobListing rows (tiny — job
history, dashboards and site stats stay intact). This purges the byte hogs,
not the record.

Batched with a cursor: every cycle claims one id-ordered page of expired
jobs, deletes its children, commits, advances ``id > last_id``. Since the
ScrapeJob rows survive, a plain "take the first N" loop would re-claim the
same page forever; the id cursor is what makes the sweep terminate. Batches
also stay under statement timeouts — a single unbounded DELETE died live in
the Railway console against prod data (2026-09-16).

The checkpoint tables are created by langgraph's saver at runtime, not by a
migration — a fresh database may not have them yet. The sweep skips them
(``to_regclass``) until they exist instead of crashing the beat entry.

[wave-55 H13] The workspace tombstone sweep is a separate beat entry
(``sweep-workspace-trash``, this module's ``sweep_workspace_trash`` task). It
reads ``PROJECT_ROOT/workspace/_trash`` and the tombstones are written by
celery-worker — folding it into this task (routed to celery-events) left it
reading that container's frozen workspace snapshot, so it never swept
anything.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import shutil
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from scraper.mcp_usage import PING_TOOL_NAMES
from scraper.models import (
    McpAdminAudit,
    McpToolCall,
    ScrapeJob,
    SessionLog,
    Step,
    TeamsDeliveryLog,
    ToolCallLog,
)

logger = logging.getLogger(__name__)

# Dead-end statuses that share the short window. Deliberately narrower than
# models._TERMINAL_JOB_STATUSES (which includes the parked captcha/akamai
# states — see module docstring).
_PURGEABLE_FAILED_GROUP = (ScrapeJob.STATUS_FAILED, ScrapeJob.STATUS_CANCELLED)

# [checkpoint-diet] Terminal-completed jobs whose checkpoint trio is deleted
# after the grace window — narrower than the purge set by design: failed jobs
# keep their trio for D1 forensics (the purge FM-archives before deleting),
# parked/resumable statuses keep theirs for re-drive and approval resume.
_DIET_STATUSES = (ScrapeJob.STATUS_COMPLETED, ScrapeJob.STATUS_CANCELLED)

_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")

DEFAULT_DAYS_FAILED = 7
DEFAULT_DAYS_COMPLETED = 30
DEFAULT_BATCH_SIZE = 500

# [railway-db-offload P1] Everything that can still come back (live, awaiting
# a human, or parked for re-drive) blocks the exclusive-lock window — shared
# by the beat hook and ``reclaim_checkpoint_space`` (single source of truth).
_BLOCKING_STATUSES = (
    ScrapeJob.STATUS_PENDING,
    ScrapeJob.STATUS_RUNNING,
    ScrapeJob.STATUS_WAITING_APPROVAL,
    ScrapeJob.STATUS_CAPTCHA_BLOCKED,
    ScrapeJob.STATUS_AKAMAI_BLOCKED,
    ScrapeJob.STATUS_BROWSER_UNAVAILABLE,
    ScrapeJob.STATUS_PROVIDER_DEAD,
)

# Rewrite order — bulk carriers first, so a partially-completed reclaim has
# already taken the biggest bite. The bloat bar: a table whose dead-tuple
# share is under this is already compact and must not pay a rewrite just
# because its siblings are bloated.
_RECLAIM_ORDER = ("checkpoint_blobs", "checkpoint_writes", "checkpoints")
_RECLAIM_DEAD_FRACTION = 0.20

_THREAD_PREFIX = "job-"

# [railway-db-offload P2] FM key layout for checkpoint archives. One key per
# job; the loader reads it back by job id.
_ARCHIVE_KEY_FMT = "checkpoints/{job_id}-job-{job_id}.ndjson.gz"


def _archive_enabled() -> bool:
    return bool(getattr(settings, "RETENTION_ARCHIVE_ENABLED", True))


def _archive_cap_bytes() -> int:
    return int(getattr(settings, "RETENTION_ARCHIVE_CAP_MB", 200)) * 1024 * 1024


def _fm_write(key: str, data: bytes) -> int:
    # [wave-94 G7] `from artifacts import write` was unresolvable in every
    # deployment container (module lives at src/artifacts.py; PYTHONPATH is
    # /app, not /app/src — Dockerfile:36 pins it "for the `from src...`
    # imports"), so every _archive_thread died at ModuleNotFoundError, was
    # counted archives.jobs_failed, and the job purged UNARCHIVED — the D1
    # archive insurance never fired once. Aligned to the codebase-wide
    # `from src...` convention; guarded by the unmocked seam-resolution
    # test (test_fm_seam_resolves_src_artifacts).
    from src.artifacts import write

    return write(key, data)


def _fm_read(key: str) -> bytes:
    from src.artifacts import read

    return read(key)


def _json_value(v):
    """JSON-safe row value. Postgres bytea arrives as memoryview/bytes —
    tagged ``{"__b64__": hex}`` so the loader can rebuild the exact bytes;
    everything else rides ``default=str``."""
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"__b64__": bytes(v).hex()}
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _archive_thread(thread_id: str, cap_bytes: int) -> dict:
    """Stream one thread's checkpoint trio rows to File-Master (NDJSON+gzip).

    Returns ``{"archived": bool, "bytes": int, "rows": int, "skipped": str|None,
    "error": str|None}``. The cap counts RAW payload bytes — gzip of NDJSON is
    strictly smaller, so the compressed archive is always under cap when this
    passes. Never raises: an FM outage is logged and reported, because the
    purge that follows must proceed regardless.
    """
    result: dict = {
        "archived": False, "bytes": 0, "rows": 0, "skipped": None, "error": None,
    }
    if not checkpoint_tables_present():
        result["skipped"] = "tables_absent"
        return result
    buf = io.BytesIO()
    total_raw = 0
    rows = 0
    with connection.cursor() as cur:
        for table in ("checkpoint_blobs", "checkpoint_writes", "checkpoints"):
            cur.execute(
                f"SELECT * FROM {table} WHERE thread_id = %s",  # noqa: S608
                [thread_id],
            )
            cols = [d[0] for d in cur.description]
            while True:
                batch = cur.fetchmany(500)
                if not batch:
                    break
                for row in batch:
                    line = json.dumps(
                        {"table": table, "row": dict(zip(cols, map(_json_value, row)))},
                        default=str,
                    ) + "\n"
                    encoded = line.encode("utf-8")
                    total_raw += len(encoded)
                    if total_raw > cap_bytes:
                        result["skipped"] = "over_cap"
                        result["bytes"] = total_raw
                        return result
                    rows += 1
                    buf.write(encoded)
    if rows == 0:
        result["skipped"] = "empty"
        return result
    gz = gzip.compress(buf.getvalue())
    try:
        _fm_write(_ARCHIVE_KEY_FMT.format(job_id=_job_id_from_thread(thread_id)), gz)
    except Exception as exc:
        result["error"] = str(exc)[:300]
        return result
    result.update(archived=True, bytes=len(gz), rows=rows)
    return result


def _job_id_from_thread(thread_id: str) -> int | None:
    try:
        return int(thread_id.removeprefix(_THREAD_PREFIX))
    except ValueError:
        return None


def _database_size_bytes() -> int:
    with connection.cursor() as cur:
        cur.execute("SELECT pg_database_size(current_database())")
        return int(cur.fetchone()[0])


def _vacuum_full_tables(cur, tables: list[str]) -> dict[str, int]:
    """[railway-db-offload P1] ``VACUUM FULL`` each table, blobs first.

    Reclaims the dead-tuple high-water mark that plain DELETE/autovacuum
    never return (the reason the Railway volume sat at 40 GB after every
    successful purge). Runs OUTSIDE any transaction — VACUUM refuses to run
    inside one — and takes an exclusive table lock per table, so the caller
    (``reclaim_checkpoint_space``) refuses to start while any non-terminal
    job exists. Made a module function so the guard tests can stub it.
    """
    sizes: dict[str, int] = {}
    for table in tables:
        cur.execute(f"VACUUM FULL {table}")  # noqa: S608 -- reviewed DDL, no params
        cur.execute(
            "SELECT pg_total_relation_size(%s)", [f"public.{table}"]
        )
        sizes[table] = int(cur.fetchone()[0])
        logger.info("reclaim: VACUUM FULL %s -> %d bytes", table, sizes[table])
    return sizes


def _reclaim_min_bytes() -> int:
    return int(getattr(settings, "RETENTION_RECLAIM_MIN_GB", 8)) * 2**30


def _reclaim_candidates(cur) -> list[str]:
    """Trio tables whose dead-tuple share clears the bloat bar, blobs first.

    ``pg_stat_user_tables`` is the arbiter — the 41 GB lives in blobs+writes
    while ``checkpoints`` is ~1.5%, so a blanket rewrite would lock a table
    for nothing. Tables absent from the catalog (fresh DB) come back empty.
    """
    cur.execute(
        "SELECT relname, n_dead_tup, n_live_tup FROM pg_stat_user_tables "
        "WHERE relname = ANY(%s)",
        [list(_CHECKPOINT_TABLES)],
    )
    stats = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    out = []
    for table in _RECLAIM_ORDER:
        dead, live = stats.get(table, (0, 0))
        total = dead + live
        if total and dead / total >= _RECLAIM_DEAD_FRACTION:
            out.append(table)
    return out


def _maybe_reclaim(report: dict) -> dict:
    """Beat-side VACUUM FULL at the tail of a successful purge.

    The Railway DB is internal-only with no exec path, so this hook is how
    the approved reclaim actually happens (docs/plans/railway-db-offload-plan.md
    §5-D3): the operator merges the PR, the next 03:17 beat does the rest.
    Gates, cheapest and most explicit first:

    1. ``RETENTION_RECLAIM_AUTO=0`` — kill switch, everything skipped.
    2. quiet coast — any non-terminal job (live/awaiting-approval/parked)
       skips the run; the exclusive lock would stall its checkpoint writes.
       A job starting mid-vacuum WAITS on the lock rather than failing
       (approved risk, plan §6).
    3. size floor — under ``RETENTION_RECLAIM_MIN_GB`` the volume is healthy;
       never pay a rewrite for it.
    4. bloat bar — only tables whose dead-tuple share clears 20% are
       rewritten, blobs first.

    A reclaim failure is reported, never raised: the purge already committed,
    and retention must never fail because its cosmetic follow-up did.
    """
    status: dict = {"ran": False, "skipped": None, "tables": {}, "error": None}
    report["reclaim"] = status

    if not getattr(settings, "RETENTION_RECLAIM_AUTO", True):
        status["skipped"] = "disabled"
        return status

    blocking = list(
        ScrapeJob.objects.filter(status__in=_BLOCKING_STATUSES)
        .order_by("id")
        .values_list("id", flat=True)[:5]
    )
    if blocking:
        status["skipped"] = f"jobs_active:{blocking}"
        logger.info("retention: reclaim skipped, jobs active: %s", blocking)
        return status

    before = _database_size_bytes()
    if before < _reclaim_min_bytes():
        status["skipped"] = f"size_below_threshold:{before}"
        return status

    with connection.cursor() as cur:
        tables = _reclaim_candidates(cur)
    if not tables:
        status["skipped"] = "no_bloat"
        return status

    status["database_size_bytes_before"] = before
    try:
        with connection.cursor() as cur:
            # `or {}`: stubs may return None — don't crash the report.
            status["tables"] = _vacuum_full_tables(cur, tables) or {}
        status["ran"] = True
        status["database_size_bytes_after"] = _database_size_bytes()
        logger.warning(
            "retention: reclaim VACUUM FULL %s -> %d bytes (was %d)",
            tables, status["database_size_bytes_after"], before,
        )
    except Exception as exc:
        status["error"] = str(exc)[:300]
        logger.warning("retention: reclaim failed (purge unaffected): %s", exc)
    return status


def _thread_id(job_id: int) -> str:
    return f"{_THREAD_PREFIX}{job_id}"


def checkpoint_tables_present() -> bool:
    """True only if all three langgraph tables exist (runtime-created)."""
    with connection.cursor() as cur:
        for table in _CHECKPOINT_TABLES:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", [f"public.{table}"])
            if not cur.fetchone()[0]:
                return False
    return True


def _expired_dead_end(now, days_failed: int, days_completed: int) -> Q:
    """Selector for the purgeable set — one definition, two consumers.

    The live sweep and its dry-run report must never drift apart (the dry run
    is the operator's only preview of what a live send will delete), so both
    read this. The failed window anchors on ``completed_at`` — "7 days after
    the dead end", not after dispatch (see module docstring) — and falls back
    to ``created_at`` for rows that never reached a terminal stamp. The
    completed window keeps ``created_at``: a run's own duration is noise
    against 90 days.
    """
    failed_cutoff = now - timezone.timedelta(days=days_failed)
    completed_cutoff = now - timezone.timedelta(days=days_completed)
    return (
        Q(status__in=_PURGEABLE_FAILED_GROUP, completed_at__lt=failed_cutoff)
        | Q(
            status__in=_PURGEABLE_FAILED_GROUP,
            completed_at__isnull=True,
            created_at__lt=failed_cutoff,
        )
        | Q(status=ScrapeJob.STATUS_COMPLETED, created_at__lt=completed_cutoff)
    )


def _expired_page(
    now,
    days_failed: int,
    days_completed: int,
    after_id: int,
    limit: int,
) -> list[int]:
    """Next id-ordered page of expired dead-end jobs (cursor-paginated)."""
    qs = (
        ScrapeJob.objects.filter(_expired_dead_end(now, days_failed, days_completed))
        .filter(id__gt=after_id)
        .order_by("id")
        .values_list("id", flat=True)[:limit]
    )
    return list(qs)


def _diet_enabled() -> bool:
    return bool(getattr(settings, "RETENTION_DIET_ENABLED", True))


def _diet_cutoff(now):
    return now - timezone.timedelta(
        hours=int(getattr(settings, "RETENTION_DIET_GRACE_HOURS", 24))
    )


def _diet_dead_end(now) -> Q:
    """Selector for the diet set: completed/cancelled past the grace window.

    Same two-anchor semantics as ``_expired_dead_end`` — terminal time when
    stamped, ``created_at`` for rows that never reached a stamp — but a
    tighter window (24 h vs 30 d): the diet is about state that is already
    dead value, not about record retention (job rows stay regardless).
    """
    cutoff = _diet_cutoff(now)
    return (
        Q(status__in=_DIET_STATUSES, completed_at__lt=cutoff)
        | Q(
            status__in=_DIET_STATUSES,
            completed_at__isnull=True,
            created_at__lt=cutoff,
        )
    )


def _diet_page(now, after_id: int, limit: int) -> list[int]:
    """Next id-ordered page of diet-eligible jobs (cursor-paginated)."""
    qs = (
        ScrapeJob.objects.filter(_diet_dead_end(now))
        .filter(id__gt=after_id)
        .order_by("id")
        .values_list("id", flat=True)[:limit]
    )
    return list(qs)


def _diet_checkpoints(now, batch_size: int) -> dict:
    """Delete the checkpoint trio of diet-eligible jobs (the diet itself).

    Deletes trio rows ONLY — job rows, SessionLog/ToolCallLog children, and
    the FM archives of previous failed-job purges are untouched. Runs in the
    purge beat's tail immediately before ``_maybe_reclaim``: the fresh
    deletes are exactly the dead tuples the reclaim's bloat bar looks for
    (autovacuum no longer gets a quiet window to race it).
    """
    if not _diet_enabled():
        return {"ran": False, "skipped": "disabled", "jobs_dieted": 0,
                "checkpoint_rows_deleted": 0}
    if not checkpoint_tables_present():
        return {"ran": False, "skipped": "tables_absent", "jobs_dieted": 0,
                "checkpoint_rows_deleted": 0}

    jobs_dieted = 0
    rows_deleted = 0
    after_id = 0
    while True:
        job_ids = _diet_page(now, after_id, batch_size)
        if not job_ids:
            break
        after_id = job_ids[-1]
        threads = [_thread_id(i) for i in job_ids]
        with transaction.atomic():
            counts = _delete_checkpoint_threads(threads)
        rows_deleted += sum(counts.values())
        jobs_dieted += len(job_ids)
        logger.info(
            "retention diet: %d job(s) dieted (through id %d)",
            len(job_ids), after_id,
        )
    return {"ran": True, "skipped": None, "jobs_dieted": jobs_dieted,
            "checkpoint_rows_deleted": rows_deleted}


def _delete_checkpoint_threads(thread_ids: list[str]) -> dict[str, int]:
    """Delete the checkpoint trio rows for the given threads (blobs first —
    the bulk carriers — then writes, then the parent rows)."""
    counts: dict[str, int] = {}
    with connection.cursor() as cur:
        for table in ("checkpoint_blobs", "checkpoint_writes", "checkpoints"):
            cur.execute(
                f"DELETE FROM {table} WHERE thread_id = ANY(%s)",  # noqa: S608
                [thread_ids],
            )
            counts[table] = max(cur.rowcount, 0)
    return counts


def _delete_job_children(job_ids: list[int]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, manager in (
        ("sessionlog_rows", SessionLog.objects),
        ("toolcalllog_rows", ToolCallLog.objects),
        ("step_rows", Step.objects),
    ):
        total, _ = manager.filter(job_id__in=job_ids).delete()
        counts[name] = total
    return counts


def _beat_entry_report() -> dict:
    """[wave-55 H7 #22] The purge's own beat row, in the purge's own report.

    The audit's 19-day silent entry was invisible partly because the 03:17
    report never carried what the scheduler itself knew about it — how many
    times the entry has actually fired and when it last changed. One query,
    and a missing row (fresh DB, scheduler not yet synced) is an empty dict:
    a report that dies here never gets sent, which is the opposite of the
    visibility this exists for.
    """
    try:
        from django_celery_beat.models import PeriodicTask

        row = (
            PeriodicTask.objects.filter(task="scraper.tasks.purge_retention")
            .order_by("id")
            .first()
        )
    except Exception as exc:  # pragma: no cover - beat not installed
        logger.warning("retention: could not read the purge beat row: %s", exc)
        return {}
    if row is None:
        return {}
    return {
        "name": row.name,
        "enabled": row.enabled,
        "total_run_count": row.total_run_count,
        "date_changed": row.date_changed.isoformat() if row.date_changed else None,
        "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
    }


def _dry_run_report(
    now,
    days_failed: int,
    days_completed: int,
) -> dict:
    """Count what a live sweep would remove — delete nothing."""
    expired = ScrapeJob.objects.filter(
        _expired_dead_end(now, days_failed, days_completed)
    )
    job_ids = list(expired.values_list("id", flat=True))

    report: dict = {
        "dry_run": True,
        "jobs_expired": len(job_ids),
        "checkpoint_threads": 0,
        "sessionlog_rows": SessionLog.objects.filter(job_id__in=job_ids).count(),
        "toolcalllog_rows": ToolCallLog.objects.filter(job_id__in=job_ids).count(),
        "step_rows": Step.objects.filter(job_id__in=job_ids).count(),
        "database_size_bytes": _database_size_bytes(),
        "beat": _beat_entry_report(),
    }
    if job_ids and checkpoint_tables_present():
        with connection.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = ANY(%s)",
                [[_thread_id(i) for i in job_ids]],
            )
            report["checkpoint_threads"] = cur.fetchone()[0]

    # [checkpoint-diet] preview what the grace-window diet would delete.
    diet_ids = list(ScrapeJob.objects.filter(_diet_dead_end(now))
                    .values_list("id", flat=True))
    report["diet_jobs"] = len(diet_ids)
    report["diet_checkpoint_threads"] = 0
    if diet_ids and checkpoint_tables_present():
        with connection.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = ANY(%s)",
                [[_thread_id(i) for i in diet_ids]],
            )
            report["diet_checkpoint_threads"] = cur.fetchone()[0]
    # [MCP W3] Preview the McpToolCall window too — the operator's preview
    # is the report they read before arming the sweep (same job-independent
    # date window as the live purge; see _purge_mcp_tool_calls).
    mcp_days = int(getattr(settings, "RETENTION_DAYS_MCP_TOOL_CALLS", 90) or 0)
    mcp_cutoff = now - timezone.timedelta(days=mcp_days) if mcp_days > 0 else None
    report["mcp_tool_calls_expired"] = (
        McpToolCall.objects.filter(created_at__lt=mcp_cutoff).count()
        if mcp_cutoff
        else 0
    )
    # [mcp-dashboard W1] Preview the ping-row window — same guard shape as
    # the sibling above (days <= 0 → report 0, so a disabled knob never
    # previews a count; REV 2 sec-F6, both legs kill-switch-tested).
    ping_days = int(getattr(settings, "RETENTION_DAYS_MCP_PING_ROWS", 7) or 0)
    ping_cutoff = (
        now - timezone.timedelta(days=ping_days) if ping_days > 0 else None
    )
    report["mcp_ping_rows_expired"] = (
        McpToolCall.objects.filter(
            tool__in=PING_TOOL_NAMES, created_at__lt=ping_cutoff
        ).count()
        if ping_cutoff
        else 0
    )
    # [mcp-admin W1] Preview the McpAdminAudit window too — same shape as
    # the McpToolCall preview above (RETENTION_DAYS_MCP_ADMIN_AUDIT,
    # user-ratified 365d default; see _purge_mcp_admin_audit).
    audit_days = int(getattr(settings, "RETENTION_DAYS_MCP_ADMIN_AUDIT", 365) or 0)
    audit_cutoff = (
        now - timezone.timedelta(days=audit_days) if audit_days > 0 else None
    )
    report["mcp_admin_audit_expired"] = (
        McpAdminAudit.objects.filter(created_at__lt=audit_cutoff).count()
        if audit_cutoff
        else 0
    )
    return report


def purge_retention(
    days_failed: int = DEFAULT_DAYS_FAILED,
    days_completed: int = DEFAULT_DAYS_COMPLETED,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict:
    """Sweep heavy rows behind expired dead-end jobs. Returns a report dict.

    Live mode deletes in id-ordered batches (see module docstring for why
    the id cursor is load-bearing). Dry-run mode deletes nothing.
    """
    now = timezone.now()
    if dry_run:
        return _dry_run_report(now, days_failed, days_completed)

    tables_present = checkpoint_tables_present()
    report: dict = {
        "dry_run": False,
        "checkpoint_tables_present": tables_present,
        "jobs_purged": 0,
        "checkpoint_rows_purged": 0,
        "sessionlog_rows_purged": 0,
        "toolcalllog_rows_purged": 0,
        "step_rows_purged": 0,
        "database_size_bytes": _database_size_bytes(),
        "archives": {
            "disabled": not _archive_enabled(),
            "jobs_archived": 0,
            "jobs_skipped_over_cap": 0,
            "jobs_failed": 0,
            "bytes": 0,
        },
        "diet": {"ran": False, "skipped": None, "jobs_dieted": 0,
                 "checkpoint_rows_deleted": 0},
        "beat": _beat_entry_report(),
    }

    after_id = 0
    while True:
        job_ids = _expired_page(now, days_failed, days_completed, after_id, batch_size)
        if not job_ids:
            break
        after_id = job_ids[-1]
        with transaction.atomic():
            if tables_present:
                threads = [_thread_id(i) for i in job_ids]
                # [railway-db-offload P2 / D1] Failed jobs only, and strictly
                # BEFORE the delete that would erase the rows being archived.
                if _archive_enabled():
                    failed_ids = list(
                        ScrapeJob.objects.filter(
                            id__in=job_ids, status__in=_PURGEABLE_FAILED_GROUP
                        ).values_list("id", flat=True)
                    )
                    for jid in failed_ids:
                        res = _archive_thread(_thread_id(jid), _archive_cap_bytes())
                        if res["archived"]:
                            report["archives"]["jobs_archived"] += 1
                            report["archives"]["bytes"] += res["bytes"]
                        elif res["error"]:
                            report["archives"]["jobs_failed"] += 1
                            logger.warning(
                                "retention: archive job %d failed (purging anyway): %s",
                                jid, res["error"],
                            )
                        elif res["skipped"] == "over_cap":
                            report["archives"]["jobs_skipped_over_cap"] += 1
                            logger.info(
                                "retention: archive job %d skipped (over cap) — "
                                "purging unarchived", jid,
                            )
                report["checkpoint_rows_purged"] += sum(
                    _delete_checkpoint_threads(threads).values()
                )
            for name, total in _delete_job_children(job_ids).items():
                report[f"{name}_purged"] += total
            report["jobs_purged"] += len(job_ids)
        logger.info(
            "retention batch: %d job(s) purged (through id %d)",
            len(job_ids),
            after_id,
        )

    report["django_sessions_purged"] = _clear_django_sessions(now)
    # [mcp-dashboard W1] Ping rows fold FIRST — the selectors overlap the
    # 90d sweep below, and ping-first keeps >90d ping rows attributed to
    # mcp_ping_rows_purged (REV 2 sec-F3; see _purge_mcp_ping_rows).
    report["mcp_ping_rows_purged"] = _purge_mcp_ping_rows(now)
    # [MCP W3] The McpToolCall window rides the same sweep (controller
    # ruling §4.6) — job-independent, so it sits beside the sessions fold
    # and NOT inside the job-batching cursor loop above.
    report["mcp_tool_calls_purged"] = _purge_mcp_tool_calls(now)
    # [mcp-admin W1] The McpAdminAudit window rides the same sweep, same
    # job-independent shape as the McpToolCall fold above.
    report["mcp_admin_audit_purged"] = _purge_mcp_admin_audit(now)
    # [wave-89] TeamsDeliveryLog (one row per webhook POST attempt) rides the
    # same job-independent shape — a debugging aid, not audit; short window.
    report["teams_delivery_log_purged"] = _purge_teams_delivery_log(now)
    # [checkpoint-diet] Delete terminal-completed state BEFORE the reclaim —
    # the diet's fresh deletes are the dead tuples the bloat bar needs to see
    # (autovacuum otherwise races the beat and the vacuum skips as no_bloat).
    report["diet"] = _diet_checkpoints(now, batch_size)
    # [railway-db-offload P1] The purge just created the dead tuples this
    # reclaims — same beat send, guarded (see _maybe_reclaim).
    _maybe_reclaim(report)
    # No trash count here: the tombstones live on the worker's volume and this
    # task runs on celery-events — sweep_workspace_trash (own beat entry) is
    # the only thing that can see them.
    return report


def _clear_django_sessions(now) -> int:
    """Fold the clearsessions ritual into the same sweep (prod had 59k
    stale django_session rows / 50MB — same never-cleaned story)."""
    try:
        from django.contrib.sessions.models import Session
    except ImportError:  # sessions app not installed
        return 0
    total, _ = Session.objects.filter(expire_date__lt=now).delete()
    return total


def _purge_mcp_ping_rows(now) -> int:
    """[mcp-dashboard W1, plan §4c] Age out enumeration-ping McpToolCall
    rows (scraper.mcp_usage.PING_TOOL_NAMES) past
    RETENTION_DAYS_MCP_PING_ROWS (user amendment: "record but hide, clear
    after 7 days" — real calls keep the 90d window; days <= 0 disables,
    same guard as _purge_mcp_tool_calls).

    Job-INDEPENDENT by construction — a plain date window over the
    indexed tool column is the whole selector, exactly like the sibling
    folds. The write side never changes: ping rows land verbatim; this
    fold only deletes them at age.

    Runs BEFORE _purge_mcp_tool_calls in purge_retention — the selectors
    OVERLAP (a ping row older than 90d matches both the 7d ping selector
    and the 90d sweep's plain age selector). Data-safe either order, but
    the order is LOAD-BEARING for report attribution (REV 2 sec-F3):
    ping-first attributes >90d ping rows to ``mcp_ping_rows_purged`` (the
    ping-noise number reads on the ping key); reversed, they would
    silently count under ``mcp_tool_calls_purged``. Do not reorder
    without noting the attribution shift.
    """
    days = int(getattr(settings, "RETENTION_DAYS_MCP_PING_ROWS", 7) or 0)
    if days <= 0:
        return 0
    cutoff = now - timezone.timedelta(days=days)
    total, _ = McpToolCall.objects.filter(
        tool__in=PING_TOOL_NAMES, created_at__lt=cutoff
    ).delete()
    if total:
        logger.info(
            "retention: purged %d MCP ping row(s) older than %dd", total, days
        )
    return total


def _purge_mcp_tool_calls(now) -> int:
    """[MCP W3] Age out McpToolCall rows past RETENTION_DAYS_MCP_TOOL_CALLS
    (plan_django.md §4.6 — controller ruling, default 90d).

    Job-INDEPENDENT by construction: the usage audit anchors on nothing but
    its own created_at (server-side only, contract §5), so this sweep must
    NOT ride the job-batching cursor above — a plain date window is the
    whole selector. The McpToken rows themselves are never touched
    (revoked-not-deleted: which token made which call stays answerable via
    prefix references in the staff views for as long as the token lives).
    """
    days = int(getattr(settings, "RETENTION_DAYS_MCP_TOOL_CALLS", 90) or 0)
    if days <= 0:
        return 0
    cutoff = now - timezone.timedelta(days=days)
    total, _ = McpToolCall.objects.filter(created_at__lt=cutoff).delete()
    if total:
        logger.info(
            "retention: purged %d McpToolCall row(s) older than %dd", total, days
        )
    return total


def _purge_mcp_admin_audit(now) -> int:
    """[mcp-admin W1] Age out McpAdminAudit rows past
    RETENTION_DAYS_MCP_ADMIN_AUDIT (plan §1.2 — user-ratified 365d default:
    the admin-plane audit outlives the 90d usage window; days <= 0 disables,
    same guard as _purge_mcp_tool_calls).

    Job-INDEPENDENT by construction — a plain created_at date window is the
    whole selector, exactly like the McpToolCall sweep. The OperatorKey rows
    themselves are never touched (revoked-not-deleted).
    """
    days = int(getattr(settings, "RETENTION_DAYS_MCP_ADMIN_AUDIT", 365) or 0)
    if days <= 0:
        return 0
    cutoff = now - timezone.timedelta(days=days)
    total, _ = McpAdminAudit.objects.filter(created_at__lt=cutoff).delete()
    if total:
        logger.info(
            "retention: purged %d McpAdminAudit row(s) older than %dd",
            total,
            days,
        )
    return total


def _purge_teams_delivery_log(now) -> int:
    """[wave-89] Age out TeamsDeliveryLog rows past
    RETENTION_DAYS_TEAMS_DELIVERY_LOG (default 30d; days <= 0 disables —
    same guard as the mcp sweeps above).

    Delivery outcomes are an admin debugging aid, not audit: a webhook posts
    a handful of cards per day, but the log is still unbounded without a
    window, so it rides the same job-independent created_at sweep.
    """
    days = int(getattr(settings, "RETENTION_DAYS_TEAMS_DELIVERY_LOG", 30) or 0)
    if days <= 0:
        return 0
    cutoff = now - timezone.timedelta(days=days)
    total, _ = TeamsDeliveryLog.objects.filter(created_at__lt=cutoff).delete()
    if total:
        logger.info(
            "retention: purged %d TeamsDeliveryLog row(s) older than %dd",
            total,
            days,
        )
    return total


def _sweep_workspace_trash(now, days_failed: int, days_completed: int) -> int:
    """[wave-40 T11] Age out tombstoned workspaces (``workspace/_trash/``).

    A tombstone is the preserved directory a blocked delete renamed aside
    (``invocation_registry.tombstone_into_trash``), so it is evidence, not
    live scratch — but it is also the only copy of what a zombie or a sibling
    had in flight. Same window semantics as the DB rows above: the owner's
    COMPLETED tombstone lives ``days_completed``, anything else
    ``days_failed``, and a tombstone whose job is still in a resumable status
    is NEVER swept (that sibling may still come back for it). The stamp in
    the name (``{slug}-{job_id}-{ns}``) is the age; a directory whose name
    the registry did not write is left alone.

    Reached only through :func:`sweep_workspace_trash` — the tombstones are
    written by celery-worker, so the sweep has to run there.
    """
    from agents.invocation_registry import TRASH_DIRNAME, parse_trash_name

    trash_root = Path(str(settings.PROJECT_ROOT)) / "workspace" / TRASH_DIRNAME
    if not trash_root.is_dir():
        return 0
    purged = 0
    for entry in sorted(trash_root.iterdir()):
        if not entry.is_dir():
            continue
        parsed = parse_trash_name(entry.name)
        if parsed is None:
            continue
        _slug, job_id, stamp = parsed
        age_days = (now.timestamp() - stamp) / 86400
        window_days = days_failed
        if job_id:
            status = (
                ScrapeJob.objects.filter(pk=job_id)
                .values_list("status", flat=True)
                .first()
            )
            if status == ScrapeJob.STATUS_COMPLETED:
                window_days = days_completed
            elif status is not None and status not in _PURGEABLE_FAILED_GROUP:
                continue  # pending/running/waiting_approval/parked — hands off
        if age_days < window_days:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            purged += 1
            logger.info(
                "retention: swept tombstone %s (%.1fd old, window %dd)",
                entry.name, age_days, window_days,
            )
    return purged


@shared_task(name="scraper.retention.sweep_workspace_trash")
def sweep_workspace_trash() -> dict:
    """[wave-55 H13] Daily tombstone sweep (beat: ``sweep-workspace-trash``).

    Own beat entry, routed to the worker's queue: it reads the worker's
    ``workspace/_trash`` (the events container's is a frozen volume snapshot
    — the reason ``trash_entries_purged`` was 0 every prod send since
    wave-40 T11). Same windows and kill-switch as the DB purge, so the two
    cannot drift; see ``_sweep_workspace_trash``.
    """
    if not settings.RETENTION_ENABLED:
        return {"disabled": True}
    swept = _sweep_workspace_trash(
        timezone.now(),
        settings.RETENTION_DAYS_FAILED,
        settings.RETENTION_DAYS_COMPLETED,
    )
    return {"trash_entries_purged": swept}
