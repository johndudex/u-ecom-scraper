# wave-94 — checkpoint diet: finish + gate plan

**Status**: PLAN (written 2026-12-08 UTC, before critique rounds 1-2).
**Branch** `wave-87-perm-simplification` @ `1614548`. The diet itself is
ALREADY BUILT AND COMMITTED as `83780ba` (Nov 12 2026, ancestor of HEAD).
Wave-94 is finish-and-gate: one missing behavior pin, one never-run live E2E,
one fresh full gate, this plan doc. **No production code changes are planned
or expected in this wave.**

Owner objective: ship the checkpoint diet (terminal-completed trio deletion)
with evidence, pins, and critique — nothing else.

---

## 1. Status quo — what exists as of 83780ba (verified against the tree today)

The checkpoint diet deletes the langgraph checkpoint trio (`checkpoints`,
`checkpoint_blobs`, `checkpoint_writes`) of **completed/cancelled** jobs
whose terminal stamp is older than `RETENTION_DIET_GRACE_HOURS` (24h),
inside the nightly 03:17 purge, immediately BEFORE `_maybe_reclaim` (the
fresh deletes feed the reclaim's 20% dead-tuple bar — autovacuum-bar race
fix). Job rows, SessionLog children, /jobs/ history, and prior FM archives
stay. Failed jobs are never dieted (D1 forensics, FM-archive-first);
pending/running/waiting_approval/parked are never dieted (resumable).

Everything below is verified at HEAD `1614548` on 2026-12-08:

- `webapp/scraper/retention.py`
  - `_DIET_STATUSES = (STATUS_COMPLETED, STATUS_CANCELLED)` :119
  - `_CHECKPOINT_TABLES` :121, `_THREAD_PREFIX = "job-"` :147
  - `_thread_id()` :366-367 (`f"{_THREAD_PREFIX}{job_id}"` — HYPHEN,
    matches `LangGraphService.get_thread_id`, webapp/scraper/services.py:241-243)
  - `checkpoint_tables_present()` :370-377 (`to_regclass` per table; trio is
    langgraph runtime-created, **no migration exists or is needed** — verified:
    no `checkpoint` mention anywhere in webapp/scraper/migrations/)
  - `_diet_enabled()` :421-422 (kill switch, default True)
  - `_diet_cutoff(now)` :425-428 (`now - timedelta(hours=int(grace))`)
  - `_diet_dead_end(now)` :431-447 — `Q(status__in=_DIET_STATUSES,
    completed_at__lt=cutoff) | Q(status__in=_DIET_STATUSES,
    completed_at__isnull=True, created_at__lt=cutoff)` — same two-anchor
    semantics as `_expired_dead_end` :380-401
  - `_diet_page(now, after_id, limit)` :450-458 — id-cursor pagination,
    `id__gt=after_id` strictly grows → **the loop terminates even though
    dieted job rows keep matching the selector**
  - `_diet_checkpoints(now, batch_size)` :461-495 — kill-switch + tables
    guards; pages through the diet set; per-page `transaction.atomic`;
    returns `{"ran", "skipped", "jobs_dieted", "checkpoint_rows_deleted"}`
  - `_delete_checkpoint_threads(thread_ids)` :498-509 — blobs → writes →
    checkpoints, `DELETE FROM {t} WHERE thread_id = ANY(%s)`, `rowcount`
    clamped at 0
  - dry-run preview in `_dry_run_report` :585-596 (`diet_jobs`,
    `diet_checkpoint_threads`, SELECT-only)
  - wire-in `purge_retention` : report key init :668-669; call :734-737,
    BEFORE `_maybe_reclaim` :740 (order pinned by test, see §4)
- `webapp/config/settings.py` : `RETENTION_DIET_ENABLED` :310,
  `RETENTION_DIET_GRACE_HOURS = 24` :311 (comment block :304-309);
  beat entry `purge-retention` :247-250 (`crontab(hour=3, minute=17)`,
  rides the `events` pool, route :340)
- `webapp/scraper/tasks.py` : beat task `purge_retention` :7730-7757
  (docstring documents the diet; gates on `RETENTION_ENABLED` :7748
  [critique R2 nit])
  — NOTE: recon said "tasks.py:5593 area"; that area is wave-85 lane-1 code.
  The beat task is at :7730.
- `webapp/scraper/management/commands/purge_retention.py` : dry-run prints
  diet jobs + diet checkpoint threads :74-80; live mode dumps the full
  report :83-84. Dry-run is the default; `--write` applies.
- `tests/test_retention_archive.py` : `TestCheckpointDiet` :570-729, 10
  tests (grace :605, completed_at fallback :615, cancelled coverage :627,
  failed immunity :638, resumable immunity :649, kill switch :664, dry-run
  :677, settings pins :691, diet-before-reclaim :697, deletes-after-grace
  :585). Helpers :67-168 (`checkpoint_tables` fixture creates a MINIMAL
  trio DDL; `_seed_job` :116, `_seed_done_job` :127, `_seed_checkpoints`
  :136, `_thread_rows` :160).
- `tests/test_wave35_retention.py` : fresh completed job reseeded to 2h
  (inside the grace) :177-190 so wave-35's sweep test doesn't fight the diet.
- 83780ba commit message records: full gate 6059P/2S/1XF EXIT=0; local
  dry-run at the time: 93 jobs / 28,051 threads diet-eligible.

Prod evidence (ledger row 89, commit 94423dc): diet + reclaim fired on prod,
1,036 jobs dieted, floor 6.97 GB. **The diet has already run in prod.**

## 2. Verified anchors table

| Anchor | Verified | Where (current line refs) |
|---|---|---|
| Trio tables runtime-created, no migration | YES | `retention.py:121,370-377`; no migration hit |
| Thread id `job-{pk}` (hyphen) | YES | services.py:241-243; retention.py:147,366 |
| Diet statuses completed+cancelled only | YES | retention.py:119,431-447 |
| Grace default 24h, kill switch default True | YES | settings.py:310-311; retention.py:421-428 |
| Wire order: job purge → sessions → ping → tool_calls → admin_audit → teams → **diet** → reclaim | YES | retention.py:673-740 (diet :737, reclaim :740) |
| Dry-run diet preview SELECT-only | YES | retention.py:585-596; test :677 |
| `_maybe_reclaim` quiet-coast gate (any non-terminal job skips the vacuum) | YES | retention.py:328-336 (`skipped="jobs_active:[ids]"`) |
| Zero readers of a terminal completed/cancelled trio | YES | every `graph.get_state` call site is status-gated: services.py:314 (approval, waiting_approval), tasks.py:2471 (resume sets RUNNING first, behind the wave-55 H2 terminal guard tasks.py:2440-2452), tasks.py:4563/4579 (`_finalize_job` skips PARKED/RESUMABLE jobs — safety comes from finalize being reachable only from the live run/resume flow :2332/:2578 plus H2), tasks.py:6784 (interrupt probe, live), tasks.py:8266 (watchdog filters `job__status=waiting_approval`); stale pending approvals on a cancelled job auto-close via the terminal-state post_save hook (models.py:1323-1329) and the H2 guard; `load_checkpoint_archive` is manual forensics for FAILED archives (D1: failed never dieted) |
| Live trio schema (langgraph real DDL, NOT the test fixture shape) | YES | live DB: checkpoints(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint **jsonb**, metadata **jsonb**); checkpoint_blobs(type **NOT NULL**); checkpoint_writes(blob **NOT NULL**, task_path **NOT NULL**) |
| Local stack healthy, 10 services up | YES | docker compose ps 2026-12-08 |
| Local dry-run works (SELECT-only) | YES | run 2026-12-08: 162 expired jobs / 6,739 purge threads; **126 diet jobs / 2,516 diet threads**; beat row last fired 2026-12-07 03:17, count 68 |
| Live non-job threads share the tables | YES | e.g. `aya-6969c182` rows in `checkpoints`; the diet only ever deletes the `job-{pk}` ids it derives from ScrapeJob rows → structurally unable to touch them |

## 3. Gap list (what wave-94 must close)

1. **G1 — plan doc missing** (this file; written by this wave's planner).
2. **G2 — critique rounds 1-2 not yet run** against the diet (scheduled after
   this plan; NOT this planner's job).
3. **G3 — idempotent re-run test missing** from `TestCheckpointDiet`
   (spec in §4). On re-run the job row still matches `_diet_dead_end`
   (nothing marks a job "dieted"), so `_diet_page` re-selects it and the
   DELETE removes 0 rows. Behavior must be PINNED, not changed (§6.1).
4. **G4 — live E2E never done** (prior session proved the dry-run only).
   Procedure in §5. Local DB is shared dev data — the live purge will
   genuinely purge long-expired local rows (same as the nightly beat);
   the pre-dry-run MUST be recorded first, and only OUR OWN fake rows are
   cleaned up after.
5. **G5 — fresh full-gate evidence** (Nov 12 is stale). Orchestrator runs
   the detached single-quoted recipe writing `/app/w94_full_gate.txt`
   (§7); this plan only references it.
6. **G7 — [CRITIQUE R2, BLOCKING, fix-first adopted] the FM-archive arm
   (the purge's D1 insurance: stream each expired failed/cancelled job's
   trio to File-Master BEFORE deleting) is DEAD CODE in every deployment
   container.** `retention.py:163/169` import the FM seam as
   `from artifacts import write/read`, but the module lives at
   `src/artifacts.py` and no container ever has `/app/src` on sys.path
   (Dockerfile pins `PYTHONPATH=/app` precisely "for the `from src...`
   imports" — Dockerfile:36-37; railway-migration.md:96/124/152; verified
   empirically in django AND celery-events: `import artifacts` →
   ModuleNotFoundError, `import src.artifacts` → OK). Consequences:
   `ModuleNotFoundError` inside every `_archive_thread` call → caught as
   `res["error"]` → counted `archives.jobs_failed` → **purged anyway, NO
   archive written** (retention.py:695-700). Every failed/cancelled purge
   since the arm shipped (~Nov 11-12) ran UNARCHIVED — locally AND on prod
   (1,456-job purge Nov 12 included). The 33 archive tests never caught it
   because every one mocks `ret._fm_write`/`ret._fm_read` (the inner
   import never executes — the gate is structurally blind to this seam).
   Local FM volume confirms: no `checkpoints/` directory exists despite
   the arm being enabled since Nov 11. **Disposition: FIX-FIRST** — the
   fix is the one-line import alignment at both sites
   (`from src.artifacts import write/read`), matching the codebase-wide
   `from src...` convention (graph.py:62-63, run_execution.py:23-24,
   probe_tools.py:23) and the Dockerfile's documented design; TDD with
   the wave's only true RED→GREEN: an UNMOCKED seam-resolution test
   (§4.2) that mocks the INNER `src.artifacts.write/read` functions, not
   `ret._fm_write`. This is the wave's explicit exception to "no
   production code changes planned": a 2-line fix + 1 test in its own
   reviewable commit, flagged in the handback. Without the fix the §5 E2E
   would destroy 88 expired failed/cancelled local jobs' trios (74 failed
   + 14 cancelled, ~6,739 checkpoints + 11,561 blob rows) UNARCHIVED
   under a false "harmless archiving" premise; with the fix they are
   genuinely archived first — the safe direction.
7. **[CRITIQUE R2 B1, design note, NOT changed this wave] FM PUTs run
   INSIDE the purge arm's per-batch `transaction.atomic()`**
   (retention.py:679-712): once the arm fires, up to batch-size serialized
   FM calls (120s timeout each) can hold a transaction open while a
   concurrent diet page waits on row locks. Currently moot at nightly
   scale (200MB cap/job, few expired failed jobs/night); noted for the
   fix design's watch-list, not a blocker.
8. **G6 — (finding, not a gap to close here) the LOCAL nightly purge has
   not actually executed its sweep since ~2026-11-17** — beat sends it
   (count 68, last 2026-12-07 03:17), the events queue drains, both celery
   workers ping, but the DB shows no purge effects since Nov 17 (expired
   sessions back to Nov-17 04:54; expired jobs back to Oct-07 with trios
   intact; diet-eligible jobs from Dec-03 survived 3+ nightly sends). The
   `celery-events` container has a **512MiB mem_limit with 4 oom_kills**
   (cgroup `memory.events`), and its stdout log stream has been silent
   since Oct-12. Suspicion (unproven — no logs to read): the nightly purge
   child is being OOM-killed in the events pool and the acked task is
   silently lost. This is a LOCAL-infra issue, out of wave-94 scope: prod
   is separately evidenced (ledger row 89: diet+reclaim fired on prod,
   1,036 jobs dieted). Two consequences for this wave:
   - the live E2E MUST run `purge_retention()` **synchronously inside the
     django container** (2GiB limit, zero ooms) and MUST NOT go through
     celery/`.delay` (that would land in the suspect 512MiB events pool);
   - file a follow-up (post-wave-94) to diagnose the local nightly purge
     outage — do NOT fix it in wave-94.

## 4. New test spec (TDD)

**File** `tests/test_retention_archive.py`, class `TestCheckpointDiet`
(same class as the existing 10; helpers `_seed_done_job` / `_seed_checkpoints`
/ `_thread_rows` / `checkpoint_tables` reused as-is).

### 4.1 `test_diet_rerun_is_idempotent`

```python
def test_diet_rerun_is_idempotent(self, checkpoint_tables):
    # Re-runs re-select the same stale jobs (nothing marks a job "dieted")
    # and must be a no-op: 0 rows deleted, no error, state unchanged. The
    # jobs_dieted counter RE-COUNTS stale jobs nightly by design — the
    # accurate damage metric is checkpoint_rows_deleted (see plan §6.1).
    job = _seed_done_job(
        "completed", timezone.now() - timezone.timedelta(days=2)
    )
    _seed_checkpoints(job.pk)

    first = self._purge()
    assert first["diet"]["ran"] is True
    assert first["diet"]["checkpoint_rows_deleted"] == 3
    assert _thread_rows(ret._thread_id(job.pk)) == 0

    second = self._purge()
    diet = second["diet"]
    assert diet["ran"] is True
    assert diet["skipped"] is None
    assert diet["jobs_dieted"] == 1, (
        "stale jobs re-match the selector nightly — documented scan metric"
    )
    assert diet["checkpoint_rows_deleted"] == 0, "already dieted: nothing left"
    assert _thread_rows(ret._thread_id(job.pk)) == 0
    assert models.ScrapeJob.objects.filter(pk=job.pk).exists(), (
        "job row still survives repeat diets"
    )
```

(2d-old completed stays outside the 30d purge window, so ONLY the diet
touches it in both runs; the seeded trio is 3 rows — 1 per table, same as
every sibling test.)

**TDD honesty — expected straight GREEN, not RED-first.** This is a
behavior PIN on shipped code (`83780ba`), not new behavior: by code read
(`_diet_page` re-selects the still-matching job row; `_delete_checkpoint_threads`
DELETEs 0 rows; `rowcount` clamped `max(...,0)`; counters += per page; no
exception path), by prod history (nightly re-runs over the 1,036 dieted
jobs post-Nov-12), and by local history (dry-run re-counts 126 stale diet
jobs a month after the first dieting). Protocol: write the test FIRST, run
it against unmodified code, expect PASS. **If it is RED: STOP** — that is a
real defect in the diet; do not "fix" prod code inside the test commit;
escalate back to the orchestrator with the failure output.

Run (serialized, no concurrent pytest):

```
docker compose exec -T django pytest /app/tests/test_retention_archive.py -q
```

Expected: 34 passed (33 existing + 1 new) — file-scoped. Full gate
expectation after adding: **EXIT=0 + record the ACTUAL summary line** —
[critique R1 A3] the plan's earlier "6060P" was stale Nov-12 arithmetic:
the suite has grown since (full_gate_w86 = 6639P; wave-91 gate = 6796P),
so judge by `PYTEST_EXIT=0` and the real tail, not a predicted count.

### 4.2 `test_fm_seam_resolves_src_artifacts` (G7 fix — the wave's ONLY true RED→GREEN)

```python
def test_fm_seam_resolves_src_artifacts(self):
    # [wave-94 G7, critique R2 B-MAIN] The FM seam must resolve at runtime
    # WITHOUT mocking ret._fm_write/_fm_read: retention.py imported
    # `from artifacts import write/read` but the module lives at
    # src/artifacts.py and no container has /app/src on sys.path — every
    # _archive_thread died at ModuleNotFoundError (caught as jobs_failed)
    # and purged UNARCHIVED. Mock the INNER module functions (not the ret
    # seam) so the real import line is what is exercised.
    from unittest import mock
    from src import artifacts as fm
    with mock.patch.object(fm, "write", return_value=5) as w, \
         mock.patch.object(fm, "read", return_value=b"archived") as r:
        assert ret._fm_write("checkpoints/probe.ndjson.gz", b"data") == 5
        assert ret._fm_read("checkpoints/probe.ndjson.gz") == b"archived"
    assert w.call_count == 1 and r.call_count == 1
```

**RED first, verifiably**: with the unfixed tree this test dies with
`ModuleNotFoundError: No module named 'artifacts'` raised INSIDE
`ret._fm_write` — the exact prod failure shape, now visible to the gate.
After the 2-line import fix (`from src.artifacts import write/read` at
retention.py:163/169) it is GREEN. No network, no FM state touched: the
module-level functions are mocked; only the import path is real.
Placement: in `TestArchiveScope` (the archive-arm class) if present,
else a module-level test beside it — keep it in
tests/test_retention_archive.py so the seam and its regression live in
one file.

## 5. Live E2E procedure (step-by-step, exact commands)

**Ground rules**: run everything in the **django** container (2GiB, no
OOMs). NEVER `.delay()` / route through celery for this E2E (see G6). The
live run genuinely purges long-expired local rows (162 expired jobs / 6,739
trio rows / ~17.8k sessionlogs / most of 76k django_sessions at plan time)
— identical in effect to the nightly local beat, already user-accepted;
that is why step 1 exists. **ARCHIVE ARM STATE [rewritten per critique R2
A4/B-MAIN — supersedes the R1-A2 wording]**: the FM-archive arm was DEAD
in every container (`from artifacts import` → ModuleNotFoundError; every
archive attempt counted `jobs_failed`, rows purged UNARCHIVED, D1
insurance never fired). The §4.2 fix (its own commit) lands BEFORE this
E2E runs, so the live run below genuinely FM-archives every expired
failed/cancelled local job's trio to the LOCAL file-master (one
`checkpoints/{job_id}-job-{job_id}.ndjson.gz` key per job — at plan-time
inventory: 74 failed + 14 cancelled = 88 jobs) BEFORE deleting it — the
designed D1 direction, and the archive counters become exact evidence:
step 3 prints `r["archives"]`; assert `jobs_archived >= 1` and
`jobs_failed == 0` and record the actual counts in e2e.md. Save all
evidence to `scratch/wave94_guardian/e2e.md` (scratch/ is NEVER
git-added).

**Step 0 — pre-flight (read-only)**
```
docker compose ps                                  # 10 services healthy
docker compose exec -T postgres psql -U scraper -d scraper -tAc \
  "SELECT relname, n_live_tup FROM pg_stat_user_tables WHERE relname IN ('checkpoints','checkpoint_blobs','checkpoint_writes')"
```

**Step 1 — PRE-DRY-RUN (record before anything else)**
```
docker compose exec -T django python manage.py purge_retention
```
Record the full output verbatim (at plan time: jobs expired 162,
checkpoint threads 6739, diet jobs 126, diet checkpoint threads 2516 —
numbers WILL drift; record whatever prints). This is the operator preview
of what the live run will delete and the baseline the asserts below are
judged against.

**Step 2 — seed OUR OWN fake rows** (completed past grace + running
immunity-sentinel; the running job also keeps `_maybe_reclaim` OFF via the
quiet-coast gate — `skipped="jobs_active:..."` — so the E2E can never trip
a VACUUM FULL on the shared dev DB):
```
docker compose exec -T django python manage.py shell -c '
import json
from django.db import connection
from django.utils import timezone
from scraper.models import ScrapeJob
from scraper import retention as ret

def seed(status, terminal):
    j = ScrapeJob.objects.create(url="https://example.com/wave94-diet-e2e",
                                 status=status, input_mode="url_list",
                                 page_type="product")
    ScrapeJob.objects.filter(pk=j.pk).update(created_at=terminal)
    if status != "running":
        ScrapeJob.objects.filter(pk=j.pk).update(completed_at=terminal)
    t = ret._thread_id(j.pk)
    with connection.cursor() as cur:
        # REAL langgraph live schema (NOT the test fixture shape):
        cur.execute("INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) VALUES (%s,%s,%s::jsonb)",
                    [t, "w94-cp-0", json.dumps({"wave94": "e2e"})])
        cur.execute("INSERT INTO checkpoint_blobs (thread_id, channel, version, type, blob) VALUES (%s,%s,%s,%s,%s)",
                    [t, "state", "v-0", "msgpack", b"wave94-e2e-blob"])
        cur.execute("INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx, channel, type, blob, task_path) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    [t, "w94-cp-0", "w94-task", 0, "state", "json", b"{}", "~__pregel_pull, __start__"])
    return j, t

cutoff = timezone.now() - timezone.timedelta(days=2)
done, done_t = seed("completed", cutoff)          # diet target
live, live_t = seed("running", timezone.now())    # immunity sentinel
print("FAKE_COMPLETED", done.pk, done_t)
print("FAKE_RUNNING", live.pk, live_t)
'
```
Record the two pks/threads. Sanity: re-run the dry-run — `diet jobs` must
now be baseline+1 or more (other jobs may cross the grace mid-E2E
[critique R2 A5]) and `diet checkpoint threads` +3 exactly (one
checkpoints row per fake).

**Step 3 — LIVE run (synchronous, in-process; NOT celery)**
```
docker compose exec -T django python manage.py shell -c '
from scraper.tasks import purge_retention
r = purge_retention()
print("DIET", r["diet"])
print("ARCHIVES", r["archives"])  # [critique R1 A2] FM side-effect channel
print("PURGED jobs", r["jobs_purged"], "trio", r["checkpoint_rows_purged"])
print("SESSIONS", r["django_sessions_purged"], "SL", r["sessionlog_rows_purged"],
      "TCL", r["toolcalllog_rows_purged"], "STEP", r["step_rows_purged"])
print("TEAMS", r["teams_delivery_log_purged"], "MCP", r["mcp_tool_calls_purged"],
      r["mcp_ping_rows_purged"], r["mcp_admin_audit_purged"])
print("RECLAIM", r["reclaim"])
print("DBSIZE", r["database_size_bytes"])
'
```

**Step 4 — asserts**
```
docker compose exec -T django python manage.py shell -c '
from django.db import connection
from scraper.models import ScrapeJob
from scraper import retention as ret

def thread_rows(thread):
    with connection.cursor() as cur:
        n = 0
        for t in ret._CHECKPOINT_TABLES:
            cur.execute("SELECT count(*) FROM %s WHERE thread_id = %%s" % t, [thread])
            n += cur.fetchone()[0]
        return n

DONE_T = ret._thread_id(<FAKE_COMPLETED_PK>)   # substitute from step 2
LIVE_T = ret._thread_id(<FAKE_RUNNING_PK>)
assert thread_rows(DONE_T) == 0, "completed fake: trio dieted"
assert thread_rows(LIVE_T) == 3, "running fake: trio intact"
assert ScrapeJob.objects.filter(pk=<FAKE_COMPLETED_PK>).exists(), "job row survives"
assert ScrapeJob.objects.filter(pk=<FAKE_RUNNING_PK>, status="running").exists()
print("E2E ASSERTS OK")
'
```
Judged against the step-3 report: `diet.ran is True`, `diet.jobs_dieted >= 1`,
`diet.checkpoint_rows_deleted >= 3`, `archives.jobs_archived >= 1` and
`archives.jobs_failed == 0` (the G7 fix live-proof: expired failed/cancelled
jobs are archived, not silently dropped), `reclaim.skipped` startswith
`jobs_active:` — [critique R1 A2] do NOT require the running fake's id to
APPEAR in `reclaim.skipped`: `_maybe_reclaim` lists only the FIRST 5
blockers (retention.py:328-334 `.values_list(...)[:5]`), so with 5+
pre-existing non-terminal jobs the fake id is truncated off. Check
id-appearance ONLY when fewer than 5 non-terminal jobs pre-existed before
the run. Aggregate purge counts are
INFORMATIONAL (the shared DB has real stale rows) — only the fake-job
asserts are exact pins.

**Step 5 — idempotent SECOND live run**: repeat step 3 exactly.
Expected: `diet.ran is True`, `diet.checkpoint_rows_deleted == 0` (everything
diet-eligible was already dieted in run 1; nothing NEW crossed the grace
line mid-E2E — if a genuinely new job crossed, its rows appear and the
number is >0: note it and re-check the fake threads, which must still be 0),
`diet.jobs_dieted` re-counts (>= the run-1 value for the surviving stale
set), and step-4 asserts still hold (fake trio still 0/3, both job rows
alive, reclaim still skipped).

**Step 6 — cleanup of OUR OWN rows**
```
docker compose exec -T django python manage.py shell -c '
from django.db import connection
from scraper.models import ScrapeJob
from scraper import retention as ret

DONE, LIVE = <FAKE_COMPLETED_PK>, <FAKE_RUNNING_PK>
for pk in (DONE, LIVE):
    with connection.cursor() as cur:
        cur.execute("DELETE FROM checkpoints WHERE thread_id = %s", [ret._thread_id(pk)])
        cur.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", [ret._thread_id(pk)])
        cur.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", [ret._thread_id(pk)])
    ScrapeJob.objects.filter(pk=pk).delete()
with connection.cursor() as cur:
    counts = []
    for t in ret._CHECKPOINT_TABLES:
        cur.execute("SELECT count(*) FROM %s WHERE thread_id LIKE %s" % (t, "%s"), ["job-<DONE>%"])  # placeholder — use exact thread ids
        counts.append(cur.fetchone()[0])
print("RESIDUE", counts)
assert not ScrapeJob.objects.filter(url="https://example.com/wave94-diet-e2e").exists()
print("CLEANUP OK")
'
```
(Use the exact thread ids from step 2 for the residue check, not a LIKE
pattern. Nothing else we created survives: no SessionLog/Approval children
were made.)

## 6. Known non-defects / documented behaviors (document-instead-of-change)

All four below are AS-BUILT `83780ba` decisions; none is to be changed in
wave-94 (conservative bias; wave-55 report-key pins). Critique rounds may
re-litigate — that requires a strong reason, not taste.

**6.1 `report["diet"]["jobs_dieted"]` re-counts stale jobs nightly.**
`jobs_dieted` is a SCAN metric ("how many jobs matched the diet selector and
were processed this run"), not a delta metric. A dieted job's ROW STAYS
(uniquely, nothing marks it dieted — the trio deletion is invisible on the
job row), so every night the selector re-matches it, the DELETE removes 0
rows, and the counter re-counts it. Consequence: `jobs_dieted` reads flat
over time (e.g. ~1036/night on prod post-Nov-12; ~38/night locally after
the first drain) while `checkpoint_rows_deleted` reads 0 — the accurate
damage metric. ACCEPTED because: (a) renaming/adding report keys is pinned
territory (wave-55), (b) the beat log's actionable signal (trio rows
actually going away) is carried by `checkpoint_rows_deleted`, (c) the
alternative (a `dieted_at` stamp or per-run delta counter) is new state +
new code for cosmetics. PINNED by `test_diet_rerun_is_idempotent` (§4.1).
If a later wave wants a "freshly dieted" counter, that is new work with its
own critique — not now.

**6.2 30d purge later finds dieted jobs with no trio → harmless 0 rows.**
A completed job dieted at 24h is only purged (job row deleted) at 30d; the
purge's `_delete_checkpoint_threads` over its thread deletes 0 rows. No
error, counters unaffected. Same shape for the cancelled-in-7d overlap.

**6.3 7d failed/cancelled archive pre-step sees dieted cancelled trio gone →
`_archive_thread` returns `skipped="empty"` (retention.py:227-229), the job
still purges, no archive key written, no error.** Note the sharper structural
fact: because the diet (created_at + 24h) always beats the purge archive
step (created_at + 7d), **UI-cancelled jobs are structurally NEVER
FM-archived** — their trio is dieted before the 7d purge could ever archive
it. This is consistent with user decision D1 ("archive FAILED jobs only")
and with the shipped coverage pin (`test_diet_covers_cancelled`); the cost
is cancelled-job trio forensics, which no automated reader ever uses.
ACCEPTED; surfaced to critique for a conscious re-confirm. [CRITIQUE R2
correction: while the G7 import bug stood, FAILED jobs were ALSO purged
unarchived — the archive arm never wrote a single key; the G7 fix
restores the failed-job archive before this wave's E2E purges anything.]

**6.4 `RETENTION_DIET_GRACE_HOURS <= 0` → cutoff = now or the future →
every terminal-completed/cancelled row matches → "diet with no grace".**
SANE, no guard: it cannot crash (`int()` cast), cannot over-delete beyond
completed/cancelled rows, and — because the diet only fires at the nightly
03:17 beat — any grace value <= ~24h degrades to effectively the same
behavior (the beat cadence is the real floor, not the setting). An operator
who sets 0/-1 is explicitly asking for no grace; documenting the semantics
is enough.

**6.5 the cancelled grace anchor: `completed_at` for modern rows (the
cancellation time), `created_at` only for legacy pre-H10 rows.** [REVISED
per critique R1 — the original draft claimed UI cancel leaves
`completed_at` NULL; that was WRONG: the wave-55 H10 fix (webapp/scraper/
views.py:510) stamps it — `job.completed_at = job.completed_at or
timezone.now()` — and the API cancel stamps the same way
(webapp/scraper/api/writers.py:471). The views.py comment describes the OLD
behavior in past tense; the draft misread its tense.] So: a job cancelled
today gets `completed_at = today` → its trio is dieted 24h after the
CANCELLATION, which is the sane anchor. The `created_at` fallback branch
(`completed_at__isnull=True`) reaches only legacy rows cancelled before
wave-55 H10 (pre Nov-2026) — for those, the grace anchors on creation, so
a legacy long-past-creation cancelled row can diet the same night it is
re-driven/cleaned. [critique R2 nit: H10 shipped 2026-10-08, so "legacy"
means pre Oct-2026, not pre Nov-2026.] Forensic-value loss only (zero functional readers once
cancelled; re-drive = new job id); same family as 6.3. ACCEPTED as-built;
critique R1 re-confirmed ACCEPTED with the corrected evidence.

**6.6 Non-job threads share the trio tables** (e.g. `aya-*` in the local
DB). The diet only deletes `job-{pk}` thread ids derived from ScrapeJob
rows — structurally scoped, no prefix filter needed.

## 7. Full gate (G5)

The orchestrator runs the single-quoted DETACHED recipe (nohup
inside the container, output `/app/w94_full_gate.txt`, judged by
`PYTEST_EXIT` via `${PIPESTATUS[0]}` — never interpolate inside double
quotes), with the `PYTEST_TIMEOUT` env form and no concurrent pytest
(standing rules). Reference: full gate = `docker compose exec -T django
pytest /app/tests/ /app/webapp/ -q`, ruff clean on touched `webapp/` +
`src/` files. **Expected result: PYTEST_EXIT=0; record the ACTUAL summary
counts** [critique R1 A3: no predicted total — the Nov-12 6059P and the
plan draft's 6060P are stale; suite grew through waves 86-93, e.g.
full_gate_w86 = 6639P, wave-91 = 6796P].

## 8. Commit plan (current branch; trailer `Co-Authored-By: Claude Code <noreply@anthropic.com>`; NOTHING pushed; scratch/ NEVER added)

| # | When | Files | Message |
|---|---|---|---|
| 1 | now | `docs/plans/wave94-checkpoint-diet-plan.md` | `docs(wave94): checkpoint-diet finish+gate plan (83780ba as-built map, idempotency pin, live E2E, non-defect ledger)` |
| 2 | after §4.2 RED→GREEN | `webapp/scraper/retention.py` (+ `tests/test_retention_archive.py` fm-seam test) | `fix(wave94): FM-archive arm was dead code — `from artifacts` import unresolvable in every container (ModuleNotFoundError caught as jobs_failed, rows purged UNARCHIVED, D1 insurance never fired); align to the `from src.artifacts` convention + unmocked seam regression test` |
| 3 | after §4.1 GREEN | `tests/test_retention_archive.py` | `test(wave94): diet idempotent re-run pin — stale jobs re-select, 0 rows, no error` |
| 4 | after E2E + gate + critiques | `docs/plans/wave94-checkpoint-diet-plan.md` (evidence appendix: pre-dry-run verbatim, live reports, second-run report, gate exit, critique verdicts) | `docs(wave94): live E2E + fresh full-gate evidence (diet idempotent on real rows)` |

Commit 2 is the wave's explicit exception to "no production code
changes planned" (G7 fix-first, critique-R2-mandated); its diff is
exactly 2 import lines in retention.py + 1 test. Beyond commits 1-4, no
code-file commits should exist. If anything else shows up in `git
status` at commit time, stop — scope creep.

## 9. Sequencing

1. Commit 1 (this doc).
2. §4.2 fm-seam test → RED (ModuleNotFoundError, the prod shape) → G7
   import fix → GREEN → commit 2 (fix + regression test).
3. §4.1 idempotency pin (write first, run → expect GREEN; if RED stop and
   escalate) → commit 3.
4. Critique rounds 1-2 (orchestrator-scheduled; verdicts appended to this doc).
5. §5 live E2E (pre-dry-run recorded FIRST; synchronous in django only).
6. §7 fresh full gate (orchestrator's detached recipe).
7. Commit 4 (evidence appendix).

---

## 10. Evidence appendix (filled by the orchestrator, 2026-12-08)

### 10.1 Critique verdicts
- ROUND 1 (adversarial, 9 surfaces): **REVISE** — zero code blockers;
  amendments A1 (§6.5 premise corrected: UI cancel stamps completed_at via
  wave-55 H10 views.py:510, API writers.py:471; created_at fallback =
  legacy pre-H10 rows), A2 (E2E archives + step-4 [:5]-truncation
  weakening), A3 (gate judged by PYTEST_EXIT, not a predicted count).
  Shipped diet confirmed sound (thread-id, selectors, idempotency, kill
  switches, zero-readers strengthened by H2-guard + terminal post_save
  approval auto-close verification).
- ROUND 2 (amendment verification + fresh angles): **REVISE** — A1-A3
  verified correct; **B-MAIN (blocking, fix-first adopted)**: the
  FM-archive arm was DEAD CODE in every container
  (`from artifacts import` unresolvable; PYTHONPATH=/app per
  Dockerfile:36-37 + railway-migration.md; orchestrator re-verified all
  legs incl. import failures in django AND celery-events, FM volume with
  no checkpoints/ dir ever, codebase `from src...` convention). Fixed in
  a0882ab. A5 nits applied. B1 (FM PUTs inside per-batch atomic) recorded
  as design note §3-7. B5: handback math must use row-89 MEASURED numbers
  (~12MB/job reclaimed, not the 98MB estimate; steady-state ~flat volume
  under the 8GiB reclaim floor).

### 10.2 TDD
- §4.2 seam test: **RED** on the unfixed tree (ModuleNotFoundError: No
  module named 'artifacts' at scraper/retention.py:163 — the real import
  line, unmocked) -> 2-line fix -> **GREEN** (a0882ab).
- §4.1 idempotency pin: straight GREEN as argued (behavior pin on shipped
  83780ba; double-purge, exact 3/1/0 counters) (aee48e3).
- File-scoped: test_retention_archive.py 35P; test_wave35_retention.py 14P.

### 10.3 Live E2E (full evidence: scratch/wave94_guardian/e2e.md)
- PRE-dry-run verbatim: 162 expired / 6,739 purge threads; 126 diet jobs /
  2,516 diet parent rows.
- Seed: fake completed pk784 (2d old) + fake running pk785 (grace-now),
  real-schema trio (3 rows each); sanity dry-run 127 diet jobs (+1 exact).
- LIVE run 1 (synchronous, django container): DIET ran=True,
  **jobs_dieted=127 (EXACT), checkpoint_rows_deleted=14,317**; PURGED 162
  jobs / 34,220 trio rows; SL 17,859 / TCL 6,165 / STEP 584 (ALL EXACT
  dry-run matches); ARCHIVES jobs_archived=4 / bytes=5,690,126 /
  jobs_failed=0 / over_cap=6; SESSIONS 43,885; MCP ping 56; RECLAIM
  skipped 'jobs_active:[612, 629, 705, 706, 785]' (quiet-coast, running
  fake visible, NO VACUUM FULL); DBSIZE 12,727,647,255.
- Asserts: fake-completed trio 0 / fake-running trio 3 / both job rows
  alive. FM: 11 archive keys exist where ZERO existed pre-fix (tiny 7 +
  big 4; big-4 sum == report bytes to the byte).
- MICRO-RUN (controlled, 1 fake failed job): counter<->disk EXACT
  (1 archived / 246B key present on FM).
- LIVE run 2 (idempotency): **jobs_dieted=127 (scan metric re-counts, as
  pinned), checkpoint_rows_deleted=0**, archives 0/0/0/0, PURGED trio 0,
  reclaim still skipped, no error.
- Cleanup: residue zeros across all 3 tables for both fake threads; fake
  job rows gone.

### 10.4 Full gate
- RUN 1: **PYTEST_EXIT=1** — 1 failed / 7151 passed / 2 skipped / 1
  xfailed (38:43). Sole failure = the new seam test (in-process form
  vulnerable to the suite's own sys.modules["src.artifacts"] stubs — the
  dual-binding parent-attribute trap). 5b5e129 moved the proof to a
  subprocess (cwd=/app, PYTHONPATH=/app): passes standalone AND under a
  deliberately-leaked fake stub (reproducer validated).
- RUN 2: **PYTEST_EXIT=0 — 7152 passed / 2 skipped / 1 xfailed (28:51).**
  (tail -45 recipe for triage.)

### 10.5 Findings carried to the handback (not fixed this wave)
- G6 sharpened: the local nightly purge has been dark since ~Nov 17
  (events-pool); TONIGHT the 03:17-UTC beat send finally executed there
  and was **OOM-killed mid-archive-stream** (events memory.events
  oom_kill 4 -> 5 during the E2E window) — its FM keys persist across the
  rollback, its report never printed, and my concurrent django run blocked
  on its row locks ~15 min. PROD-RISK: `_archive_thread` buffers the
  whole raw trio in RAM (io.BytesIO; 200MB cap -> ~200-400MB RSS peak) —
  any memory-tight events pool dies silently mid-archive. Candidate
  follow-up: stream+gzip incrementally or raise events-pool headroom.
- §6.5 wording nit fixed in this appendix's commit (step-2 sanity "+3"
  was a leftover error: diet_checkpoint_threads counts parent-table rows
  of diet-eligible jobs only, so +1 per newly-eligible fake is exact).

### 10.6 Commits (branch wave-87-perm-simplification; NOTHING pushed)
1. `1a807aa` docs(wave94): plan doc.
2. `a0882ab` fix(wave94): FM-archive arm dead-code import fix + unmocked
   seam regression test.
3. `aee48e3` test(wave94): diet idempotent re-run pin.
4. `5b5e129` test(wave94): seam proof moved to a clean interpreter
   (full-gate pollution fix).
5. THIS commit: evidence appendix.
