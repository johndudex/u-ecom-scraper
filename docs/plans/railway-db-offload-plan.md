# Railway Postgres 40GB — offload + reclaim plan

**Date:** 2026-11-11 · **Status:** APPROVED + IMPLEMENTED (P0/P2/P3 shipped via PR #63; P1 reclaim implemented as the beat-side hook `_maybe_reclaim` — merge redeploys, the next 03:17 beat purges + reclaims; volume resize after metrics drop) · **Author:** wave-72 session
**Trigger:** user report "railway databases reaching 40GB; don't need historical data; offload to files, load when needed"

---

## 1. Diagnosis (evidence, gathered live today)

| Fact | Value | Source |
|---|---|---|
| Postgres disk | 37.29 GB (Nov-9) → **40.84 GB** (Nov-11 06:00Z), ~0.5 GB/day | Railway `metrics` DISK_USAGE_GB |
| Postgres memory | 0.2–0.8 GB (page cache — the DB is disk, not cache) | Railway `metrics` MEMORY_USAGE_GB |
| Retention beat | **WORKING** — purge succeeded 08:47Z Nov-11: 589 dead-end jobs purged in 31s | celery-events `deploymentLogs` |
| What's in the DB (local replica, same schema + saver) | `checkpoint_blobs` 8.1 GB (65%) + `checkpoint_writes` 4.2 GB (34%) + `checkpoints` 184 MB (1.5%) = **98.5%** of all bytes; every business table < 100 MB | local `pg_total_relation_size` |
| DB access | internal-only (`postgres.railway.internal`) — no public proxy | `variables` API |

**Conclusion — three stacked causes:**

1. **Dead-tuple high-water mark (the 40GB itself).** Retention deletes rows, but Postgres
   never returns relation files to the volume: DELETE → dead tuples → autovacuum makes pages
   *reusable internally* → the 40GB file size persists forever until `VACUUM FULL`/`pg_repack`.
   The purge ran today and the disk didn't move. 3.5 months of checkpoint writes set the mark.
2. **90-day completed window.** Completed jobs from Aug–Oct are still inside retention
   (`days_completed=90`); their checkpoints are the bulk of live rows.
3. **Ongoing growth ~0.5 GB/day** from active jobs (every graph superstep serializes the full
   state — a thrash-class job writes hundreds of MB; wave-69 cut tokens, not state snapshots).

## 2. Goal

DB at **2–5 GB**, historical checkpoint data **offloaded to compressed files on File-Master**
and **re-loadable on demand**, standing growth bounded so the volume stays small permanently.

## 3. Plan

### P0 — Ground truth (one-off, read-only, ~10 min)
Management command `pg_size_report` (SELECT-only — the Railway-console death of 2026-09-16
was an unbounded DELETE, reads are safe): per-table `pg_total_relation_size` incl. TOAST,
`n_dead_tup`, `pg_database_size`. Run once on Railway via console; confirms the trio's prod
byte share before anything destructive. Also folds `database_size_bytes` into every future
purge report so the trend is visible in beat logs forever.

### P2 — Archive-on-purge (ship FIRST — see sequencing)
Extend `webapp/scraper/retention.py` (the wave-35 module — battle-tested, batched, dry-run):
- **Before** `_delete_checkpoint_threads(jobs)`: stream each job's trio rows
  (`SELECT * FROM {table} WHERE thread_id = %s`) → NDJSON → gzip → File-Master
  `checkpoints/{job_id}-{thread_id}.ndjson.gz` (FM is already the artifact store).
- Kill switch `RETENTION_ARCHIVE_ENABLED` (default ON) + per-archive size cap (200 MB default):
  an over-cap job skips archiving and still purges (a thrash job's state can be huge; disk
  safety outranks archival completeness). FM upload failure = log + purge anyway (best-effort).
- **Loader:** `python manage.py load_checkpoint_archive <job_id>` — fetch from FM, reinsert
  into the trio with thread_id preserved → resume/forensic replay of any archived job.
- Tests: roundtrip (row counts + thread_id), cap-skip, switch-off, FM-failure-continues,
  archive-before-delete ordering.

### P1 — One-time reclaim (the actual 40GB → few GB move)
- **Window:** no active jobs (standing rule: Railway never drains; check `/jobs/` first).
- **Method:** `VACUUM FULL` in byte order: `checkpoint_blobs`, `checkpoint_writes`,
  `checkpoints`, `django_session`, `scraper_sessionlog` (VACUUM FULL rewrites each table's
  TOAST automatically). Exclusive lock per table — fine in a no-jobs window; I/O-bound,
  expect 15–45 min total for ~35 GB on Railway volumes.
- Fallback if the lock window is unacceptable: `pg_repack` (online) — not installed on
  Railway by default; only if A is rejected.
- **After:** shrink the Railway volume in the UI (Railway disk is manually sized; usage < size
  → resize to ~10 GB headroom). Post-check: DISK_USAGE_GB metric drops; run one test job.

### P3 — Standing bounds
- Failed/cancelled: keep 7d. Completed: **90d → 30d once P2 ships** (archived = nothing lost).
  Parked statuses: still never-purged by default (re-drive semantics) — optional
  `RETENTION_DAYS_PARKED` left OFF pending user decision.
- Purge report carries `database_size_bytes` each run; WARNING above 10 GB (growth budget).

## 4. Sequencing (order is load-bearing)

1. **P0** — measure.
2. **P2** — archive-on-purge code ships first, so the one-time purge *also archives what it
   deletes* (running P1 first would vaporize the 40GB unarchived).
3. **One-off backfill purge** — `purge_retention(days_completed=30, days_failed=7)` with
   archiving ON removes the Aug–Oct completed backlog to FM archives.
4. **P1** — VACUUM FULL window + volume resize.
5. **P3** — window tuning + size-in-report + beat.

## 5. Decision points — DECIDED 2026-11-11

| # | Decision | User's call |
|---|---|---|
| D1 | Archive scope | **Failed jobs only** (forensic/re-drive value; completed outputs already in FM) |
| D2 | Completed retention | **30 days** once archiving ships |
| D3 | Reclaim window | **I run it** — verify `/jobs/` empty, run VACUUM FULL via management command, verify metrics, hand resize guidance. *Implemented as:* there is no exec path into Railway's internal-only DB, so "I run it" ships as the guarded beat hook `retention._maybe_reclaim` (same gates as the command: kill switch → quiet coast → 8 GB floor → 20% dead-tuple bar) at the tail of `purge_retention`; `reclaim_checkpoint_space` stays as the manual path. Merge = the next 03:17 beat runs purge + reclaim. |
| D4 | FM storage budget | **Approved up to ~15 GB** (realistic need ~1–3 GB under failed-only scope) |

## 6. Risks

- **VACUUM FULL locks** — no-jobs window enforced by pre-check; a job starting mid-vacuum
  waits on the lock (celery retries) rather than failing.
- **FM growth** — bounded by D1/D4 + 200 MB cap.
- **Resume paths** — retention already excludes live/parked jobs; archive+delete touches only
  dead-ends. Loader restores for re-drive. No live impact.
- **All-dead data caveat (honest)** — post-job checkpoint state has near-zero operational
  value (outputs already in FM/analysis). The archive is insurance, not a daily driver.
