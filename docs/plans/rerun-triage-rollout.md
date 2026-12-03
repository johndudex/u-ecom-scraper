# Rerun-triage rollout — waves 76-84 (2026-12-03)

## What this wave adds

A triage layer in front of every restart-shaped rerun ("fix existing scraper = rerun
with instructions + schema"). The intake channel does not matter: the web rerun box,
the partner API, and the MCP `restart_job`-family tool all feed the SAME request-shape
classifier and the SAME lane machinery.

- **Layer 0 (deterministic, in `views.job_restart` before the row exists):** a
  strict-subset / reorder / alias-rename schema diff → lane `1_project`
  (projection-only; seconds; no LLM, no browser, no scraper write). Sole-delta
  declared-unavailable → the honest reply (nothing runs, field stamped).
- **Layer 1 (one cheap small-model call, celery pre-graph):** everything else with a
  real fix intent → lane `2_reextract` / `3_patch` / `4_selective` / `5_full`.
  Parse failure / outage degrades to `4_selective` (today's path).
- **No-intent reruns pay nothing:** a plain no-change restart (the job-736 shape)
  fires NO LLM call, stamps NO lane, writes NO triage rows — byte-identical to
  pre-merge behavior (`is_fix_shaped_rerun` gates the layer on request shape).

## The lane ladder

| Lane | Meaning | What runs | Escalation |
|------|---------|-----------|------------|
| `1_project` | re-project prior output through the new schema | projection + finalize only (no scraper run) | silent → lane 2 (zero rows over a rowed prior / unreadable prior) |
| `2_reextract` | run the EXISTING scraper unchanged + re-project | shared `run_existing_scraper` primitive | silent → lane 3 (exec error / zero rows / newly-required field absent) |
| `3_patch` | tester-first edit-over-write on the existing scraper | graph, patch-policy writer cycle | APPROVAL GATE (see below) → lane 4 |
| `4_selective` | today's selective rescrape (skip site+product, regen code) | the graph exactly as before this wave | unchanged |
| `5_full` | wipe + regenerate | the graph exactly as before this wave | unchanged |

### Escalation approval gates (A4)

- Lanes 1→2 and 2→3 escalate SILENTLY (bounded → bounded; cheaper than the run the
  click already authorized) — recorded decision OD4.
- Lane 3→4 (tester exhaustion at `MAX_TEST_RETRIES=2`) raises a NEW interrupt reason
  `triage_escalation` → the job parks as WAITING_APPROVAL with an Approval row of type
  `triage_escalation`; a human click creates the lane-4 child (lineage preserved,
  `[TRIAGE-ESCALATE]` in notes) and dispatches it. No silent full-workflow spend.
- Lane 4→5 (artifact-integrity class) uses the same approval type via a pre-graph row.

### Book-keeping visible on every triaged job

- `ScrapeJob.triage_lane` (choices `1_project`…`5_full`) + the lane badge on `/jobs/`.
- `scrapers/{slug}/analysis/triage_decision.json`: lane, layer, rationale, schema_diff
  (`added`/`removed`/`renamed`/`unavailable` — removed-by-user and declared-unavailable
  are SEPARATE keys), source_job (lineage binding: parent_job first, newest-completed
  fallback logged), coverage scan, model, input digests, ts.
- Honest stamps: removed-vs-unavailable are never conflated; the finalize PRICE-GATE
  keeps currency-symbol strings when the user's instruction asked for them
  (`[PRICE-GATE] kept N price string(s) with the currency symbol per the user's
  instruction`).

## Kill switch + rollback runbook

`RERUN_TRIAGE` (env, read AT CALL TIME — flip without redeploy), default **on**:

| Value | Effect |
|-------|--------|
| `on` | stamp + route (the new behavior) |
| `observe` | decisions logged as `[TRIAGE-OBSERVE] would run ...`, never stamped — audit without behavior change |
| `off` | every triage entry point inert; byte-identical pipeline |

**Full rollback:** `RERUN_TRIAGE=off` (lanes never fire; untriaged path is today's
path byte-for-byte) and, for the writer patch policy specifically,
`WRITER_REPAIR_POLICY=off` stays the supreme override inside `_derive_repair_policy`
(checked FIRST, before the lane-3 arm). No migration rollback needed: migration 0059
only ADDS a field choice + a tool seed.

**Known fixed classes this wave (live-proven locally, jobs 742-746):** URL-variant
reruns now reuse (slug-first site matching, W76); posted field-notes carry through
(W77); the layer-1 prompt template no longer degrades on its own JSON example
(job 743); lane-3 instruction-only reruns actually reach the writer (tester sees the
requirements — job 744's veto issue; job 745's price-gate issue; both fixed RED-first
with tests in `tests/test_wave81_lane3_patch.py`).

## Remaining rollout steps (NOT executed by this wave)

1. Merge + deploy (single release: G1+G2+lanes 1-3+triage+badges+partner fix-flow).
2. Flip nothing: default is already `on`; use `observe` only if a regression needs
   audit-without-change; `off` only as the emergency stop.
3. Watch the `/jobs/` lane badge + `triage_decision.json` artifacts on real reruns.
