---
name: scraper-job-lifecycle-monitoring
description: "Use after create_job returns, or whenever the user asks whether a job is done, stuck, or failed. Polling semantics over the three-state projection: why parked jobs are not failures, sane cadence and give-up heuristics, mid-run sample peeks, and when cancel_job is appropriate."
---

# Job lifecycle monitoring

How to poll a job so you neither give up early nor misread a park as a
failure.

## (a) The polling tool

`get_job_status` is THE polling tool. Branch on `state` only:
`inprogress`, `scraper_ready`, or `failed`. `internal_status` is read-only
support detail — never branch on it.

## (b) inprogress includes parks

`inprogress` covers queued, running, and approval pauses AND the parked
transient states (browser, provider, or admission parks). Parks
auto-resume on their own: never re-create the job, never treat a park as
a failure.

## (c) Cadence and wall clock

A job typically runs 10–60 minutes; long walls are legitimate. Poll every
30–60 seconds early, then back off to minutes. A job that looks stale is
not dead until `state` is `failed`.

## (d) Peek mid-run

Watch `sample_available` flip to true — the moment it does, fetch
`get_job_sample` (up to 5 records, never paginated) to show the user real
data before completion. A 404 `not_ready` on the sample means "poll,
don't spam".

## (e) scraper_ready is success

`scraper_ready` means completed. A completed zero-item run is still
`scraper_ready` — check `output_available`, `scraper_available`, and
`item_count` before promising data. `fields_unavailable` on a completed
job means the site itself lacks those fields: platform-declared, not a
bug — report it, don't retry it.

## (f) failed does not mean empty

`failed` does NOT imply no data: the sample (and sometimes the output)
may still be retrievable — salvage them. Read `failure.code`
(`cancelled`, `captcha_blocked`, `akamai_blocked`, `pipeline_failed`,
`internal_error`) and `phases` to tell the user where it died. `rerun_of`
chains a re-run to its root job id.

## (g) Abandoning

`cancel_job` is destructive and idempotent — confirm with the user first;
terminal jobs are reported, not re-cancelled. Give-up heuristic: hours of
`inprogress` with no phase movement → suggest cancelling or contacting
the operator; don't loop forever.

## Re-attaching after a session loss

`list_jobs` returns your jobs newest-first, up to 100 per page. There is
no state filter — filter client-side; `created_since` is the only
server-side filter.
