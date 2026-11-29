---
name: scraper-new-site-playbook
description: "Use when the user wants to scrape a site, a list of item URLs, listing pages, or search results and no job exists yet. The end-to-end path from pre-checks through input_mode choice, field specification, and create_job, including both 409 recovery branches. Start here before the first create_job on a host."
---

# New-site scraping playbook

End-to-end procedure for going from "scrape this site" to a live job id:
intake decisions, field specification, and both 409 recovery branches.

## (a) Pre-check the site

Call `check_site` with the site URL first. A known site returns its
platform, content type, site name, and the sorted union of field names ever
learned for the host — seed `target_fields` from it. An unknown site
returns exactly `{known_site: false, platform: null}` and nothing else;
proceed to discovery or ask the user.

## (b) Optional live field discovery

`discover_fields` renders the sample item page in a browser and returns
candidate field names plus a flat schema. It is expensive — one browser
render and one AI pass per call, up to about 45 seconds — and strictly
budgeted per key: never parallel-fire it, space calls out, and honor
`Retry-After` on any 429. An empty `fields` list with `source` "none" is a
valid success, not a failure. Homepage URLs are rejected
(`homepage_url`) — always send a sample ITEM page.

## (c) Pick the input mode

| You have | Use | With |
|---|---|---|
| Exact item URLs | `url_list` | `item_urls` — up to 10,000, deduplicated server-side |
| Category or listing pages | `list_page` | `listing_urls` — up to 50, all sharing the sample URL's registrable domain |
| Only a search query | `search_term` | `search_keywords` (optionally `search_url`) |

`list_page` URLs on a different registrable domain than `url` fail with
`host_mismatch` — fix the URLs; there is no force escape. The `url`
parameter is ALWAYS a sample ITEM page, never a homepage.

## (d) Specify fields

Three layers, in precedence order:

- `target_fields` — the order contract: output key order follows this
  list, with bookkeeping keys (`url`, `src_url`, `scraped_at`,
  `status_code`) appended.
- `schema_text` — validated server-side; derived fields become enforced
  targets and per-field `description`s become extraction instructions. Run
  `validate_schema` first for the full issue list.
- `field_instructions` — up to 100 entries of up to 300 characters each;
  overrides schema descriptions and persists across re-runs.

`scope` selects `all`, `firstn`, or `filter`.

## (e) Create the job

`create_job` is mutating and cost-incurring: confirm the request with the
user before calling — what to scrape, which fields, which scope. `force`
defaults to false and must be a real JSON boolean, never a string.

## (f) The two 409s

- `duplicate_running_job` — a live job already exists. Force NEVER
  bypasses this; take the returned `existing_job_id` and resume polling
  it.
- `site_already_processed` — a completed job exists for the host
  team-wide. Re-send the identical body with `force` true only after
  asking the user. Archived sites are exempt; failed or parked priors
  never gate.

## (g) Hand off

Once the job exists, switch to polling per the
job-lifecycle-monitoring skill.
