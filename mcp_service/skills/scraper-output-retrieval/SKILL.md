---
name: scraper-output-retrieval
description: "Use when a job is complete (or failed with salvageable data) and the user wants rows, a sample, the whole file, or the scraper code. The decision tree over the four artifact tools, their caps, and the output document shape."
---

# Output retrieval

Which read tool to use, when — so you never hit the download cap blind or
page naively.

## (a) Quick peek

`get_job_sample` — up to 5 records, available mid-run and often still
retrievable for failed runs; never paginated.

## (b) Interactive reading

`get_job_output` pages over the item array — up to 200 records per page.
Walk with `page` and `page_size`; `total_items` and `total_pages` drive
the loop. `site` and `metadata` repeat on every page; `items` is the
window.

## (c) Whole file

`download_job_output` returns the output file byte-identical to what the
scraper wrote, hard-capped at 5 MB: over-cap aborts with a tool error
that points back at `get_job_output` — it is never an HTTP status. Rule
of thumb: download only when `item_count` is small or the user explicitly
wants a checksum-able file; otherwise page-walk and reassemble.

## (d) Scraper source

`get_job_scraper_code` returns filename and size, truncated at 64 KB with
`truncated` true and the TRUE `size_bytes` — never assume the string is
complete.

## (e) Document shape

`{site, <output_key>: [...items], metadata}` — the output key follows the
content type (`products`, `articles`, `jobs`, `threads`, `results`,
`pages`). Per-item bookkeeping fields (`url`, `src_url`, `scraped_at`,
`status_code`) ride along; key order follows `target_fields` order.

## (f) Not-found semantics

- `not_ready` — the artifact is not there YET: poll the `*_available`
  flags.
- `output_not_found` — the artifact was never produced.
- transient `internal_error` "Output store unavailable." — retry with
  backoff; the job state is unaffected. No `storage_unavailable` code
  exists.
