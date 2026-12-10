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

[wave-95 failed-trail diet] Failed jobs inside the purge window but past
``RETENTION_DIET_FAILED_DAYS`` (when it is dialed BELOW
``RETENTION_DAYS_FAILED``) get their trio FM-ARCHIVED then trimmed by
``_diet_failed_checkpoints``, in the same sweep, after the purge loop and
before the reclaim. What the leg is honestly for: it is NOT crash recovery
and NOT failure-mode independence — it runs in the same task as the purge,
so an OOM in the archive arm kills both (the wave-95 staged-streaming
archiver is what unblocks deletion; and the purge arm's SECOND failure
mode remains a named residual: its archive PUTs run inside the per-batch
atomic, so an FM stall burns up to the 120 s httpx timeout per job and a
500-id batch can blow the 13320 s events task budget mid-batch → rollback
→ the id-ASCENDING cursor re-wedges on the same batch nightly until FM
recovers; a first-FM-failure circuit breaker is the follow-up). At the
defaults (7/7) the band ``[purge_cutoff, diet_cutoff)`` is EMPTY BY
ARITHMETIC and the leg returns ``jobs_scanned: 0`` without issuing a
single query. On an FM error the leg keeps that job's rows and ABORTS
(first failure wins — continuing could outlive the task budget; the purge
would retry at its own window with a possibly-healthy FM). Otherwise the
dispositions are purge-consistent: over-cap trims unarchived, empty skips.
Cancelled is deliberately not in the leg's set — cancelled has no forensic
premium: the 24 h grace leg already diets it unarchived, so nothing
forensic is being declined, and two legs owning cancelled would make the
window ambiguous.

[railway-db-offload P1, wave-95 gate order] Deleting rows never shrinks
the volume — Postgres keeps the dead-tuple high-water mark until
``VACUUM FULL`` rewrites the relation. The beat hook ``_maybe_reclaim``
runs that rewrite at the tail of a successful purge. STRICT mode
(``RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1``, the byte-identical rollback)
keeps the original four gates: kill switch (``RETENTION_RECLAIM_AUTO``),
quiet coast (no non-terminal job — the exclusive lock would stall its
writes), size floor (``RETENTION_RECLAIM_MIN_GB``, so a healthy small DB
never pays a rewrite), and a per-table dead-tuple bar (only actually
bloated tables get rewritten, blobs first). The DEFAULT mode (15) hoists
the cheap read-only gates ahead of a bounded wait and adds two: a
per-candidate headroom ceiling (``RETENTION_RECLAIM_DB_CEILING_GB`` —
``pg_database_size`` + the candidate's OWN bytes must fit under it; the
feasible subset descends blobs-first, over-ceiling names are reported in
``tables_dropped_over_ceiling``, and ONLY a nothing-fits run skips as
``db_over_ceiling:...`` before taking any lock) and a scoped quiet-coast
wait — poll ONLY the checkpoint-writing statuses (pending / running /
waiting_approval; the four parked statuses write nothing while parked)
every ``_RECLAIM_POLL_INTERVAL_S`` for up to the dial, then PROCEED
ANYWAY: the ACCESS EXCLUSIVE lock makes a starting/running writer WAIT on
its next superstep rather than fail, and a stall outrunning
EXECUTION_MAX_TIMEOUT / CELERY_TASK_SOFT_TIME_LIMIT would convert live
jobs into failures — measured rewrites are minutes (plan §6 carries the
number), and on prod nights with live jobs the operator dials -1 (defer).
A reclaim failure is reported, never raised — the purge already
succeeded. ``reclaim_checkpoint_space`` stays as the manual path for an
operator-directed run and keeps the strict all-status coast.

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
import json
import logging
import os
import shutil
import tempfile
import time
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

# [wave-95] The WAIT trigger is deliberately NARROWER than
# ``_BLOCKING_STATUSES``: only the statuses that WRITE checkpoint rows now
# (pending starts within a pool slot; waiting_approval resumes into
# writes). The four parked statuses are EXCLUDED — they write nothing
# while parked (admission-park + 15 min re-probe + 24 h TTL), so including
# them only burns the wait window and recreates never-quiet; if one
# resumes mid-vacuum it becomes a lock-waiter exactly like a fresh job
# (identical approved risk). ``_BLOCKING_STATUSES`` stays untouched: it
# remains the manual ``reclaim_checkpoint_space`` command's strict gate —
# operator-directed timing is a human at a console.
_RECLAIM_WAIT_BLOCKERS = (
    ScrapeJob.STATUS_PENDING,
    ScrapeJob.STATUS_RUNNING,
    ScrapeJob.STATUS_WAITING_APPROVAL,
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

# [wave-95] Poll cadence for the reclaim's bounded quiet-coast wait (see
# _maybe_reclaim). Read off the module attribute at CALL time (not bound at
# def time) so tests can shorten it; the wait loop takes its sleeper and
# clock from this module's ``time`` import for the same reason.
_RECLAIM_POLL_INTERVAL_S = 60.0


def _archive_enabled() -> bool:
    return bool(getattr(settings, "RETENTION_ARCHIVE_ENABLED", True))


def _archive_cap_bytes() -> int:
    return int(getattr(settings, "RETENTION_ARCHIVE_CAP_MB", 200)) * 1024 * 1024


def _stage_bound_bytes() -> int:
    """[wave-95] Bound on the STAGED compressed archive file. 0 ties the
    bound to the raw cap. Note this narrows archival coverage INDEPENDENTLY
    of RETENTION_ARCHIVE_CAP_MB — an operator raising the raw cap alone is
    silently defeated (staged > bound → over_cap → unarchived deletion)."""
    mb = int(getattr(settings, "RETENTION_ARCHIVE_STAGE_MAX_MB", 128))
    if mb <= 0:
        return _archive_cap_bytes()
    return mb * 1024 * 1024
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

    [wave-95] The stream is staged to a temp file on disk, not buffered:
    the old code held the full raw NDJSON in a ``BytesIO`` and then
    ``gzip.compress``ed it — a ~2x-raw RAM peak (400-800 MB for a
    200 MB-cap payload) that OOM-killed the 512 MiB celery-events container
    (wave-94 kill #5). Peak now is one fetch batch plus the staged upload
    gulp. Two bounds apply: the RAW cap still aborts mid-stream (unchanged
    semantics), and after ``gz.close()`` (which writes the gzip CRC trailer)
    the staged file must fit ``RETENTION_ARCHIVE_STAGE_MAX_MB`` — same
    "over_cap" skip reason, so callers' dispositions are unchanged. The
    decompressed payload is byte-identical to the pre-wave-95 archive.
    """
    result: dict = {
        "archived": False,
        "bytes": 0,
        "rows": 0,
        "skipped": None,
        "error": None,
    }
    if not checkpoint_tables_present():
        result["skipped"] = "tables_absent"
        return result
    total_raw = 0
    rows = 0
    with tempfile.TemporaryDirectory(prefix="ret-archive-") as stage_dir:
        stage_path = os.path.join(stage_dir, "stage.ndjson.gz")
        with (
            open(stage_path, "wb") as raw_out,
            gzip.GzipFile(fileobj=raw_out, mode="wb") as gz,
        ):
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
                            line = (
                                json.dumps(
                                    {
                                        "table": table,
                                        "row": dict(zip(cols, map(_json_value, row))),
                                    },
                                    default=str,
                                )
                                + "\n"
                            )
                            encoded = line.encode("utf-8")
                            total_raw += len(encoded)
                            if total_raw > cap_bytes:
                                result["skipped"] = "over_cap"
                                result["bytes"] = total_raw
                                return result  # TemporaryDirectory cleans up
                            rows += 1
                            gz.write(encoded)
        # gz.close() above flushed the deflate blocks + CRC32 trailer.
        # [wave-95 E2E-caught regression] the empty guard MUST sit before
        # any FM call (pre-wave-95 :235-237 semantics): the nightly
        # re-purge re-processes stale expired jobs whose trios are long
        # gone, and an empty archive would OVERWRITE the job's real D1
        # archive on File-Master.
        if rows == 0:
            result["skipped"] = "empty"
            return result  # TemporaryDirectory cleans up; NO FM call
        # Now enforce the staged bound on the COMPRESSED file
        # (hex-of-random bytea caps DEFLATE at ~2x raw, so a legal raw-cap
        # payload stages at ~100-110 MB against the 128 MB default — see
        # plan §2.3).
        staged_bytes = os.path.getsize(stage_path)
        if staged_bytes > _stage_bound_bytes():
            result["skipped"] = "over_cap"
            result["bytes"] = total_raw
            return result  # TemporaryDirectory cleans up
        try:
            with open(stage_path, "rb") as stage:
                data = stage.read()
            _fm_write(
                _ARCHIVE_KEY_FMT.format(job_id=_job_id_from_thread(thread_id)), data
            )
        except Exception as exc:
            result["error"] = str(exc)[:300]
            return result  # TemporaryDirectory cleans up
        result.update(archived=True, bytes=len(data), rows=rows)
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


def _reclaim_max_wait_minutes() -> int:
    """[wave-95] Tri-state coast dial: -1 strict legacy coast (rollback),
    0 proceed immediately, N>0 bounded wait then proceed anyway."""
    return int(getattr(settings, "RETENTION_RECLAIM_MAX_WAIT_MINUTES", 15))


def _reclaim_headroom(cur, tables: list[str]) -> dict:
    """[wave-95] DB-visible headroom read for the per-candidate ceiling:
    ``pg_database_size`` ONCE + each candidate's ``pg_total_relation_size``.

    Deliberately its OWN cursor queries and NOT a third
    ``_database_size_bytes`` call, so the mocked-size-sequence pins keep
    their exact call order. SQL cannot see the Railway host volume's free
    space — this is the DB-visible proxy the ceiling gate reasons from
    (docs/plans/wave95-db-shrink-plan.md §2.2). Returns
    ``{"db_bytes": int, "tables": {name: total_bytes}}``.
    """
    cur.execute("SELECT pg_database_size(current_database())")
    db_bytes = int(cur.fetchone()[0])
    sizes: dict[str, int] = {}
    for table in tables:
        cur.execute("SELECT pg_total_relation_size(%s)", [f"public.{table}"])
        sizes[table] = int(cur.fetchone()[0])
    return {"db_bytes": db_bytes, "tables": sizes}


def _reclaim_wait_blockers() -> list[int]:
    """≤5 id sample of the checkpoint-WRITING statuses (scoped — parked
    statuses excluded; see ``_RECLAIM_WAIT_BLOCKERS``)."""
    return list(
        ScrapeJob.objects.filter(status__in=_RECLAIM_WAIT_BLOCKERS)
        .order_by("id")
        .values_list("id", flat=True)[:5]
    )


def _wait_for_quiet_coast(max_wait_minutes: int) -> tuple[int, list[int]]:
    """[wave-95] Poll the SCOPED coast until quiet or the deadline, then
    report what was waited past (proceed-anyway happens in the caller).

    The cadence comes from the module attribute
    ``_RECLAIM_POLL_INTERVAL_S`` and BOTH the sleeper and the clock from
    this module's ``time`` import — all three read at CALL time, so tests
    can drive them without real sleeps. Runs OUTSIDE any transaction
    (autocommit, one indexed count per poll)."""
    started = time.monotonic()
    deadline = started + max_wait_minutes * 60
    while True:
        blockers = _reclaim_wait_blockers()
        if not blockers:
            return int(time.monotonic() - started), []
        if time.monotonic() >= deadline:
            return int(time.monotonic() - started), blockers
        time.sleep(_RECLAIM_POLL_INTERVAL_S)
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

    STRICT mode — ``RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1``, the
    byte-identical rollback dial — keeps today's exact gate sequence:
    1. ``RETENTION_RECLAIM_AUTO=0`` — kill switch, everything skipped.
    2. quiet coast — any non-terminal job (live/awaiting-approval/parked)
       skips the run; the exclusive lock would stall its checkpoint writes.
    3. size floor — under ``RETENTION_RECLAIM_MIN_GB`` the volume is
       healthy; never pay a rewrite for it.
    4. bloat bar — only tables whose dead-tuple share clears 20% are
       rewritten, blobs first.

    NON-STRICT modes (>= 0, including the default 15) hoist the CHEAP
    read-only gates ahead of the potentially minutes-long wait and add two:
    1. kill switch (unchanged first position).
    2. size floor.
    3. bloat bar.
    4. headroom ceiling (wave-95) — per candidate, ``pg_database_size`` +
       the candidate's OWN ``pg_total_relation_size`` must fit under
       ``RETENTION_RECLAIM_DB_CEILING_GB``; the FEASIBLE SUBSET proceeds in
       the existing blobs-first order, over-ceiling names are reported in
       ``tables_dropped_over_ceiling``, and ONLY when nothing fits does the
       run skip as ``db_over_ceiling:{db}:{largest}:{bytes}`` — before any
       lock is taken.
    5. scoped wait (wave-95) — poll ONLY the checkpoint-writing statuses
       (``_RECLAIM_WAIT_BLOCKERS``; the four parked statuses write nothing
       while parked) every ``_RECLAIM_POLL_INTERVAL_S`` for up to
       ``RETENTION_RECLAIM_MAX_WAIT_MINUTES``, then PROCEED ANYWAY.

    A job starting mid-vacuum WAITS on the lock rather than failing
    (approved risk, plan §6) — and wave-95 states the wider exposure
    honestly: under the default EVERY live job's NEXT SUPERSTEP stalls for
    wait + vacuum (the langgraph saver's INSERTs block on the locked trio
    table), so a stall outrunning EXECUTION_MAX_TIMEOUT or
    CELERY_TASK_SOFT_TIME_LIMIT converts live jobs into failures. Measured
    rewrite durations are minutes (plan §6 carries the E2E number); on
    prod nights with live jobs the dial is -1 (defer) or 0
    (operator-invoked).

    A reclaim failure is reported, never raised: the purge already committed,
    and retention must never fail because its cosmetic follow-up did.
    """
    status: dict = {
        "ran": False,
        "skipped": None,
        "tables": {},
        "error": None,
        "waited_seconds": 0,
        "jobs_active_waited": [],
        "tables_dropped_over_ceiling": [],
    }
    report["reclaim"] = status

    if not getattr(settings, "RETENTION_RECLAIM_AUTO", True):
        status["skipped"] = "disabled"
        return status

    max_wait_minutes = _reclaim_max_wait_minutes()
    tables: list[str] = []
    before = 0
    if max_wait_minutes < 0:
        # STRICT legacy coast — the rollback dial reproduces today's exact
        # sequence: coast -> floor -> bloat -> vacuum. No ceiling gate, no
        # headroom read, no wait.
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
    else:
        # NON-STRICT: the cheap read-only gates run BEFORE the potentially
        # minutes-long wait (F6) — a blocked-and-small DB must not pay
        # polled minutes just to report size_below_threshold.
        before = _database_size_bytes()
        if before < _reclaim_min_bytes():
            status["skipped"] = f"size_below_threshold:{before}"
            return status

        with connection.cursor() as cur:
            tables = _reclaim_candidates(cur)
        if not tables:
            status["skipped"] = "no_bloat"
            return status

        ceiling_gb = int(getattr(settings, "RETENTION_RECLAIM_DB_CEILING_GB", 64))
        if ceiling_gb > 0 and tables:
            # Per-candidate feasibility (R2-1): a partial fit is not a
            # skip, it is a filtered vacuum — the feasible subset descends
            # in the existing blobs-first order and the rest are named in
            # the report. This is what makes the FIRST shrink reachable on
            # a db that is itself large.
            with connection.cursor() as cur:
                headroom = _reclaim_headroom(cur, tables)
            ceiling_bytes = ceiling_gb * 2**30
            feasible = [
                t
                for t in tables
                if headroom["db_bytes"] + headroom["tables"].get(t, 0) <= ceiling_bytes
            ]
            status["tables_dropped_over_ceiling"] = [
                t for t in tables if t not in feasible
            ]
            if not feasible:
                largest = max(tables, key=lambda t: headroom["tables"].get(t, 0))
                status["skipped"] = (
                    f"db_over_ceiling:{headroom['db_bytes']}:{largest}:"
                    f"{headroom['tables'].get(largest, 0)}"
                )
                logger.info(
                    "retention: reclaim skipped — db %d bytes + largest "
                    "candidate %s (%d bytes) exceed the %d GiB ceiling; "
                    "no lock taken",
                    headroom["db_bytes"],
                    largest,
                    headroom["tables"].get(largest, 0),
                    ceiling_gb,
                )
                return status
            tables = feasible

        waited, waited_past = _wait_for_quiet_coast(max_wait_minutes)
        status["waited_seconds"] = waited
        status["jobs_active_waited"] = waited_past
        if waited_past:
            logger.warning(
                "retention: reclaim proceeding past active jobs %s after "
                "%ds (proceed-anyway approved risk)",
                waited_past,
                waited,
            )

    status["database_size_bytes_before"] = before
    try:
        with connection.cursor() as cur:
            # `or {}`: stubs may return None — don't crash the report.
            status["tables"] = _vacuum_full_tables(cur, tables) or {}
        status["ran"] = True
        status["database_size_bytes_after"] = _database_size_bytes()
        logger.warning(
            "retention: reclaim VACUUM FULL %s -> %d bytes (was %d)",
            tables,
            status["database_size_bytes_after"],
            before,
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


def _diet_failed_days() -> int:
    return int(getattr(settings, "RETENTION_DIET_FAILED_DAYS", DEFAULT_DAYS_FAILED))


def _diet_failed_dead_end(now, purge_days_failed: int) -> Q:
    """[wave-95] CUTOFF BAND selector for the failed-trail diet.

    STATUS_FAILED only, and the terminal anchor must fall in the half-open
    band ``[purge_failed_cutoff, diet_failed_cutoff)`` — older than
    ``RETENTION_DIET_FAILED_DAYS`` but still inside the purge window
    (``completed_at >= now - purge_days_failed AND completed_at < now -
    RETENTION_DIET_FAILED_DAYS``). Rows that never got a terminal stamp
    mirror the purge's branch-B selector on ``created_at`` in the same
    band (per-branch, the same two-anchor idiom as ``_diet_dead_end``).
    The band is exactly ``failed-selector MINUS purge-owned ids`` in every
    ordering — one SQL predicate shared by the live leg and the dry run
    (no id-list materialization, no caller-side filtering, no drift).
    Cancelled is deliberately NOT in the set: ``_DIET_STATUSES`` already
    owns cancelled at the 24 h grace — and cancelled has no forensic
    premium (that leg diets it UNARCHIVED by shipped design), so two legs
    owning cancelled would only make the window ambiguous.
    """
    diet_cutoff = now - timezone.timedelta(days=_diet_failed_days())
    purge_cutoff = now - timezone.timedelta(days=purge_days_failed)
    return Q(
        status=ScrapeJob.STATUS_FAILED,
        completed_at__gte=purge_cutoff,
        completed_at__lt=diet_cutoff,
    ) | Q(
        status=ScrapeJob.STATUS_FAILED,
        completed_at__isnull=True,
        created_at__gte=purge_cutoff,
        created_at__lt=diet_cutoff,
    )


def _diet_failed_page(
    now, purge_days_failed: int, after_id: int, limit: int
) -> list[int]:
    """Next id-ordered page of failed-band jobs (cursor-paginated)."""
    qs = (
        ScrapeJob.objects.filter(_diet_failed_dead_end(now, purge_days_failed))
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


def _diet_failed_checkpoints(now, batch_size: int, days_failed: int) -> dict:
    """[wave-95] The failed-trail diet: FM-ARCHIVE then trim the checkpoint
    trio of failed jobs in the cutoff band (see ``_diet_failed_dead_end``).

    Guard order — each guard is a settings read, no SQL until the loop:
    (1) master ``RETENTION_DIET_ENABLED`` switch; (2)
    ``RETENTION_DIET_FAILED_DAYS <= 0``; (3) arithmetic-empty band — at
    ``diet_days >= days_failed`` the band ``[purge_cutoff, diet_cutoff)``
    is empty by arithmetic and the leg returns WITHOUT ISSUING A QUERY
    (the purge owns those rows and already archived+deleted them);
    (4) absent trio tables; (5) the band page loop.

    Per eligible job with archiving on: ``_archive_thread``, then —
    archived → delete the trio (insurance secured); over_cap → delete
    unarchived (exactly the disposition the purge itself applies: disk
    safety outranks archival completeness, so the diet is never harsher
    than the purge); empty → nothing to delete, and the empty check fires
    before any FM call; error → SKIP the delete AND ABORT the leg. The
    abort is deliberate: a transient FM outage must not convert the diet
    into the uninsured deletion the purge exists to prevent, and an FM
    stall that accepts TCP then hangs burns the full 120 s httpx timeout
    per job — continuing past it could outlive the 13320 s events task
    budget and lose the whole nightly report. After the FIRST error the
    loop breaks and every remaining band job stays unscanned (counted in
    ``jobs_unprocessed_after_abort``). That makes this leg strictly safer
    than the purge arm, whose per-batch wedge on FM downtime is a named
    residual. With ``RETENTION_ARCHIVE_ENABLED=0``: delete unarchived,
    purge-consistent (the operator disabled the insurance and the purge
    deletes these same rows unarchived at the purge window).

    Trio-only via ``_delete_checkpoint_threads`` — the ScrapeJob row,
    error_message, and SessionLog/ToolCallLog/Step children are never
    touched. Archive happens OUTSIDE any atomic block; each delete is one
    short atomic. Runs between the 24 h diet and ``_maybe_reclaim``: its
    deletes feed the same dead-tuple bar the reclaim reads.
    """
    archives = {
        "jobs_archived": 0,
        "jobs_skipped_over_cap": 0,
        "jobs_failed": 0,
        "bytes": 0,
    }
    result: dict = {
        "ran": False,
        "skipped": None,
        "jobs_scanned": 0,
        "jobs_dieted": 0,
        "checkpoint_rows_deleted": 0,
        "archives": archives,
        "aborted_on_fm_error": False,
        "jobs_unprocessed_after_abort": 0,
    }
    # (1) master switch — checked BEFORE the dial and BEFORE the
    # arithmetic-empty comparison, so `disabled` wins at defaults too.
    if not _diet_enabled():
        result["skipped"] = "disabled"
        return result
    # (2) leg dial (0 disables the failed leg alone).
    diet_days = _diet_failed_days()
    if diet_days <= 0:
        result["skipped"] = "disabled"
        return result
    # (3) arithmetic-empty band — a settings comparison, not a probe: the
    # default 7/7 makes [purge_cutoff, diet_cutoff) empty for every row.
    if diet_days >= days_failed:
        result["ran"] = True
        return result
    # (4) the trio tables are runtime-created (langgraph saver).
    if not checkpoint_tables_present():
        result["skipped"] = "tables_absent"
        return result

    # (5) band page loop.
    after_id = 0
    abort_index: int | None = None
    abort_page: list[int] = []
    while True:
        job_ids = _diet_failed_page(now, days_failed, after_id, batch_size)
        if not job_ids:
            break
        after_id = job_ids[-1]
        result["jobs_scanned"] += len(job_ids)
        for idx, jid in enumerate(job_ids):
            thread = _thread_id(jid)
            keep_rows = False
            skip_delete = False
            if _archive_enabled():
                res = _archive_thread(thread, _archive_cap_bytes())
                if res["archived"]:
                    archives["jobs_archived"] += 1
                    archives["bytes"] += res["bytes"]
                elif res["error"]:
                    archives["jobs_failed"] += 1
                    keep_rows = True
                    logger.warning(
                        "retention failed-diet: archive job %d failed — "
                        "keeping rows, aborting the leg: %s",
                        jid,
                        res["error"],
                    )
                elif res["skipped"] == "over_cap":
                    archives["jobs_skipped_over_cap"] += 1
                    logger.info(
                        "retention failed-diet: archive job %d over cap — "
                        "trimming unarchived (purge-consistent)",
                        jid,
                    )
                elif res["skipped"] == "empty":
                    skip_delete = True
            if keep_rows:
                abort_index = idx
                abort_page = job_ids
                break
            if skip_delete:
                continue
            with transaction.atomic():
                counts = _delete_checkpoint_threads([thread])
            result["checkpoint_rows_deleted"] += sum(counts.values())
            result["jobs_dieted"] += 1
        if abort_index is not None:
            break
    if abort_index is not None:
        result["aborted_on_fm_error"] = True
        # The page tail after the errored job, plus every band job the
        # cursor never reached — none of them were scanned.
        result["jobs_unprocessed_after_abort"] = (
            len(abort_page) - (abort_index + 1)
        ) + ScrapeJob.objects.filter(
            _diet_failed_dead_end(now, days_failed), id__gt=after_id
        ).count()
    result["ran"] = True
    return result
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
    # [wave-95] Preview the failed-trail band — the SAME band predicate as
    # the live leg (one selector, two consumers; no subtraction of the
    # purge-expired set). Ignores kill switches like the sibling diet
    # preview above, but a dial <= 0 previews 0 (same guard shape as the
    # mcp folds: a disabled knob never previews a count), and the
    # arithmetic-empty case at defaults reports 0 without querying.
    diet_failed_days = _diet_failed_days()
    report["diet_failed_jobs"] = 0
    report["diet_failed_checkpoint_threads"] = 0
    if 0 < diet_failed_days < days_failed:
        band_ids = list(
            ScrapeJob.objects.filter(
                _diet_failed_dead_end(now, days_failed)
            ).values_list("id", flat=True)
        )
        report["diet_failed_jobs"] = len(band_ids)
        if band_ids and checkpoint_tables_present():
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM checkpoints WHERE thread_id = ANY(%s)",
                    [[_thread_id(i) for i in band_ids]],
                )
                report["diet_failed_checkpoint_threads"] = cur.fetchone()[0]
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
        "diet_failed": {
            "ran": False,
            "skipped": None,
            "jobs_scanned": 0,
            "jobs_dieted": 0,
            "checkpoint_rows_deleted": 0,
            "archives": {
                "jobs_archived": 0,
                "jobs_skipped_over_cap": 0,
                "jobs_failed": 0,
                "bytes": 0,
            },
            "aborted_on_fm_error": False,
            "jobs_unprocessed_after_abort": 0,
        },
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
    # [wave-95] The failed-trail diet rides the same tail: the purge loop
    # owns everything older than days_failed, this leg trims the band
    # between the two cutoffs, and both feed the reclaim's dead-tuple bar.
    report["diet_failed"] = _diet_failed_checkpoints(now, batch_size, days_failed)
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
