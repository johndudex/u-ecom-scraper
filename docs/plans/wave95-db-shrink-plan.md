# wave-95 — database shrink: failed-trail diet + reclaim quiet-coast fix + FM-archive streaming

**Status: REV 3 (post-critique-2)** — revised in place 2026-12-10 after round-2
adversarial critique: 5 must-fixes (per-table ceiling feasibility, band direction
inversion, diet-leg guard order, diet-leg first-FM-error abort, E2E baseline dial) and
8 recommended/minor findings, all incorporated; REV 3 disposition table below. REV 2
(post-critique-1), same day: 5 must-fix (F1-F5), 6 recommended (F6-F11) and 4 minor
(critique-N12..N15 — that numbering is distinct from the §3.2 test IDs N1-N25) findings,
all incorporated; disposition table below. Settled verdicts carried over untouched:
archive-then-delete per-job atomicity, settings tri-state, surface isolation, tasks.py
read-only, band per-branch mirroring, timezone idiom, cancelled ownership, strict-mode
byte-identity.

Plan date 2026-12-10. Branch `wave-87-perm-simplification`. Plan-only doc; the implementer
writes code. All file:line anchors re-verified against the working tree today (HEAD
`ab0e880`, clean tracked tree; every anchor re-opened and re-checked again during this
REV 3 pass — retention.py, settings.py, both retention test files, the wave55 anchor test,
src/artifacts.py all match the line numbers below). Allowed surfaces: `webapp/scraper/retention.py`,
`webapp/config/settings.py`, NEW files, tests. Explicitly NOT touched: `src/artifacts.py`
(not in surface; read and found sufficient — no change needed), `webapp/scraper/tasks.py`
(concurrently edited; its purge wrapper docstring stays true as-written),
`webapp/scraper/management/commands/*` (not in surface — one accepted gap, §4 Step 6),
`src/ban_guard.py`, `webapp/agents/**`, `webapp/scraper/templates/**` (concurrent guardians).

### REV 2 change log (round-1 critique disposition — all applied)

| # | Sev | Finding | Disposition / where |
|---|---|---|---|
| F1 | BLOCKER | Two live-purge pins seed wait-trigger blockers and run the LIVE reclaim tail — under the new default they poll ~15 real minutes and die on `PYTEST_TIMEOUT=240` | APPLIED — `override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)` specified for `tests/test_retention_archive.py:687` `test_diet_never_touches_resumable` (seeds running + waiting_approval :689-692) and `tests/test_wave35_retention.py:206` `test_parked_and_resumable_statuses_never_purged` (seeds pending/running/waiting_approval :210-212) — §3.1 + Step 5. Re-sweep recorded: these two are the only blocker-seeding live-purge callers (the mcp/wave55 trash/beat tests seed no blockers); Step 5 no longer claims `:509` is the only meaning-changed pin — three are |
| F2 | MAJOR | `exclude_ids` unnecessary and its "zero SELECTs" payoff false (caller-side page filtering still runs the id-cursor page SELECTs nightly forever; SQL-side `id__in` carries an unbounded list) | APPLIED — replaced everywhere by the CUTOFF BAND predicate (`failed AND purge_failed_cutoff <= terminal < diet_failed_cutoff`, plus the NULL-completed fallback branch on `created_at` mirroring the purge's selector retention.py:403-407), empty BY ARITHMETIC at 7/7 → zero queries for the right reason; band ≡ selector-minus-exclude in all orderings (NULL-completed 8 d-old job under dial 7 / purge 30 verifier-checked). §2.1, §3.2 N10/N15, Step 3; "zero SELECTs" wording corrected |
| F3 | MAJOR | No disk-headroom analysis for the first real prod VACUUM FULL (Nov-12: 41 GB rewrite peaked 44.47 GB, DiskFull at 6.9 GiB free on 50 GB, expanded to 80; today a blobs rewrite peaks ≈ DB + live copy + WAL ≈ 88 GB+ vs 80 GB) and item 2 makes reclaim fire routinely | APPLIED — §6 headroom risk row with the math; DB-visible pre-vacuum gate `RETENTION_RECLAIM_DB_CEILING_GB` (default 64, non-strict modes only, named skip `db_over_ceiling:…`; SQL cannot see Railway host free space — stated honestly, that is why the gate is DB-size-based); operator runbook step (§6, volume-size-derived ceiling, `-1` pre-armed) |
| F4 | MAJOR | Job-stall exposure asserted, not analyzed; approved-risk citation narrower than the new behavior; no rewrite-duration measurement at prod scale | APPLIED — §2.2 safety analysis rewritten: under the default EVERY live job's next superstep stalls (not just jobs starting mid-vacuum), and a stall past `EXECUTION_MAX_TIMEOUT` 9600 s (settings :645) / `CELERY_TASK_SOFT_TIME_LIMIT` 12960 s (settings :180-182) converts live jobs into failures; E2E gains a duration-measurement arm (§5 Step 7, ≥2 GB local rewrite timed, extrapolated to 38 GB, number recorded in §6); explicit accepted-risk row keyed to the measurement; runbook rule (live jobs → `-1` defers; proceed-anyway is for the quiet window or operator-invoked); events-slot NOTE (one of 4 slots held, 120 s/300 s beats delayed by wait+vacuum, three slots remain — accepted) |
| F5 | MAJOR | E2E never proves the N>0 wait path in-process (unit N18 patches the interval; done-bar asserted only at unit level) | APPLIED — §5 Step 6 (iv): running sentinel + `RETENTION_RECLAIM_MAX_WAIT_MINUTES=1` → one real ~60 s in-process wait (acceptable in the E2E) → `waited_seconds >= ~55`, `jobs_active_waited == [sentinel id]`, vacuum mock fired; (iii) also pinned to patch the floor big so the local size gate cannot short-circuit |
| F6 | rec | Cheap read-only size floor should be evaluated BEFORE the wait in non-strict mode | APPLIED — §2.2 gate-order split: non-strict order floor → bloat → headroom ceiling → wait; STRICT keeps today's exact order (byte-identical rollback); the skip-value precedence flip under the default is stated and pinned (new N24) |
| F7 | rec | Step 4 must truth-update the retention module docstring (:33-40) and the `_maybe_reclaim` gate list (:314-324); §3.1 must add the wave55 docstring pin | APPLIED — Step 4 item 5; §3.1 paragraph on `webapp/tests/test_wave55_retention_anchor_and_trash.py:430-436` (`test_the_retention_docstring_enumerates_every_parked_status` sweeps `retention.__doc__`) — docstring edits must keep every parked status spelled out |
| F8 | rec | §2.3 compression math wrong: `_json_value` hex-encodes bytea (2x expansion) and hex-of-random caps DEFLATE ≈2x (4 bits entropy per 8-bit hex char), not 3-10x; worst legal 200 MB-raw archive stages ≈100-110 MB vs the 128 MB bound — thin margin | APPLIED — §2.3 point 5 ratio corrected, bound KEPT (margin ~20 MB, thin but real); §6 upload-gulp row reconciled ("worst-case legal ≈105 MB staged / ≈210 MB gulp") |
| F9 | rec | The stage bound narrows archival coverage INDEPENDENTLY of the raw cap — raising `RETENTION_ARCHIVE_CAP_MB` is silently defeated (unarchived deletion via over_cap) | APPLIED — §2.4 row + Step 1 comment requirement state the independence in so many words |
| F10 | rec | Second purge-arm failure mode: archive PUTs run inside the per-batch atomic (:687-714); FM down burns ≤120 s/PUT (`src/artifacts.py:23`) → a 500-id batch can exceed the 13320 s task limit mid-batch → rollback → the id-ASCENDING cursor re-wedges on the same batch nightly; streaming does NOT fix it | APPLIED — §2.1 point 1 second mechanism; §6 residual risk row; first-FM-failure circuit breaker named as a follow-up explicitly OUT of scope |
| N12c | minor | `TestSizeReporting` is 3 tests, not 2 | APPLIED — §3.1 row corrected (:317, :324, :327) |
| N13c | minor | E2E Step 3 `archives.jobs_archived >= 0` is vacuous | APPLIED — §5 Step 3 tightened to `== 1` on the archived fake, with a Step 1 baseline precondition for a shared dev DB |
| N14c | minor | N5 asserts SessionLog children alive but the archive test file's `_seed_job` creates no SessionLog | APPLIED — N5/N15 seed a SessionLog explicitly (§3.2; §5 Step 2) |
| N15c | minor | N18 must patch the poll interval on the module attribute the loop reads at call time | APPLIED — N18 specifies `monkeypatch.setattr(ret, "_RECLAIM_POLL_INTERVAL_S", …)` + driving `ret.time.sleep`/`ret.time.monotonic`; Step 4 requires the loop to read the module constant and the `time` module attrs at call time (no def-time binding) |

### REV 3 change log (round-2 critique disposition — all applied)

| # | Sev | Finding | Disposition / where |
|---|---|---|---|
| R2-1 | BLOCKER | §2.2/Step 4/§6 ceiling gate was ALL-OR-NOTHING on the largest candidate (db + largest live bytes > ceiling → skip everything). On prod (db 50 GB, blobs 38 GB, ceiling 64) that skips ALL candidates forever, discarding the feasible staged descent (writes peak ≈ 57 < 64 fires night 1, reclaims ~14 GB → db ~36; blobs peak ≈ 48-55 fires night 2) | APPLIED — gate is PER-TABLE: `_reclaim_headroom(cur, tables)` reads `pg_total_relation_size` per candidate (§2.2, Step 4 item 2); a candidate is feasible when `db_bytes + its own total bytes ≤ ceiling`; the FEASIBLE SUBSET proceeds in the existing blobs-first `_RECLAIM_ORDER` (the filter, not a reorder, fixes the first shrink); `db_over_ceiling:{db}:{largest_offender}:{bytes}` + no lock ONLY when no candidate is feasible; additive report key `reclaim["tables_dropped_over_ceiling"]` ([names], [] when none) shows why blobs did not fire; N25 stub is per-candidate with a feasible-subset arm; §6 row + runbook step (4) restated (the named skip now means NOTHING fits — e.g. pre-expansion volume); default 64 unchanged |
| R2-2 | MAJOR | Band direction inverted at 3 spots (change-log F2 row, §2.1, Step 3): `[diet_failed_cutoff, purge_failed_cutoff)` is EMPTY for every row (dial 2 / purge 7 demands terminal younger than 2 d AND older than 7 d) | APPLIED — all three restated `terminal ∈ [purge_failed_cutoff, diet_failed_cutoff)`, i.e. `completed_at >= now - purge_days_failed AND completed_at < now - RETENTION_DIET_FAILED_DAYS`, per-branch (the `completed_at IS NULL` fallback branch mirrors the purge's branch-B selector retention.py:403-407 on `created_at`); swept — the plan's worked examples (§2.1 NULL-8 d, N5, N15) and the `[cutoff, cutoff)` arithmetic-empty spellings were already correct and now match |
| R2-3 | MAJOR | Step 3 put the arithmetic-empty guard FIRST, so at defaults the leg returned `{"ran": True, …}` and never reached the master switch → N14's `skipped=="disabled"` failed | APPLIED — Step 3 guard order = master switch (`RETENTION_DIET_ENABLED`) → `days <= 0` → arithmetic-empty (zero queries; a settings read, no SQL) → `tables_absent` → loop; N10/N13/N14 expectations restated against that order; §3.1 wave35 :253 parenthetical corrected (at defaults the leg returns the arithmetic-empty no-op, not `tables_absent` — the `tables_absent` path needs a non-empty band) |
| R2-4 | MAJOR | Diet-failed leg continued per-job after an FM error; an FM stall (TCP-accept-then-hang, 120 s each, src/artifacts.py:23) with a 100-500-job band burns past the 13320 s events task limit → celery kills the task → report lost, `_maybe_reclaim` never runs, nightly repeat | APPLIED — after the FIRST `error` disposition the leg ABORTS: break the loop, keep remaining rows; new leg keys `aborted_on_fm_error: bool` and `jobs_unprocessed_after_abort: int` (§2.1 report keys, Step 3 disposition); stated explicitly this makes the diet leg strictly safer than the purge arm (whose F10 batch wedge remains the out-of-scope follow-up); N7 extended to pin the two keys, its existing asserts unchanged |
| R2-5 | MAJOR | E2E Step 1 baseline ran with NO env overrides → defaults 7/7 → `diet_failed_jobs == 0` structurally, making Step 3's `== baseline + 1` unreachable and `== 1` false-failable on a shared dev DB with in-band rows | APPLIED — Step 1 dry-run now runs under the SAME `-e RETENTION_DIET_FAILED_DAYS=2` as Run A (the dry run reads the dial — §2.1 dry-run keys share the band predicate), so the baseline counts the true band and `== baseline + 1` is meaningful |
| R2-6 | rec | ":846" orphan `§0` ref | APPLIED — points at the header surfaces block (this header, lines 18-22) |
| R2-7 | rec | §5 ground rules ran the Serial-pytest sentence into the paragraph at :703-704 | APPLIED — paragraph break restored before "Serial pytest:" |
| R2-8 | rec | N2's reason for the 30 d purge window was wrong | APPLIED — N2 restated: the window isolates the streaming asserts from the purge arm; the failed leg is out of the way at defaults via the arithmetic-empty band regardless of the purge window |
| R2-9 | rec | N10's counting mock could have shadowed the real archive | APPLIED — N10 specifies a PASS-THROUGH counting wrapper (records the call, then calls the real implementation) so the trio is genuinely archived + deleted |
| R2-10 | rec | Step 7/§6 extrapolation had no safety factor for the Railway network volume | APPLIED — linear extrapolation carried with a stated 5× safety factor (e.g. a 9 min local-linear estimate is booked as ≤45 min), still ≪ the 9600/12960 s budgets |
| R2-11 | minor | The ceiling gate adds a real unmocked `_reclaim_headroom` read to tests that mock every other size source | APPLIED — §3.1 note added (green on any sane dev DB; it is two catalog reads) |
| R2-12 | minor | The docstring brief lacked the cancelled-ownership sub-answer | APPLIED — §2.1 + Step 3 item 5 add "cancelled has no forensic premium" (already dieted unarchived at 24 h, so nothing forensic is lost) |
| R2-13 | minor | ":4.6" header ref was stale shorthand | APPLIED — now "§4 Step 6" |

Prod problem: postgres 50 GB, ~all of it the langgraph checkpoint trio
(checkpoints / checkpoint_blobs / checkpoint_writes). Three changes, all landing in the
nightly 03:17 purge (`scraper.tasks.purge_retention` → `scraper/retention.py`).

---

## 1. Status quo as-built map (verified 2026-12-10)

### 1.1 webapp/scraper/retention.py (941 lines)

| Anchor | Lines | What it is |
|---|---|---|
| module docstring | :1-80 | the parked-status enumeration (:47-48) is PINNED by `webapp/tests/test_wave55_retention_anchor_and_trash.py:430-436` sweeping `retention.__doc__` — any wave-95 docstring edit must keep all four parked names spelled out (§3.1, Step 4 item 5) |
| `_PURGEABLE_FAILED_GROUP` | :113 | (failed, cancelled) — the PURGE set |
| `_DIET_STATUSES` | :119 | (completed, cancelled) — the existing 24 h diet set. NOTE: cancelled is ALREADY dieted unarchived at 24 h (shipped, pinned `test_diet_covers_cancelled` :665); failed is deliberately excluded for D1 forensics (module docstring :115-118) |
| `_CHECKPOINT_TABLES` | :121 | trio, runtime-created (skipped via `to_regclass` until they exist) |
| `DEFAULT_DAYS_FAILED/COMPLETED/BATCH` | :123-125 | 7 / 30 / 500 |
| `_BLOCKING_STATUSES` | :130-138 | pending, running, waiting_approval + 4 parked (captcha, akamai, browser_unavailable, provider_dead) — single source for the beat hook AND the manual `reclaim_checkpoint_space` command (pinned `test_blocking_statuses_single_source` :600) |
| `_RECLAIM_ORDER` / `_RECLAIM_DEAD_FRACTION` | :144-145 | blobs → writes → checkpoints; 0.20 bloat bar |
| `_ARCHIVE_KEY_FMT` | :151 | `checkpoints/{job_id}-job-{job_id}.ndjson.gz` |
| `_archive_enabled` / `_archive_cap_bytes` | :154-159 | `RETENTION_ARCHIVE_ENABLED` (default True) / `RETENTION_ARCHIVE_CAP_MB` (200) |
| `_fm_write` / `_fm_read` | :162-179 | the FM seam; wave-94 G7 fixed the import to `from src.artifacts import write/read` (:171, :177) — pinned by the unmocked subprocess test :187-222 |
| `_json_value` | :182-190 | bytea → `{"__b64__": hex}`; datetime → isoformat; else passthrough |
| `_archive_thread` | :193-245 | **the OOM site.** `buf = io.BytesIO()` :208 buffers the full raw NDJSON of one thread, then `gzip.compress(buf.getvalue())` :238 → ~2x-raw peak (~400-800 MB for a 200 MB-cap tarpit; OOM-killed the 512 MiB celery-events container — wave-94 plan G6/§3.6, "kill #5"). Cap counts RAW bytes mid-stream :229-232 (abort leaves buf at ~cap). Result dict exactly `{archived, bytes, rows, skipped, error}`; `bytes`=len(gz) compressed on success, =raw count on over_cap; `skipped` ∈ tables_absent / over_cap / empty; empty returns BEFORE any FM call :235-237; only the `_fm_write` call is exception-guarded :239-243 |
| `_database_size_bytes` | :255-258 | `pg_database_size` |
| `_vacuum_full_tables` | :261-279 | VACUUM FULL per table, outside any transaction, logs size after each |
| `_reclaim_min_bytes` | :282-283 | `RETENTION_RECLAIM_MIN_GB` (8) |
| `_reclaim_candidates` | :286-305 | pg_stat_user_tables dead-tuple share ≥ 0.20, blobs first |
| `_maybe_reclaim` | :308-371 | **the quiet-coast gate.** Gates: disabled :332-334 → quiet coast :336-344 (ANY non-terminal job → `skipped="jobs_active:{ids≤5}"`, RETURN — the team runs jobs 24/7 so this fires almost every night) → size floor :346-349 → bloat bar :351-355 → vacuum try/except :358-370 (reported, never raised). Report `report["reclaim"] = {ran, skipped, tables, error, database_size_bytes_before/after}`. Docstring :321-322 records the approved risk: "A job starting mid-vacuum WAITS on the lock rather than failing". REV 2: the gate-list docstring (:314-324) and the module docstring's four-gates paragraph (:30-40) are truth-bearing — Step 4 item 5 updates both for the tri-state wait, the scoped coast, the headroom ceiling and the F4 exposure |
| `_expired_dead_end` | :388-409 | purge selector: failed/cancelled `completed_at < now-days_failed` with `created_at` NULL-fallback; completed `created_at < now-days_completed` |
| `_expired_page` | :412-426 | id-cursor page (loop terminates because ScrapeJob rows survive) |
| `_diet_enabled` / `_diet_cutoff` | :429-436 | `RETENTION_DIET_ENABLED` / `RETENTION_DIET_GRACE_HOURS` (24) |
| `_diet_dead_end` | :439-455 | diet selector: completed/cancelled, completed_at anchor + created_at fallback |
| `_diet_page` | :458-466 | id cursor |
| `_diet_checkpoints` | :469-503 | the diet: per-page `transaction.atomic()` trio-only deletes via `_delete_checkpoint_threads`, returns `{ran, skipped, jobs_dieted, checkpoint_rows_deleted}` (jobs_dieted is a SCAN metric that re-counts stale jobs nightly — wave-94 pinned) |
| `_delete_checkpoint_threads` | :506-517 | DELETE per table blobs→writes→checkpoints by thread_id ANY |
| `_delete_job_children` | :520-529 | SessionLog/ToolCallLog/Step |
| `_dry_run_report` | :564-641 | previews purge set (:570-591), diet set `diet_jobs`/`diet_checkpoint_threads` (:593-604), mcp/ping/audit windows |
| `purge_retention` | :644-752 | order: batch loop (:682-725, archive arm :690-714 INSIDE the per-batch atomic — FM PUTs in atomic, wave-94 critique B1, unchanged here) → django sessions :727 → ping rows :731 → mcp calls :735 → admin audit :738 → teams log :741 → **diet :745** → **_maybe_reclaim :748**. Report keys: jobs_purged, checkpoint_rows_purged, 4 child counters, database_size_bytes, archives {disabled, jobs_archived, jobs_skipped_over_cap, jobs_failed, bytes}, diet, beat |

### 1.2 webapp/config/settings.py (661 lines)

- beat `purge-retention` :247-250 — `crontab(hour=3, minute=17)`, daily ONLY; routed to
  `events` :340. Nearest hourly cadence in the topology is `teams-hourly-health` :270-273
  (a Teams notification task — wrong home for DB maintenance) and
  `dispatch-pending-callbacks` :239-242 (30 s delivery sweep).
- `RETENTION_ENABLED` :282, `RETENTION_DAYS_FAILED` :283 (7), `RETENTION_DAYS_COMPLETED`
  :284 (30), `RETENTION_ARCHIVE_ENABLED` :291, `RETENTION_ARCHIVE_CAP_MB` :294 (200),
  `RETENTION_RECLAIM_AUTO` :302, `RETENTION_RECLAIM_MIN_GB` :303 (8),
  `RETENTION_DIET_ENABLED` :310, `RETENTION_DIET_GRACE_HOURS` :311 (24).
- No `statement_timeout`/lock_timeout in DB OPTIONS (DATABASES :83-97; CONN_MAX_AGE 60 +
  health checks; PgBouncer opt-in block :99-106). Global `CELERY_TASK_TIME_LIMIT` :183 =
  13320 s (~3.7 h) — the events container has no per-queue override in
  docker-compose.yml (celery-events block :183-224), so the purge task lives in that 3.7 h
  budget; the vacuum already runs inside it today.

### 1.3 webapp/scraper/tasks.py (READ-ONLY this wave)

`purge_retention` wrapper :7729-7759 — thin, settings-driven. Its docstring's reclaim
sentence stays true. Concurrently edited elsewhere; do not touch.

### 1.4 src/artifacts.py (READ, no change) + file_master/app.py (out of surface, read for facts)

- `write(key, data: bytes) -> int` :41-46 — httpx PUT of the FULL body; 120 s timeout;
  raises RuntimeError on ≥400. `read(key) -> bytes` :57-70 (full content; 404 →
  FileNotFoundError). `_base()` requires `FILE_MASTER_URL` :26-33.
- file_master `PUT /artifacts/{key}` does `body = await request.body()` (app.py:59) — the
  SERVER buffers the whole body regardless. A wire-streaming protocol would not reduce
  FM-side peak and needs file_master edits (out of surface). Conclusion: stream the
  STAGING to disk, upload via the existing full-bytes seam.

### 1.5 Topology facts (docker-compose.yml)

- celery-events: 512 MiB mem_limit (:217) — the OOM container; concurrency=4.
- django: 2 GiB (:102) — E2E runs here, in-process (wave-94 ground rule: never .delay()).
- file-master: ./shared-data:/data (:392), port 8002 — local archives land on the host at
  `shared-data/checkpoints/`.
- postgres: 1 GiB (:20).

### 1.6 Other purge_retention callers (must all stay green)

`tests/test_wave35_retention.py` (9 call sites), `tests/test_retention_archive.py`
(~20), `webapp/tests/test_mcp_ping_purge.py` :76/:110, `webapp/tests/test_mcp_seam.py`
:652/:656, `webapp/tests/test_mcp_operator_auth.py` :1003/:1007/:1020,
`webapp/tests/test_wave55_retention_anchor_and_trash.py` :169/:366/:384 + dry-run command
pin :401. All assert only their own keys → additive report keys are safe. Nothing outside
tests/test_retention_archive.py pins the reclaim skip strings or the archive arm (grepped).

---

## 2. Design decisions

### 2.1 ITEM 1 — failed-trail diet (and the purge-overlap resolution, the #1 critique target)

**Selector = a CUTOFF BAND (REV 2, F2 — replaces REV 1's exclude_ids design; REV 3, R2-2
— direction fixed).** New `_diet_failed_dead_end(now, purge_days_failed)`:
`status = STATUS_FAILED` ONLY, and the terminal anchor must fall in the half-open band
`[purge_failed_cutoff, diet_failed_cutoff)` — i.e. `completed_at >= now - purge_days_failed
AND completed_at < now - RETENTION_DIET_FAILED_DAYS` (the band holds failed trios OLDER
than the diet dial but YOUNGER than the purge window — the opposite spelling
`[diet_failed_cutoff, purge_failed_cutoff)` is empty for every row and was REV 2's error) —
plus the mirror fallback BRANCH for rows with `completed_at IS NULL` (`created_at` in the
same band; per-branch mirroring of the purge's branch-B selector retention.py:403-407, the
same two-anchor idiom as `_diet_dead_end` :439-455; DAYS not hours). The band is EXACTLY `failed-selector MINUS purge-owned ids` in every ordering —
verifier-checked on the interesting case: a NULL-completed failed job created 8 d ago
under dial 7 / purge 30 lands in the fallback band `[now-30d, now-7d)` and is dieted,
identically to the subtractive form — so dry run and live leg share ONE SQL predicate,
with no id-list materialization, no caller-side page filtering, and a nightly rescan
bounded by band width (`purge_days - diet_days` of failed history) instead of by total
failed-job history. Cancelled is deliberately NOT in the set: `_DIET_STATUSES` :119
already owns cancelled at the 24 h grace — and cancelled has no forensic premium (the 24 h
leg diets it UNARCHIVED by shipped design, so nothing forensic is being declined here);
two legs owning cancelled would make the window ambiguous. Failed-only also keeps the new
leg a strict extension of the existing diet.

**The overlap, worked through precisely.** The purge loop (:682-725) runs FIRST in the
same sweep with the same 7 d window (default `RETENTION_DAYS_FAILED=7`), same anchor, and
it deletes the failed trio in every failure mode of its own archive arm: FM outage →
`jobs_failed` + delete anyway (:703-708, "purging anyway"), over-cap → delete anyway
(:709-714), `RETENTION_ARCHIVE_ENABLED=0` → the DELETE at :715 runs unconditionally.
Because the loop pages until exhaustion, after it finishes EVERY failed trio past 7 d is
gone. A failed-diet leg with the same 7 d cutoff therefore selects only job rows whose
trios are already deleted → deletes 0 rows → without further design it is dead code AND a
growing nightly scan (job rows survive forever; nothing marks a job dieted, the wave-94
idempotency pin documents exactly this scan-metric behavior for completed jobs).

**Honest statement of what the leg is for (say this in the module docstring):**
1. It is NOT a crash-recovery net and NOT failure-mode independence: it runs in the same
   task/process as the purge, so an OOM in the archive arm (wave-94 kill #5) kills both.
   Item 3's streaming fix is what actually unblocks deletion. And streaming does NOT cure
   the purge arm's SECOND failure mode (RESIDUAL, named honestly — REV 2, F10): the
   archive PUTs run INSIDE the per-batch atomic (:687 opens it, the archive arm is
   :690-714), and with FM down each failed job burns up to the full httpx timeout — 120 s
   (`src/artifacts.py:23`, `_DEFAULT_TIMEOUT = 120.0`) — in `_fm_write` before
   `jobs_failed` counts it, so a 500-id batch can exceed the 13320 s events task budget
   (settings :183) MID-batch; the whole batch then rolls back and the id-ASCENDING cursor
   (:682-686) restarts at the same first page the next night — the purge re-wedges on the
   same batch nightly until FM recovers. A first-FM-failure circuit breaker (after the
   first `jobs_failed`, stop archiving for the rest of the run) is the right fix and is
   explicitly a FOLLOW-UP, out of this wave's scope.
2. At defaults (7/7) it does zero work and we make that EXPLICIT and FREE — via the
   band, not an exclusion list (REV 2, F2). At 7/7 `diet_failed_cutoff ==
   purge_failed_cutoff`, so the band `[cutoff, cutoff)` is EMPTY BY ARITHMETIC: the leg
   compares the two cutoffs BEFORE ANY QUERY and returns `{"ran": True, "jobs_scanned":
   0, …}` WITHOUT ISSUING ANY QUERY (R2-3: this comparison sits third in the guard
   order, behind the master-switch and `days <= 0` settings reads). This corrects REV 1's claim: "zero SELECTs" is achievable
   ONLY via the arithmetic-empty band — exclude_ids gave neither zero SELECTs (the
   id-cursor page SELECTs still ran nightly forever, growing with failed-job history,
   because job rows are immortal) nor a bounded scan, and an SQL-side `id__in` exclusion
   carries an unbounded exclude list. With the band: healthy 7/7 → `jobs_scanned == 0`,
   zero queries, zero FM calls (pinned, N10); dial `diet_days < purge_days` → the nightly
   rescan is bounded by band width — exactly the operator's declared forensic window,
   not an ever-growing liability.
3. Its actual bytes: the operator dial. `RETENTION_DIET_FAILED_DAYS < RETENTION_DAYS_FAILED`
   shortens the trio's forensic lifetime below the purge window (e.g. 2 d), cutting the
   steady-state trio floor from 7×daily-trio-production to 2×. That only preserves D1 if
   the diet ARCHIVES FIRST — see below. The second use: decoupling trio lifetime from
   children/record lifetime — an operator who raises `RETENTION_DAYS_FAILED` to 30 for
   forensics keeps failed *records* 30 d while the trio is archived + trimmed at 7 d.
4. By owner decision the DEFAULT is 7. At 7/7 the leg reclaims no bytes; the bytes are
   reclaimed by the purge, unblocked by item 3. This plan does not pretend otherwise.

**Archive-before-delete semantics (D1 insurance preserved).** Per eligible job, when
`RETENTION_ARCHIVE_ENABLED`: `res = _archive_thread(...)`; then
- `archived` → delete the trio (insurance secured);
- `skipped == "over_cap"` → delete unarchived — exactly the disposition the purge itself
  applies at :709-714 (disk safety outranks archival completeness), so the diet is never
  harsher than the purge;
- `skipped == "empty"` → nothing to delete, no delete call, and note the empty check
  (:235-237) fires BEFORE the FM upload, so no FM call is spent;
- `error` (FM outage) → **SKIP the delete, keep the rows — and ABORT the leg (R2-4).**
  The purge would have retried at its own window with a possibly-healthy FM; a transient
  outage must not convert the diet into the uninsured deletion the purge exists to
  prevent. And REV 2's continue-per-job is not affordable: an FM stall that accepts the
  TCP connection then hangs burns the full 120 s per job (`src/artifacts.py:23`,
  `_DEFAULT_TIMEOUT = 120.0`), so a 100-500-job band costs 3.3-16.7 h — past the 13320 s
  events task limit (settings :183) → celery kills the task → the nightly report is
  lost, `_maybe_reclaim` never runs, and the wedge repeats nightly. So after the FIRST
  `error` disposition the leg BREAKS the loop and keeps every remaining row unscanned.
  Stated plainly: this makes the diet leg strictly SAFER than the purge arm, whose
  per-batch F10 wedge (point 1 above) remains the out-of-scope follow-up.
When `RETENTION_ARCHIVE_ENABLED=0`: delete unarchived (purge-consistent — the operator has
disabled the insurance and the purge deletes these same rows unarchived at 7 d).

**Shape.** Trio-only via `_delete_checkpoint_threads` (:506) — ScrapeJob row,
error_message, SessionLog/ToolCallLog/Step never touched by the diet. Per job: archive
OUTSIDE any atomic block (does not extend wave-94 critique B1's FM-in-atomic pattern),
delete inside one short `transaction.atomic()`. Leg position: purge loop → sessions/mcp
folds → `_diet_checkpoints` :745 → **`_diet_failed_checkpoints` (NEW)** → `_maybe_reclaim`
:748 — its deletes feed the same dead-tuple bar the reclaim reads.

**Report keys (live).** `report["diet_failed"] = {"ran": bool, "skipped": None|"disabled"|"tables_absent", "jobs_scanned": int, "jobs_dieted": int, "checkpoint_rows_deleted": int, "archives": {"jobs_archived": int, "jobs_skipped_over_cap": int, "jobs_failed": int, "bytes": int}, "aborted_on_fm_error": bool, "jobs_unprocessed_after_abort": int}` (R2-4: `aborted_on_fm_error` is False on every non-aborted path; `jobs_unprocessed_after_abort` counts band jobs never reached after the first-FM-error break — 0 unless aborted).
`report["diet"]` keeps its exact existing shape (pinned territory, wave-94).

**Dry-run keys.** `report["diet_failed_jobs"]`, `report["diet_failed_checkpoint_threads"]`
— computed with the SAME band predicate as the live leg (REV 2, F2: the dry run filters
with the band SQL, NOT by subtracting the purge-expired id set — one predicate, two
consumers, zero drift, and the same arithmetic-empty short-circuit at 7/7). Dry-run
ignores kill switches, matching the existing diet preview (:593-604 computes counts
regardless of `RETENTION_DIET_ENABLED`).

**Kill switches.** `RETENTION_DIET_ENABLED=0` → both legs `skipped="disabled"` (master).
`RETENTION_DIET_FAILED_DAYS=0` → failed leg alone `skipped="disabled"` (same `days <= 0`
guard idiom as the four mcp/teams folds :787, :812, :834, :857). Defaults enact nothing
new: end-state identical to today at 7/7.

### 2.2 ITEM 2 — reclaim quiet-coast fix: bounded wait, then proceed anyway, with a scoped coast (hybrid b+c)

**Why not defer-and-retry (a).** The purge beat fires daily at 03:17 only (settings
:247-250); there is no hourly maintenance beat to piggyback. On-the-hour retry needs
either (i) a NEW hourly beat entry + durable marker (redis key or a table — new state, new
task, new route, a third surface to test), or (ii) celery countdown/self-requeue chains —
not durable across Railway deploys/restarts (a daily-deploy fleet loses the chain), and
with a 24/7 fleet the coast may never clear, so defer can defer forever: the exact bug we
are fixing, now with extra machinery. `teams-hourly-health` (:270-273) is a Teams
notification task — hanging DB maintenance off it is wrong altitude.

**Chosen semantics.** New env `RETENTION_RECLAIM_MAX_WAIT_MINUTES`, default **15**, tri-state:
- `-1` → strict legacy coast: any `_BLOCKING_STATUSES` job → `skipped="jobs_active:{ids}"`,
  byte-identical to today (this is the rollback dial);
- `0` → no wait, proceed immediately;
- `N > 0` → poll the coast every `_RECLAIM_POLL_INTERVAL_S` (module constant, 60.0; the
  loop must READ the module attribute at call time and take its sleeper and clock from
  the module-level `time` import — `time.sleep`/`time.monotonic` — so N18 can drive both,
  N15c) until quiet or N minutes elapse, then **proceed anyway**. The ACCESS EXCLUSIVE
  lock makes a starting/running writer WAIT, not fail — the pre-approved risk
  (settings :300-301, retention docstring :321-322, offload plan §6).
`RETENTION_RECLAIM_AUTO=0` stays gate #1 (kill switch, unchanged first position :332).

**Scoped coast for the WAIT trigger (option c inside b).** New module constant
`_RECLAIM_WAIT_BLOCKERS = (pending, running, waiting_approval)` — the statuses that write
checkpoint rows now (pending starts within a pool-slot; waiting_approval resumes into
writes). The four parked statuses are EXCLUDED from the wait trigger: they write nothing
while parked (admission-park, 15 min re-probe, 24 h TTL) so including them only burns the
wait window and recreates never-quiet; if one resumes mid-vacuum it becomes a lock-waiter
exactly like a fresh job — identical approved risk. `_BLOCKING_STATUSES` (:130-138) stays
UNTOUCHED: it remains the manual `reclaim_checkpoint_space` command's strict gate (pin
`test_blocking_statuses_single_source` :600-605 stays green; the command keeps refusing —
operator-directed timing is a human at a console, and its refusal message is pinned
:426-438).

**Gate order — REV 2 split by mode (F6).** STRICT (`-1`) keeps TODAY'S exact order —
kill switch → coast → size floor → bloat bar → vacuum — byte-identical, which is what
makes `-1` the rollback dial. NON-STRICT (`>= 0`, incl. the default) hoists the CHEAP
read-only gates ahead of the potentially minutes-long wait: kill switch → size floor
(:346-349 shape, one `pg_database_size`) → bloat bar (:351-355 shape, one catalog read) →
headroom ceiling (below) → scoped wait → vacuum. Rationale: post-shrink steady state is a
sub-floor DB, and without the hoist every night carrying ANY
pending/running/waiting_approval job would burn 15 polled minutes before reporting
`size_below_threshold` anyway. The hoist FLIPS one observable precedence, stated on
purpose: under the default a blocked-and-small DB reports `size_below_threshold:{n}`
where STRICT reports `jobs_active:{ids}`; a blocked DB where NO candidate fits under
the ceiling reports `db_over_ceiling:…` (R2-1: per-table feasibility — a partial fit is
not a skip, it is a filtered vacuum); only a blocked-and-eligible DB pays the wait. Deterministic
either way, pinned in N24.

**Pre-vacuum headroom ceiling — REV 2 (F3), REV 3 (R2-1: PER-TABLE, not
all-or-nothing), DB-visible only.** Honest constraint first: SQL CANNOT see host-volume
free space on Railway (no exec path into the internal-only DB — the same reason the beat
hook exists, railway-db-offload-plan.md D3), so the gate reasons from DB-visible sizes.
New env `RETENTION_RECLAIM_DB_CEILING_GB`, default **64**: before any vacuum,
`_reclaim_headroom(cur, tables)` reads `pg_database_size(current_database())` ONCE and
each candidate's `pg_total_relation_size` PER CANDIDATE; a candidate is FEASIBLE when
`db_bytes + its own total bytes <= ceiling`; the vacuum proceeds with the FEASIBLE
SUBSET in the existing blobs-first `_RECLAIM_ORDER` (the filter preserves the order —
nothing is re-sorted, and the filter is what makes the FIRST shrink reachable), and the
excluded names land in the new additive report key
`reclaim["tables_dropped_over_ceiling"]` (candidate order, `[]` when none). ONLY when NO
candidate is feasible does the gate skip with the named reason
`db_over_ceiling:{db_bytes}:{largest_offender}:{largest_offender_bytes}` and take no
lock. Why per-table rather than REV 2's single-largest test (R2-1): the old test would
skip EVERY candidate on today's prod forever (db 50 GB + blobs 38 GB = 88 > 64),
discarding the feasible staged descent — writes (+checkpoints) peak ≈ 57 < 64 and fire
night 1, reclaiming ~14 GB (db → ~36); night 2 blobs' own peak ≈ 48-55 fits (a
dead-heavy table's post-rewrite copy is far smaller than its pre-rewrite
`pg_total_relation_size`, so using total size as the input errs CONSERVATIVE for exactly
the tables this wave exists to shrink). Why a new
env and not `RETENTION_RECLAIM_MIN_GB` semantics: that dial is a FLOOR ("healthy small DB,
don't bother", default 8, pinned :598) — overloading it into a ceiling inverts its
meaning, entangles two unrelated operator decisions, and would contaminate the
byte-identical strict path; a separate ceiling is one more number the runbook owns
(§6). Why 64 by default: the gate is part of the NEW proceed-anyway safety envelope, and
64 GiB = 80% of the current 80 GB prod volume — the default encodes "a rewrite that would
push DB + copy past 64 GiB is not auto-safe on today's volume"; the operator RAISES it
when the volume grows (runbook, §6). Known consequence, restated for the per-table gate
(R2-1): on today's prod (DB 50 GB, blobs ~38 GB) the nightly report carries
`tables_dropped_over_ceiling: ["checkpoint_blobs"]` while the fits-under-64 tables
descend — blobs alone does not fit next to a 50 GB db, and that skip is loud and named
in the report, NOT a silent never-fires; it ends when the operator expands the volume
and raises the ceiling or completes the supervised staged shrink (which, per the
arithmetic above, the gate now lets START). Non-strict modes only: in `-1` mode today's behavior is
reproduced bit-for-bit with no new gate, per the rollback contract.

**Safety analysis of proceed-anyway (REV 2, F4 — exposure quantified, not asserted).**
VACUUM FULL takes ACCESS EXCLUSIVE per trio table for minutes-to-hours on a 38 GB
rewrite. REV 1 understated the exposure ("a job STARTING mid-vacuum waits"): under the
DEFAULT, EVERY live job's NEXT SUPERSTEP stalls for wait + vacuum — the langgraph saver's
INSERTs into the locked table block on every superstep of every
pending/running/waiting_approval job, not just jobs born mid-vacuum. That converts live
jobs into FAILURES if the stall outruns their budgets: past `EXECUTION_MAX_TIMEOUT`
9600 s (settings :645) or tripping `CELERY_TASK_SOFT_TIME_LIMIT` 12960 s (settings
:180-182) the job dies. No rewrite-duration measurement exists at prod scale, so this
wave MEASURES one (E2E Step 7: ≥2 GB local rewrite timed, extrapolated linearly to
38 GB, number recorded in §6) and the §6 accepted-risk row is keyed to that number —
realistic rewrites are minutes, not hours, and 9600/12960 s dwarf them — but the
runbook rule stands regardless: on prod nights with live jobs the `-1` dial defers;
proceed-anyway is for the quiet window or an operator-invoked run. Secondary, bounded
effect (NOTE): the vacuum occupies ONE of the events pool's 4 slots
(docker-compose.yml:189) for wait+vacuum, delaying the 120 s park-resumer beats (settings
:218, :227) and the 300 s watchdog beat (:194) by that duration; three slots remain and
it is queueing delay only — accepted. Celery-side, nothing new fires: the purge task's
own budget is 13320 s (settings :183), the vacuum already lives inside it today, and the
wait adds ≤ 15 min. The polling loop runs OUTSIDE any transaction (autocommit, one
indexed count per poll) — no idle-in-transaction growth, and no statement_timeout exists
to clip the vacuum (DB OPTIONS :83-97; unchanged from today, it already runs).

**Report keys (additive).** `reclaim["waited_seconds"]: int` (0 on immediate/quiet paths),
`reclaim["jobs_active_waited"]: list[int]` (≤5 sample observed when proceeding past
blockers; `[]` when the coast was quiet — parked jobs are never listed, by the scoping
above). Existing skip values preserved verbatim: `disabled`, `size_below_threshold:{n}`,
`no_bloat`, `jobs_active:{ids}` (strict mode only). TWO additive keys join them (R2-1):
`reclaim["tables_dropped_over_ceiling"]: list[str]` (candidates filtered out of the
vacuum by the per-table ceiling, `[]` when none — this is how the nightly report shows
WHY blobs did not fire) and ONE new skip value:
`db_over_ceiling:{db_bytes}:{largest_offender}:{largest_offender_bytes}` (non-strict
modes only — the F3 ceiling gate, emitted only when NO candidate fits; the strict
rollback path never emits it). The gate-order split also
reorders WHICH existing value wins when several gates would skip (the F6 precedence flip,
stated above, pinned in N24). `database_size_bytes_before/after`, `tables`, `error`,
`ran` unchanged; the `_database_size_bytes` call order is unchanged
(before :346 / after :363) so the mocked-sequence pins stay valid — the ceiling read is a
SEPARATE helper (`_reclaim_headroom(cur, tables)`: `pg_database_size` once + a
`pg_total_relation_size` PER CANDIDATE over its own cursor), NOT a third
`_database_size_bytes` call,
precisely so the `[BIG, BIG, SMALL]` side_effect pin at :497 stays valid.

### 2.3 ITEM 3 — FM-archive streaming (bounded RAM)

Facts that bound the design (§1.4): `src.artifacts.write` takes full bytes and the FM
server buffers full bodies anyway; `src/artifacts.py` is out of surface. Therefore the
smallest correct change is: **stream the gzip onto a disk temp file, then upload the
staged file through the existing `_fm_write` seam.** No new module is required (nothing in
`src/artifacts.py` needs to change; retention internals live module-level in retention.py
by house style), and every existing pin that mocks `ret._fm_write` keeps working because
the seam and its call signature are unchanged.

Rewrite `_archive_thread` (:193-245) in place:

1. Guards and the result dict are IDENTICAL: `{archived, bytes, rows, skipped, error}`;
   `checkpoint_tables_present()` first (`skipped="tables_absent"`).
2. `tempfile.TemporaryDirectory(prefix="ret-archive-")` → stage file `stage.ndjson.gz`;
   `gzip.GzipFile(fileobj=..., mode="wb")` with the default compresslevel 9 — same level
   as today's `gzip.compress` (:238).
3. Same row iteration (table order blobs→writes→checkpoints :212, `SELECT * WHERE
   thread_id`, `fetchmany(500)` :219, same per-row `{"table":…, "row": _json_value…}`
   line bytes) — the DECOMPRESSED payload is byte-identical to today; compressed bytes may
   differ in deflate block boundaries (every pin parses the archive; none asserts exact
   compressed bytes).
4. Cap semantics unchanged: RAW bytes counted during streaming; `total_raw > cap` →
   `skipped="over_cap"`, `bytes=total_raw`, abandon the stage (TemporaryDirectory cleans
   up) — same mid-stream abort as :229-232, but the peak is now one fetch batch instead of
   a ~cap-sized BytesIO.
5. NEW staged bound: after `gz.close()` (close writes the CRC32 trailer + final flush —
   the gzip integrity requirement), if `stage.size > RETENTION_ARCHIVE_STAGE_MAX_MB`
   (new env, default **128**; `0` = reuse `RETENTION_ARCHIVE_CAP_MB`) →
   `skipped="over_cap"`, `bytes=total_raw` — the SAME skip reason, so the caller's
   `jobs_skipped_over_cap` counter (:709-714) counts it and the disposition (purge
   unarchived) is unchanged. Compression math, REV 2-corrected (F8): `_json_value`
   (:182-190) hex-encodes every bytea — 2x EXPANSION before compression — and hex of
   random bytes carries 4 bits of entropy per 8-bit hex char, so DEFLATE floors at ~2x of
   the RAW payload: the worst LEGAL case (a full 200 MB-raw cap of all-random blobs)
   stages at ≈100-110 MB against the 128 MB bound — a ~20 MB margin, THIN but real, and
   exactly why the bound stays at 128 (it only fires beyond the raw cap's own worst case).
   Mixed/mostly-text NDJSON compresses far better (typical archives land well under
   40 MB staged); the bound caps the upload gulp against the worst legal payload, not a
   hypothetical pathological one.
6. `rows == 0` → `skipped="empty"` BEFORE any FM call (unchanged, :235-237 semantics).
7. Upload: `data = stage.read_bytes()` → `_fm_write(key, data)`. RAM peak = staged size +
   httpx request copy ≈ ≤ 256 MB at the bound (≈ 210 MB for the worst LEGAL payload,
   ~105 MB staged — F8) — versus today's
   ~2x-raw ≈ 400-800 MB for a tarpit, and the tarpit case itself now aborts at the raw cap
   with only a fetch batch in RAM. `bytes = len(data)` = staged size (identical meaning to
   today's `len(gz)`).
8. Exception surface unchanged: only the `_fm_write` call is guarded (:239-243 semantics);
   a DB error during the SELECT/serialize phase still propagates.

`load_checkpoint_archive` (:50-61, `gzip.GzipFile(fileobj=BytesIO(raw))` over
`_fm_read`) is the round-trip proof and stays untouched.

### 2.4 Settings blast radius (REV 2: FOUR new envs, one comment block each in the retention area :276-311)

| Env | Default | Semantics | Kill/rollback |
|---|---|---|
| `RETENTION_DIET_FAILED_DAYS` | 7 | failed-trio diet window (DAYS); `0` disables the failed leg; master `RETENTION_DIET_ENABLED=0` kills both legs | dial `0`, or master switch |
| `RETENTION_RECLAIM_MAX_WAIT_MINUTES` | 15 | `-1` strict legacy coast (rollback to wave-94 behavior); `0` proceed immediately; `N>0` wait ≤N min for a quiet (scoped) coast then proceed anyway | `RETENTION_RECLAIM_AUTO=0` (gate #1, unchanged) or dial `-1` |
| `RETENTION_ARCHIVE_STAGE_MAX_MB` | 128 | staged compressed-file bound; `0` = reuse `RETENTION_ARCHIVE_CAP_MB`; over → `skipped="over_cap"` (purge proceeds). REV 2 (F9): this bound narrows archival coverage INDEPENDENTLY of the raw cap — an operator raising `RETENTION_ARCHIVE_CAP_MB` above what stages under 128 MB is SILENTLY defeated (staged > bound → `over_cap` → the job is deleted UNARCHIVED via the purge's own over-cap disposition: no error, INFO log only). The Step 1 comment must say this in so many words | raise BOTH envs together to widen coverage; `0` ties the bound to the raw cap |
| `RETENTION_RECLAIM_DB_CEILING_GB` | 64 | NEW (REV 2, F3; REV 3, R2-1 per-table): pre-vacuum headroom ceiling applied PER CANDIDATE — a candidate is vacuumed when `pg_database_size` + its own `pg_total_relation_size` fits under it; over-ceiling names are reported in `tables_dropped_over_ceiling`; the `db_over_ceiling:…` skip fires only when NO candidate fits; non-strict modes only; a DB-visible proxy for host headroom (SQL cannot see the Railway volume — stated in §2.2) | `0`/negative disables in place; the runbook (§6) derives it from the volume size |

Defaults enact the intended fixes (that is the wave) — including the ceiling default:
the default reclaim cannot DiskFull a correctly-sized 80 GB volume — and each fix has an
explicit one-dial rollback to byte-identical prior behavior. No existing env changes value.

---

## 3. Test plan (TDD-first)

### 3.1 Existing-pin inventory and classification

`tests/test_retention_archive.py`:

| Pin | Line | Class |
|---|---|---|
| `test_fm_seam_resolves_src_artifacts` | :187 | KEEP byte-identical (subprocess; unaffected) |
| `test_failed_job_archived_before_delete` | :224 | KEEP — `_fm_write` mock still receives the full compressed bytes; key, NDJSON shape, `__b64__` round-trip, pre-delete order, counters unchanged |
| `test_completed_job_purges_without_archive` | :251 | KEEP |
| `test_over_cap_skips_archive_but_still_purges` | :265 | KEEP — raw cap still mid-stream; `writes == []`; purge proceeds |
| `test_kill_switch_disables_archiving_only` | :280 | KEEP |
| `test_fm_failure_logs_and_purges_anyway` | :296 | KEEP |
| `TestSizeReporting` (3 — REV 2 correction, N12c) | :316-330 | KEEP — `:317` report-carries-size, `:324` completed-window-default, `:327` settings-default |
| `TestLoader` (2) | :344-399 | KEEP — the gzip CRC-trailer round-trip proof |
| `TestPgSizeReport` | :409 | KEEP |
| `TestReclaimGuard` (2, manual command) | :426-456 | KEEP — command untouched |
| `TestAutoReclaim.test_fires_when_large_quiet_and_bloated` | :489 | KEEP — quiet coast → wait loop no-ops → fires; `_database_size_bytes` call order unchanged ([BIG, BIG, SMALL] :497 survives because the ceiling gate reads via the separate `_reclaim_headroom` helper, not a third `_database_size_bytes`) |
| `TestAutoReclaim.test_skips_while_jobs_active` | :509 | UPDATE for new semantics — add `override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)`; asserts the strict skip string + vacuum-not-called (it becomes the rollback-mode pin). F1: NOT the only meaning-changed pin — :687 and wave35 :206 change meaning too (Step 5 lists all three) |
| `test_skips_below_threshold` | :519 | KEEP — no blockers → no wait; green under BOTH gate orders |
| `TestAutoReclaim.test_kill_switch` | :529 | KEEP |
| `test_skips_when_no_bloat` | :538 | KEEP |
| `test_vacuum_failure_reported_not_raised` | :550 | KEEP |
| `test_dry_run_never_reclaims` | :564 | KEEP |
| `test_candidates_filter_and_blobs_first_order` | :574 | KEEP |
| `TestAutoReclaim.test_settings_pins` | :594 | UPDATE — add `RETENTION_RECLAIM_MAX_WAIT_MINUTES == 15` |
| `test_blocking_statuses_single_source` | :600 | KEEP — `_BLOCKING_STATUSES` untouched |
| `TestCheckpointDiet.test_diet_deletes_completed_after_grace` | :623 | KEEP |
| `test_diet_respects_grace_window` | :643 | KEEP |
| `test_diet_completed_at_fallback` | :653 | KEEP |
| `test_diet_covers_cancelled` | :665 | KEEP |
| `test_diet_never_touches_failed` | :676 | KEEP assertions, refresh comment only — still GREEN at defaults (a 2 d-old failed is above BOTH cutoffs; the 7/7 band is empty, so the failed leg never scans it); docstring re-worded to name the dial (the bite is `RETENTION_DIET_FAILED_DAYS < 7`, archived-first) |
| `test_diet_never_touches_resumable` | :687 | UPDATE (REV 2, F1 — REV 1 wrongly said KEEP): it seeds `running` + `waiting_approval` + `captcha_blocked` (:689-692 via `_seed_done_job`) then calls `self._purge()`, which runs the LIVE reclaim tail — under the new default the first two are wait-trigger blockers, so the test would poll ~15 real minutes and die on `PYTEST_TIMEOUT=240`. Add `@override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)` (strict = zero wait). The diet assertions themselves are KEEP (failed leg is STATUS_FAILED only) |
| `TestCheckpointDiet.test_kill_switch` | :702 | KEEP — `report["diet"]` shape untouched |
| `test_dry_run_reports_diet_but_deletes_nothing` | :715 | KEEP — additive dry-run keys don't disturb it |
| `TestCheckpointDiet.test_settings_pins` | :729 | UPDATE — add `RETENTION_DIET_FAILED_DAYS == 7` |
| `test_diet_rerun_is_idempotent` | :735 | KEEP (wave-94 pin) |
| `test_diet_runs_before_reclaim` | :767 | KEEP — the failed leg appends nothing to `order`; `["diet","vacuum"]` still holds |

`tests/test_wave35_retention.py`: `test_purges_expired_deadends_spares_everything_else`
:173 KEEP (old_failed is purge-processed → below the band's lower edge at defaults),
`test_parked_and_resumable_statuses_never_purged` :206 UPDATE (REV 2, F1 — REV 1 wrongly
said KEEP): seeds `pending`/`running`/`waiting_approval` (:210-212) + four parked, then
calls LIVE `purge_retention(days_failed=0, days_completed=0)` :221 — under the new
default the first three are wait-trigger blockers, so the reclaim tail would poll ~15
real minutes into the `PYTEST_TIMEOUT=240` kill → add
`override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)` (zero wait, byte-identical);
the zero-purge assertions are KEEP, `test_windows_are_independent`
:228 KEEP, `test_id_cursor_terminates_when_job_rows_persist` :240 KEEP,
`test_absent_checkpoint_tables_skipped_not_fatal` :253 KEEP (REV 3, R2-3: at its
defaults the failed leg returns the ARITHMETIC-EMPTY no-op — guard (3) precedes the
`tables_absent` guard — so the pin stays green untouched; `tables_absent` needs a
non-empty band, e.g. dial 2), `test_dry_run_reports_without_deleting` :265 KEEP,
`test_django_sessions_folded_in` :277 KEEP, `TestWiring` :301-338 KEEP, `TestManagementCommand`
:341-356 KEEP. All wave-94 additions live in test_retention_archive.py (grepped; no other
file pins these surfaces — §1.6).

`webapp/tests/test_wave55_retention_anchor_and_trash.py` (REV 2, F7): `:430-436`
`test_the_retention_docstring_enumerates_every_parked_status` sweeps `retention.__doc__`
for EVERY parked status (`{STATUS_CHOICES} - {completed, failed, cancelled}`) — the
module docstring's parked enumeration (:47-48) is PINNED. Step 4's docstring truth
updates must keep all four parked names spelled out (captcha_blocked, akamai_blocked,
browser_unavailable, provider_dead); an edit that paraphrases them away goes RED here.
The file's other `purge_retention` callers (:169/:366/:384, dry-run command pin :401)
seed NO blocker statuses → no wait exposure, stay green untouched (F1 re-sweep, §1.6).

REV 3 (R2-11) NOTE: the per-table ceiling gate adds one REAL unmocked `_reclaim_headroom`
read — two catalog queries (`pg_database_size` once + `pg_total_relation_size` per
candidate, on its own cursor) — to tests that mock every other size source (`:489`,
`:519`, N18, N24). Green on any sane dev DB (dev sizes fit under the default 64 GB, so
the gate passes through); do not reflexively add it to mocked side_effect sequences — it
reads its own cursor, so adding it there corrupts the sequence pins it exists to protect.

### 3.2 NEW tests (tests/test_retention_archive.py; N-numbers for the step list)

Item 3 — streaming:
- **N1 `test_archive_stage_is_disk_backed`** (the RED→GREEN): run a purge over an archived
  failed job with `ret._fm_write` mocked; capture the fileobj `gzip.GzipFile` was given
  (monkeypatch `gzip.GzipFile` with a wrapper recording `fileobj`) and assert it has a
  real `.name` on disk (not `io.BytesIO`). RED on today's tree (BytesIO :208), GREEN after
  the rewrite. Structural bounded-RAM pin.
- **N2 `test_archive_roundtrip_through_staged_stream`**: failed job + trio with a 512 KB
  random bytea and a multibyte-UTF8 blob; purge with the purge window dialed to 30 d
  (R2-8 corrected reason: the wide window keeps the PURGE arm from deleting the seed
  trio mid-test, isolating the streaming asserts — the failed leg needs no such
  provision, being out of the way at defaults via the arithmetic-empty band regardless
  of the purge window); `_parse_archive(writes[0][1])` → 3 tables present, hex
  blob round-trips exactly, multibyte intact (streaming did not corrupt the CRC-framed
  stream).
- **N3 `test_staged_bound_skips_over_cap`**: `RETENTION_ARCHIVE_STAGE_MAX_MB=1` + ~3 MB
  random blob (raw under the 200 MB cap, compressed over 1 MB) → `skipped="over_cap"`
  counted in `jobs_skipped_over_cap`, `writes == []`, job still purged.
- **N4 `test_archive_thread_result_dict_keys_frozen`**: direct `_archive_thread` call →
  key set exactly `{archived, bytes, rows, skipped, error}` (guards caller :699-714).

Item 1 — failed diet:
- **N5 `test_failed_diet_bites_below_purge_window`**: `RETENTION_DIET_FAILED_DAYS=2`;
  failed job terminal 3 d ago + trio; `purge_retention(days_failed=7, days_completed=90)`
  with `_fm_write` mocked → purge skips it (3 d-old ∈ band `[now-7d, now-2d)`, outside the
  purge window); `diet_failed.ran`, `jobs_dieted==1`,
  `checkpoint_rows_deleted==3`, `archives.jobs_archived==1`, correct key, trio == 0, job
  row + SessionLog children alive. REV 2 (N14c): SEED the SessionLog child explicitly
  (`models.SessionLog.objects.create(job=job, …)`) — this file's `_seed_job` (:117-125) /
  `_seed_done_job` (:128-134) create NO children; the sibling diet test does exactly this
  at :627.
- **N6 `test_failed_diet_archives_before_delete`**: same seed; assert the FM write was
  captured (key exists in `writes`) AND trio gone — D1 order, same pattern as :224.
- **N7 `test_failed_diet_keeps_rows_on_fm_error`**: `_fm_write` raises → trio KEPT,
  `archives.jobs_failed==1`, `checkpoint_rows_deleted==0` (insurance never destroyed on a
  transient outage). R2-4: also `aborted_on_fm_error is True` and
  `jobs_unprocessed_after_abort == 0` (its single band job is the one that errored —
  proving the loop did NOT continue; existing asserts unchanged).
- **N8 `test_failed_diet_over_cap_deletes_unarchived`**: tiny `_archive_cap_bytes` mock +
  big seed → trio deleted, `jobs_skipped_over_cap==1`, `writes == []` (purge-consistent
  disposition).
- **N9 `test_failed_diet_unarchived_when_archive_disabled`**: `RETENTION_ARCHIVE_ENABLED=False`
  + dial 2 → trio deleted, no writes (purge-consistent when the insurance is off).
- **N10 `test_failed_diet_default_is_noop_fast_path`**: failed terminal 8 d ago + trio,
  ALL defaults, `purge_retention(days_failed=7, days_completed=30)` → purge archives +
  deletes it; wrap `ret._archive_thread` with a counting PASS-THROUGH wrapper (R2-9: the
  wrapper records the call and then invokes the REAL implementation — the trio is
  genuinely archived and the assert is about the count, not a shadow) → exactly ONE
  invocation (the purge's), `diet_failed["jobs_scanned"] == 0` — pins the EMPTY-BAND
  fast path (REV 2, F2: at 7/7 the band `[cutoff, cutoff)` is empty by arithmetic →
  guard (3) of the R2-3 order short-circuits with zero queries) and the honest "no
  bytes at 7/7" story.
- **N11 `test_failed_diet_respects_window_and_fallback`**: failed terminal 6 d ago (dial 7,
  purge 30 d) → intact; failed with `completed_at=NULL`, created 8 d ago → dieted via the
  created_at fallback.
- **N12 `test_failed_diet_covers_failed_only`**: cancelled terminal 8 d ago (dial 7, purge
  30 d) → counted under `diet.jobs_dieted` (the 24 h leg), NOT `diet_failed` — single
  ownership pinned.
- **N13 `test_failed_diet_dial_zero_disables`**: `RETENTION_DIET_FAILED_DAYS=0` →
  `diet_failed.ran is False`, `skipped == "disabled"`, trio intact (R2-3: the `days <= 0`
  guard is (2), behind the master switch, which is at its default True here — so
  `disabled` wins before the arithmetic-empty path can return `ran: True`).
- **N14 `test_master_diet_switch_kills_failed_leg`**: `RETENTION_DIET_ENABLED=False` →
  `diet_failed.skipped == "disabled"` (kept out of :702 so that pin stays byte-identical).
  R2-3: the master switch is guard (1), checked BEFORE the arithmetic-empty comparison —
  REV 2's arithmetic-first order returned `ran: True` at defaults and made this test
  fail; the fixed order makes it pass without touching its asserts.
- **N15 `test_dry_run_previews_failed_diet`**: failed 3 d-old + failed 10 d-old (both with
  trios AND one seeded SessionLog each — N14c), dial 2, `dry_run=True` →
  `diet_failed_jobs == 1` (REV 2, F2: the dry run applies the SAME band predicate as the
  live leg — the 10 d-old is BELOW the band's lower edge `[now-7d, now-2d)`, not
  "subtracted"; one predicate, no drift), `diet_failed_checkpoint_threads` counts the
  band survivors, `diet_checkpoint_threads` semantics unchanged, nothing deleted.
- **N16 `test_failed_diet_runs_before_reclaim`**: mock `_diet_checkpoints`,
  `_diet_failed_checkpoints`, `_vacuum_full_tables` with order-appending fakes →
  `["diet", "diet_failed", "vacuum"]`.
- **N17 settings pin** (into the :729 test): `RETENTION_DIET_FAILED_DAYS == 7`.

Item 2 — reclaim coast:
- **N18 `test_reclaim_proceeds_after_bounded_wait`**: running job seeded;
  `RETENTION_RECLAIM_MAX_WAIT_MINUTES=1`. REV 2 (N15c) — patch what the loop ACTUALLY
  reads: `monkeypatch.setattr(ret, "_RECLAIM_POLL_INTERVAL_S", 15.0)` (module attribute,
  read at call time per Step 4) and drive the clock —
  `monkeypatch.setattr(ret.time, "sleep", fake)` where `fake` advances a
  `monkeypatch.setattr(ret.time, "monotonic", …)` fake clock by the poll interval per
  call (the loop takes sleeper AND clock from the module-level `time` import; without the
  clock fake a 60 s deadline would run in real time). `_database_size_bytes`
  `[BIG, BIG, SMALL]`; `_reclaim_candidates` `["checkpoint_blobs"]`; `_vacuum_full_tables`
  fake → `ran is True`, vacuum called, `waited_seconds >= 55` (deadline reached) and
  `jobs_active_waited == [running_id]`.
- **N19 `test_reclaim_parked_jobs_do_not_trigger_the_wait`**: ONLY a `captcha_blocked` job;
  default dial; vacuum fake → fires with `waited_seconds == 0`, `jobs_active_waited == []`
  (parked excluded from the wait trigger; documented as identical lock-wait risk on resume).
- **N20 `test_reclaim_strict_mode_is_the_rollback`**: dial `-1` + running job →
  `skipped.startswith("jobs_active")`, vacuum not called (REV 2, F1: :509 is updated to
  exactly this dial — Step 5 lists all three updated pins; N20 stays as the explicit
  in-class pin).
- **N21 `test_reclaim_disabled_beats_blockers`**: `RETENTION_RECLAIM_AUTO=0` + blockers →
  `skipped == "disabled"` (gate order pin).
- **N22 `test_reclaim_report_keys_additive`**: quiet path → `waited_seconds == 0`,
  `jobs_active_waited == []` present as keys; asserts against the mocked-sequence pin :489.
- **N23 settings pin** (into :594): `RETENTION_RECLAIM_MAX_WAIT_MINUTES == 15` and (REV 2)
  `RETENTION_RECLAIM_DB_CEILING_GB == 64`.
- **N24 `test_size_floor_and_bloat_precede_the_wait_non_strict`** (REV 2, F6): running job
  seeded, DEFAULT dial, `_database_size_bytes` → `_SMALL`, `_vacuum_full_tables` wired to
  AssertionError → `skipped.startswith("size_below_threshold")`, vacuum not called, AND
  `waited_seconds == 0` (the floor short-circuits BEFORE the wait loop; under STRICT the
  same seed reports `jobs_active:{ids}` — that precedence flip is the pin). Companion
  strict arm in the same test: dial `-1` → `jobs_active` skip (today's order preserved).
- **N25 `test_reclaim_skips_when_over_db_ceiling`** (REV 2, F3; REV 3 R2-1
  per-candidate shape): default dial,
  `override_settings(RETENTION_RECLAIM_DB_CEILING_GB=1)`, `_database_size_bytes` →
  `_BIG`, `_reclaim_candidates` → `["checkpoint_blobs"]`, and `ret._reclaim_headroom`
  PATCHED with a PER-CANDIDATE stub (e.g. `{"db_bytes": 2 * 2**30, "tables":
  {"checkpoint_blobs": 2**30}}` — a mapping keyed by candidate, NOT a single-largest
  tuple; the helper is its own seam precisely so tests drive it without a huge DB;
  mocking `_database_size_bytes` alone does NOT reach it), `_vacuum_full_tables` →
  AssertionError → `skipped.startswith("db_over_ceiling")`, vacuum not called,
  `waited_seconds == 0` (ceiling gate precedes the wait; the skip fires only because NO
  candidate fits). FEASIBLE-SUBSET arm (R2-1, the prod night-1 path):
  `_reclaim_candidates` → `["checkpoint_blobs", "checkpoint_writes"]`, stub
  `{"db_bytes": 2 * 2**30, "tables": {"checkpoint_blobs": 4 * 2**30, "checkpoint_writes":
  100 * 2**20}}` → vacuum IS called with exactly `["checkpoint_writes"]` (order
  preserved, over-ceiling name filtered out), `tables_dropped_over_ceiling ==
  ["checkpoint_blobs"]`, `ran is True`. Companion strict arm: dial `-1` + the same tiny
  ceiling + no blockers → vacuum STILL fires (the ceiling gate does not exist in strict
  mode — the byte-identical rollback proven).

Protocol per wave-94: write the test first, run it against the unmodified tree, record
RED/GREEN honestly. Only N1 is expected RED-by-design; everything else is expected
straight GREEN against current code (behavior pins) or RED only after its knob exists —
N24/N25 are RED until Step 4's gate order + ceiling land (same honest-recording rule);
N18/N24 need the Step 2 `import time` + `_RECLAIM_POLL_INTERVAL_S` constant; N25 needs
the Step 4 `_reclaim_headroom` seam to exist.

---

## 4. Implementation steps (dependency order)

### Step 1 — settings (webapp/config/settings.py)
Add the FOUR envs with house-style comment blocks beside their siblings:
`RETENTION_DIET_FAILED_DAYS` after :311; `RETENTION_ARCHIVE_STAGE_MAX_MB` after :294;
`RETENTION_RECLAIM_MAX_WAIT_MINUTES` after :303; `RETENTION_RECLAIM_DB_CEILING_GB` after
that (REV 2, F3). Each comment states default, semantics, kill switch, and the
approved-risk/overlap rationale in the voice of the neighbors. The
`RETENTION_ARCHIVE_STAGE_MAX_MB` comment MUST state (F9) that the stage bound narrows
archival coverage independently of `RETENTION_ARCHIVE_CAP_MB` — raising the raw cap alone
is silently defeated (staged > bound → `over_cap` → unarchived deletion via the purge's
own disposition); the ceiling comment states the PER-CANDIDATE rule (R2-1: db + own bytes per
candidate; `db_over_ceiling` only when nothing fits) and points at the §6 runbook
(derive it from the volume size; SQL cannot see host free space). No existing line changes value. Update the two
settings-pin tests (N17, N23 — N23 gains the ceiling default).

### Step 2 — ITEM 3 first (webapp/scraper/retention.py)
It unblocks everything: item 1's archive-first diet and the purge's own arm both depend on
a non-OOM archive.
1. `import tempfile, time` additions; module constant `_RECLAIM_POLL_INTERVAL_S = 60.0`
   (used by step 4; landing it here avoids a second diff).
2. Add `_stage_bound_bytes()` reading `RETENTION_ARCHIVE_STAGE_MAX_MB` (0 → cap).
3. Rewrite `_archive_thread` per §2.3 (N1 RED first → implement → N1-N4 GREEN).
4. Re-run the full archive class: all KEEP pins green (:187-:307, :344-:399).
5. ruff check/format on the file.

### Step 3 — ITEM 1 (webapp/scraper/retention.py) — REV 2: the band, not an exclusion
1. `_diet_failed_cutoff()`; `_diet_failed_dead_end(now, purge_days_failed)` — STATUS_FAILED
   only, SQL band `terminal ∈ [purge_cutoff, diet_cutoff)` on `completed_at` (R2-2:
   `completed_at >= now - purge_days_failed AND completed_at < now -
   RETENTION_DIET_FAILED_DAYS`) plus the `completed_at IS NULL` fallback branch on
   `created_at` (§2.1; per-branch mirroring of the purge's branch-B selector
   retention.py:403-407, same idiom as `_diet_dead_end` :439-455);
   `_diet_failed_page(now, purge_days_failed, after_id, limit)`
   — id cursor over the band, NO caller-side id filtering (F2).
2. `_diet_failed_checkpoints(now, batch_size, days_failed)` — GUARD ORDER (R2-3; each
   guard is a settings read, no SQL until the loop): (1) master switch
   `RETENTION_DIET_ENABLED=0` → `{"ran": False, "skipped": "disabled", …}` (FIRST, so
   N14 passes at defaults); (2) `RETENTION_DIET_FAILED_DAYS <= 0` → the same `disabled`
   shape (N13); (3) arithmetic-empty — `RETENTION_DIET_FAILED_DAYS >= days_failed` makes
   the band `[purge_cutoff, diet_cutoff)` empty by arithmetic → return `{"ran": True,
   "skipped": None, "jobs_scanned": 0, "jobs_dieted": 0, "checkpoint_rows_deleted": 0,
   "archives": {…zeros}}` with ZERO queries (a settings comparison, not a probe; F2,
   pinned N10); (4) tables absent → `skipped="tables_absent"`; (5) band page loop. Per
   eligible job: the §2.1 disposition, per-job atomic delete, counters as specified —
   AND the R2-4 abort: after the FIRST `error` disposition BREAK the loop and keep the
   remaining rows unscanned (`aborted_on_fm_error=True` +
   `jobs_unprocessed_after_abort`); no per-job FM error ever continues the leg.
3. `purge_retention`: NO `purged_ids` collection (F2 — nothing to exclude); init
   `report["diet_failed"]` beside `"diet"` (:676-677); call the failed leg between :745
   and :748, passing `days_failed` so BOTH cutoffs derive from one argument.
4. `_dry_run_report`: `diet_failed_jobs` counts the SAME band predicate (one predicate,
   two consumers — no subtraction, F2), `diet_failed_checkpoint_threads` from the band ids
   (:593-604 neighborhood); band-empty case reports 0 without querying.
5. Module docstring: add the wave-95 paragraph stating the overlap conclusion verbatim
   (§2.1 point 1-4 INCLUDING the F10 residual batch-wedge mechanism AND the R2-4
   first-FM-error abort with its rationale, AND the cancelled-ownership sub-answer —
   "cancelled has no forensic premium": the 24 h leg already diets it unarchived) — the
   honest framing is a done-bar item, not decoration; keep every parked status spelled
   out (:47-48).
6. N5-N17 GREEN; whole-file run green.

### Step 4 — ITEM 2 (webapp/scraper/retention.py) — REV 2: mode-split gate order
1. `_RECLAIM_WAIT_BLOCKERS` constant (pending, running, waiting_approval) with a comment
   explaining the parked exclusion and why `_BLOCKING_STATUSES` stays untouched.
2. NON-STRICT branch (`max_wait >= 0`), NEW gate order per §2.2/F6: size floor → bloat
   bar → `_reclaim_headroom(cur, tables)` ceiling (R2-1: reads `pg_database_size` ONCE
   plus `pg_total_relation_size` PER CANDIDATE via its OWN cursor queries — NOT a third
   `_database_size_bytes` call, so the `[BIG, BIG, SMALL]` pin :497 stays valid; returns
   `{"db_bytes": int, "tables": {name: total_bytes, …}}`, the per-candidate shape N25
   drives) → scoped wait loop → vacuum on the FEASIBLE SUBSET (db_bytes + own bytes ≤
   ceiling, in the existing `_RECLAIM_ORDER`; non-fitting names go to
   `reclaim["tables_dropped_over_ceiling"]` and are not vacuumed). EVERY candidate over
   the ceiling → `skipped="db_over_ceiling:{db_bytes}:{largest_offender}:{bytes}"`
   BEFORE the wait, no lock taken. Wait loop: poll
   `_RECLAIM_WAIT_BLOCKERS` every `_RECLAIM_POLL_INTERVAL_S` — READ the module attribute
   at call time, and take BOTH the sleeper and the clock from the module-level `time`
   import (`time.sleep`, `time.monotonic`; N15c/N18) — until quiet or deadline, tracking
   `waited_seconds`; on deadline proceed with `jobs_active_waited`.
3. STRICT branch (`max_wait == -1`): the EXACT existing sequence — coast (:336-344) →
   floor (:346-349) → bloat (:351-355) → vacuum (:358-370) — byte-identical, NO ceiling
   gate; this IS the rollback dial (F3/F6).
4. Common: keep the `report["reclaim"]` assignment (:330) and the `before` call position
   (:346) semantics.
5. DOCSTRING TRUTH (REV 2, F7): update the module docstring's four-gates paragraph
   (:30-40) and `_maybe_reclaim`'s gate list (:314-324) for the tri-state wait, the
   scoped coast (parked excluded from the WAIT trigger only), the proceed-anyway default
   and the headroom ceiling — while PRESERVING the parked-status enumeration at :47-48
   (pinned by webapp/tests/test_wave55_retention_anchor_and_trash.py:430-436). The
   :321-322 "A job starting mid-vacuum WAITS…" sentence stays true and gains the F4
   exposure (every live job's next superstep waits).
6. N18-N25 GREEN; :509/:687/wave35:206 updated per Step 5; whole-file run green.

### Step 5 — the updated pins, explicitly (REV 2, F1 — THREE, not one)
All three seed wait-trigger blockers AND run the LIVE reclaim tail, so all three get
`@override_settings(RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1)` (strict = zero wait,
byte-identical to today):
1. `tests/test_retention_archive.py:509` `test_skips_while_jobs_active` — comment names
   the new default (wait-then-proceed) and the rollback dial; becomes the strict-mode pin
   (N20's twin).
2. `tests/test_retention_archive.py:687` `test_diet_never_touches_resumable` — seeds
   running + waiting_approval (:689-692); without the dial it polls ~15 real minutes and
   dies on `PYTEST_TIMEOUT=240`. Diet assertions unchanged.
3. `tests/test_wave35_retention.py:206` `test_parked_and_resumable_statuses_never_purged`
   — seeds pending/running/waiting_approval (:210-212); same exposure, same dial.
Re-sweep (recorded, critique-verified): every OTHER live `purge_retention` caller (§1.6,
including the mcp/wave55 trash/beat tests) seeds NO blocker statuses — nothing else
changes meaning; everything else in §3.1 is untouched or additive.

### Step 6 — accepted gap (documented, no edit)
`webapp/scraper/management/commands/purge_retention.py` dry-run prints a fixed key set
(:67-82) and is NOT in the allowed surface, so the CLI dry-run will not print the new
`diet_failed_*` counts (the live `--write` dump at :83-84 and the report dict do; the beat
report carries them). The operator preview for the failed dial is `python manage.py shell`
→ `retention.purge_retention(dry_run=True)`. Note it in the handback; a one-line command
addition is a trivial follow-up when the surface frees up.

### Step 7 — verification
Section 5 (E2E) then section 7 (gate + ruff). Evidence to `scratch/wave95_guardian/e2e.md`
(`git ls-files scratch/` must stay empty — never committed).

---

## 5. Local E2E plan (full stack, in-process, django container)

Ground rules (wave-94 §5 carry-over): everything inside `docker compose exec -T django …`
(2 GiB, zero OOMs); NEVER `.delay()`/celery for the purge; the shared dev DB must never
take a real VACUUM FULL ON THE LANGGRAPH TRIO — the reclaim is asserted at skip level
only, any direct `_maybe_reclaim` probe mocks `_vacuum_full_tables`, and the REV 2 Step 7
duration probe takes its real VACUUM FULL on a THROWAWAY table only (dropped after).

Serial pytest (REV 3, R2-7: paragraph break restored — this rule had been run into the
sentence above): `pgrep -af pytest` must
be empty before each launch; LOCAL JOB CAP ≤ 2 — this E2E seeds rows directly and launches
zero scrape jobs.

- **Step 0 pre-flight**: `docker compose --profile full up -d` (all healthy);
  `pgrep -af pytest || true` (must be empty); `git ls-files scratch/` (empty);
  `docker compose exec -T postgres psql -U scraper -d scraper -tAc "SELECT relname,
  n_live_tup FROM pg_stat_user_tables WHERE relname IN
  ('checkpoints','checkpoint_blobs','checkpoint_writes')"`.
- **Step 1 pre dry-run (record)**: in-container, WITH THE RUN A DIAL (REV 3, R2-5:
  `-e RETENTION_DIET_FAILED_DAYS=2`, exactly as Step 3 launches it — the dry run reads
  the dial because its preview keys share the live leg's band predicate, §2.1
  dry-run-keys paragraph; under bare defaults the band is arithmetic-empty at 7/7 and
  the baseline would structurally record 0, making Step 3's `== baseline + 1`
  unreachable and `== 1` false-failable on a shared dev DB carrying in-band rows):
  `python manage.py shell -c "from scraper import retention as r; import json;
  print(json.dumps(r.purge_retention(dry_run=True), default=str))"` — record
  `jobs_expired`, `diet_jobs`, `diet_failed_jobs`, `database_size_bytes` (new keys must
  be present — done-bar). REV 2 (N13c): these counts are also the BASELINE for Step 3's
  equality asserts — the dev DB is shared, so if it carries other in-band failed rows
  (baseline N > 0), Step 3 asserts `== baseline + 1`, not `== 1`.
- **Step 2 seed** (real langgraph live schema, wave-94 seed pattern): (a) failed job
  terminal-stamped 3 d ago with a trio whose blob is 1 MB of random bytes (streaming
  proof) — Run A target; (b) failed job terminal 8 d ago with a trio — Run B target;
  (c) completed job 2 d old with a trio — existing-diet control. Seed ONE SessionLog
  child on each fake (REV 2, N14c: children are not created by any seeding helper here).
  Print the pks.
- **Step 3 Run A (the dial bites; streaming archive; FM write for real)**:
  `docker compose exec -T -e RETENTION_DIET_FAILED_DAYS=2 -e RETENTION_RECLAIM_AUTO=0
  django python manage.py shell -c "from scraper.tasks import purge_retention; import
  json; print(json.dumps(purge_retention(), default=str))"` — purge window stays 7 d so
  Run A's 3 d-old failed fake is diet-failed territory. Asserts: `diet_failed.ran is True`;
  `diet_failed.jobs_dieted >= 1`; `diet_failed.archives.jobs_archived >= 1`;
  `diet_failed.archives.jobs_failed == 0`; trio rows of the fake == 0; its ScrapeJob row +
  a seeded SessionLog survive; `reclaim.skipped == "disabled"` (deterministic; no vacuum).
  REV 2 (N13c): the top-level `report["archives"]["jobs_archived"] >= 0` assert was
  VACUOUS — tighten to `== 1` (the run's only archive is the Run A fake), or
  `== baseline + 1` when the Step 1 baseline is non-zero. On the HOST:
  `shared-data/checkpoints/{id}-job-{id}.ndjson.gz` EXISTS and grows ≈ the staged size.
- **Step 4 archive integrity**: host-side `gzip -t` on the key, then in-container
  decompress + parse: all three `table` values present, the 1 MB blob's `__b64__` hex
  equals the seeded bytes (CRC-framed stream survived streaming), and
  `manage.py load_checkpoint_archive {id}` (unmocked `_fm_read` over real FM HTTP)
  restores exactly 3 rows with identical blob bytes.
- **Step 5 Run B (default fast-path pin)**: fresh exec with default envs (+ still
  `RETENTION_RECLAIM_AUTO=0`), same in-process purge → the 8 d failed fake is PURGE-deleted
  (`archives.jobs_archived >= 1` — the wave-94-fixed arm firing) and
  `report["diet_failed"]["jobs_scanned"] == 0` (REV 2, F2: the empty band at 7/7 — zero
  queries); Run A's fake re-counts 0 rows.
- **Step 6 reclaim coast probe (NO lock ever taken)**: in-container, with
  `ret._vacuum_full_tables` mocked to record: (i) call `ret._maybe_reclaim({})` under
  defaults → it must NOT return a `jobs_active` skip on parked-only blockers; record the
  honest skip (locally expected `size_below_threshold:…`); (ii) seed a running sentinel,
  override `RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1` → `skipped.startswith("jobs_active")`;
  (iii) override to `0` with the sentinel present, `_vacuum_full_tables` STILL mocked, and
  `_database_size_bytes` patched BIG + `_reclaim_candidates` → `["checkpoint_blobs"]` (REV
  2: under the non-strict order the floor/bloat gates run FIRST, so without this patch a
  small dev DB would `size_below_threshold`-skip before the coast is ever reached) →
  `ran is True` path reached without any real lock (the mock absorbs the vacuum);
  (iv) REV 2 (F5 — the N>0 wait path, proven in-process, not only in unit N18): with the
  sentinel still running, override `RETENTION_RECLAIM_MAX_WAIT_MINUTES=1`, keep the (iii)
  mocks, and make ONE real timed call — the loop polls at the real 60 s interval, so this
  arm costs ~60 s wall (acceptable in the E2E) → `reclaim.ran is True` (vacuum mock),
  `waited_seconds >= 55`, `jobs_active_waited == [sentinel_id]`. Then delete the sentinel.
- **Step 7 rewrite-duration measurement (REV 2, F4a — a REAL VACUUM FULL, never on the
  trio)**: in-container, create a THROWAWAY probe table (NOT checkpoints/* — the shared
  dev-DB ground rule above holds):
  `CREATE TABLE reclaim_timing_probe (id serial primary key, payload bytea)`; batch-insert
  ≥2 GiB of random bytea (e.g. 4096 rows × 512 KiB via psycopg `execute_values` in
  ~100-row batches — minutes); `CHECKPOINT`; time
  `ret._vacuum_full_tables(cur, ["reclaim_timing_probe"])` wall-clock; record duration_s
  and `pg_total_relation_size` before/after in `scratch/wave95_guardian/e2e.md`;
  `DROP TABLE reclaim_timing_probe` (residue 0). Extrapolate LINEARLY to the 38 GB prod
  blobs rewrite (VACUUM FULL cost ≈ linear in live bytes; single local docker volume, no
  WAL shipping — record both caveats), then carry the linear number with a stated 5×
  SAFETY FACTOR (R2-10: the Railway network volume is slower than local docker — e.g. a
  9 min local-linear estimate is booked as ≤45 min, still ≪ the 9600/12960 s budgets)
  and write THAT carried number into §6's accepted-risk row. This measurement is what §6's "minutes not hours" claim is keyed to —
  if it comes back HOURS, STOP and re-open the risk row instead of shipping the default.
- **Step 8 idempotent second Run A** (same env as Step 3): `diet_failed.
  checkpoint_rows_deleted == 0`, `jobs_scanned` re-counts only stale survivors, Step 4
  asserts still hold.
- **Step 9 cleanup (our rows only)**: delete the three fakes' trio rows + ScrapeJob rows +
  seeded children; `from src.artifacts import delete` for the two FM keys; verify residue 0
  (`reclaim_timing_probe` gone) and `git ls-files scratch/` still empty. Record everything
  in `scratch/wave95_guardian/e2e.md`.

---

## 6. Risks, kill switches, rollback

| Risk | Assessment | Mitigation / kill / rollback |
|---|---|---|
| Failed dial too aggressive (`RETENTION_DIET_FAILED_DAYS=1`) shortens forensics | Operator choice; D1 preserved by archive-first + FM-error-skip; over-cap deletion is the purge's own disposition | dial `0`; master `RETENTION_DIET_ENABLED=0`; no migration — env rollback redeploys old behavior instantly |
| Proceed-anyway stalls EVERY live job's next superstep for wait+vacuum (REV 2, F4 — exposure wider than the approved-risk citation, stated not hidden) | The langgraph saver blocks on the locked trio table on every superstep of every pending/running/waiting_approval job; a stall outrunning `EXECUTION_MAX_TIMEOUT` 9600 s (settings :645) / tripping `CELERY_TASK_SOFT_TIME_LIMIT` 12960 s (settings :180-182) converts live jobs into FAILURES. ACCEPTED ON MEASUREMENT (E2E Step 7): realistic blobs rewrites are minutes — the implementer records the timed ≥2 GB local rewrite + its 38 GB extrapolation, carried with a 5× safety factor for the Railway network volume (R2-10: a 9 min local-linear number is booked as ≤45 min), HERE: measured 18.0 s @ 2,133 MB local docker volume (E2E Step 7, table dropped after; independent orchestrator probe 32.0 s @ 2.3 GB — the slower of the two governs) → 38 GB blobs linear ≈ 5.3-9 min → booked ≤45 min at the 5× Railway-volume safety factor — and 9600/12960 s dwarf it; table-scoped lock leaves other tables' writes running; parked jobs unaffected until resumed (then they wait like anyone else); events pool: 1 of 4 slots held, 120 s/300 s beats (settings :218/:227/:194) delayed by wait+vacuum, three slots remain — accepted | on prod nights with live jobs dial `RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1` (defer — runbook below); proceed-anyway is for the quiet window or operator-invoked; gate #1 `RETENTION_RECLAIM_AUTO=0`; `-1` is the byte-identical rollback |
| First real prod VACUUM FULL DiskFulls the volume MID-rewrite (REV 2, F3) | Repo history: the Nov-12 41 GB rewrite peaked 44.47 GB (both copies resident) and hit DiskFull at 6.9 GiB free on a 50 GB volume (expanded 50→80; railway-db-offload-plan.md :58-65 = the method + resize guidance). Today: DB 50 GB + blobs ~38 GB live → a blobs rewrite peaks ≈ DB + new live copy + WAL ≈ 88 GB+ vs the 80 GB volume; and item 2 makes reclaim fire ROUTINELY where today the coast never clears — a gate-less default would DiskFull and stall fleet writes until rollback | pre-vacuum gate `RETENTION_RECLAIM_DB_CEILING_GB=64` (default), applied PER CANDIDATE (R2-1): a candidate is vacuumed when DB + its own bytes fit under the ceiling, so on today's prod the smaller tables descend (writes peak ≈ 57 < 64) while blobs is held out and NAMED in `tables_dropped_over_ceiling`; the hard skip `db_over_ceiling:…` fires before any lock only when NOTHING fits (e.g. a pre-expansion volume) — a DB-visible proxy ONLY (SQL cannot see Railway host free space — honest limitation, §2.2); runbook below (measure volume free + blob live bytes before the first prod fire; `-1` pre-armed); misconfiguration skips with a named reason instead of wedging writes |
| FM outage can still WEDGE the purge batch nightly (REV 2, F10 — residual, out of scope) | Archive PUTs run inside the per-batch atomic (:687-714); FM down burns ≤120 s/PUT (`src/artifacts.py:23`), so a 500-id batch can exceed the 13320 s budget mid-batch → rollback → the id-ASCENDING cursor re-wedges on the same first batch nightly until FM recovers; streaming (item 3) does NOT fix this | none this wave — named residual; a first-FM-failure circuit breaker is a scoped follow-up; mitigate operationally (FM health before the 03:17 window) |
| Vacuum + wait exceeds the events task budget | Wait ≤ 15 min; the vacuum already runs in this budget today | dial `-1`/`0`; observe `reclaim.error` in the report |
| Staged temp file disk use in celery-events | ≤ stage bound per job, transient, container FS (not RAM); raw-cap aborts leave only a fetch batch; TemporaryDirectory cleans both success and abort paths | `RETENTION_ARCHIVE_STAGE_MAX_MB` down; disk-full surfaces as the existing exception path (task dies, next night retries) |
| Upload gulp (staged + httpx copy) still too big for 512 MiB | Worst ≈ 2 × 128 MB = 256 MB vs today's 400-800 MB; REV 2 (F8): the worst LEGAL payload (200 MB raw all-random-blob; hex-of-random caps DEFLATE ≈2x) stages ≈105 MB → gulp ≈210 MB; typical mixed NDJSON lands well under 40 MB staged | lower the stage bound; the true fix (chunked wire upload) is blocked by the FM contract (`await request.body()`) and out of surface — documented residual |
| Report-key drift | All new keys additive; `report["diet"]` and `report["archives"]` shapes frozen by pins | N4 + existing pins |
| Local nightly purge still silently dying in the 512 MiB events container (wave-94 G6, out of scope) | Streaming likely clears the OOM (peak 400-800 MB → ≤ ~260 MB) but the container diagnosis remains a follow-up | none this wave; E2E runs in-process in django by design |
| Concurrent-guardian collisions | retention.py, settings.py, tests are wave-95-only; tasks.py/commands untouched; no agent/template/ban_guard edits | surface discipline as listed |

**Operator runbook — before the first prod reclaim fires (REV 2, F3c/F4c).** (1) On
deploy night, measure the volume's free space and the trio's bytes
(`pg_total_relation_size` + `n_live_tup` per table, `pg_database_size` total). (2) Set
`RETENTION_RECLAIM_DB_CEILING_GB` ≈ 0.8 × volume GB (default 64 matches today's 80 GB
volume); raise it only after a volume expansion. (3) Fire on a quiet window: on a night
with live jobs dial `RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1` (defers the reclaim, purge
unaffected); `RETENTION_RECLAIM_AUTO=0` defers indefinitely. (4) Watch the first beat
report: `tables_dropped_over_ceiling` naming `checkpoint_blobs` is EXPECTED on today's
50 GB DB until the operator-supervised staged shrink completes — the fits-under-64
tables descending first IS the fix working (R2-1), and the hard skip
`db_over_ceiling:…` now means NOTHING fit under the ceiling (e.g. a pre-expansion
volume). The gate skipping is the SAFE outcome; DiskFull mid-vacuum is the outcome this
gate exists to prevent. (5) Keep the FM `shared-data` budget in mind for the
archives themselves (~15 GB approved, offload plan D4).

Rollback overall: every change is env-gated with a byte-identical prior-behavior dial; no
schema/migration; revert = redeploy previous image or set the three dials
(`RETENTION_DIET_FAILED_DAYS=0`, `RETENTION_RECLAIM_MAX_WAIT_MINUTES=-1`,
`RETENTION_RECLAIM_AUTO=0`). The ceiling gate needs no separate rollback dial — it only
exists in non-strict modes, so `-1` removes it too; `RETENTION_RECLAIM_DB_CEILING_GB=0`
disables it in place.

---

## 7. Gates

Serialize ALL pytest runs — before each: `pgrep -af pytest || true` must be empty; keep
`PYTEST_TIMEOUT=240` set. File-scoped first:

```
docker compose exec -T django bash -c 'cd /app/webapp && PYTEST_TIMEOUT=240 python -m pytest /app/tests/test_retention_archive.py -q; echo EXIT=$?'
docker compose exec -T django bash -c 'cd /app/webapp && PYTEST_TIMEOUT=240 python -m pytest /app/tests/test_wave35_retention.py -q; echo EXIT=$?'
```

Full gate (owner-specified, run exactly):

```
docker compose exec -T django bash -c 'cd /app/webapp && nohup bash -c '\''PYTEST_TIMEOUT=240 python -m pytest /app/tests/ /app/webapp/ -q 2>&1 | tail -3; echo PYTEST_EXIT=${PIPESTATUS[0]}'\'' > /app/w95_full_gate.txt 2>&1 < /dev/null & echo BG-STARTED'
```

Judge by `PYTEST_EXIT=0` and the real tail line (counts drift; wave-94 plan §4.1 rule).
ruff on touched files only:

```
docker compose exec -T django bash -c 'cd /app && ruff check webapp/scraper/retention.py webapp/config/settings.py tests/test_retention_archive.py tests/test_wave35_retention.py && ruff format --check webapp/scraper/retention.py webapp/config/settings.py tests/test_retention_archive.py tests/test_wave35_retention.py'
```

Commit discipline: scratch/ never staged (`git ls-files scratch/` empty at every commit
point); no production edits beyond the surfaces listed in the header block (the
"Allowed surfaces" paragraph near the top of this document).
