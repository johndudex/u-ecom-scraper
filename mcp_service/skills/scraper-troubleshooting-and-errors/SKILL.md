---
name: scraper-troubleshooting-and-errors
description: "Use on any tool error, 401, rate limit, unknown-tool denial, stalled job, or auth confusion. Action-per-error recovery, not a bare code table."
---

# Troubleshooting and errors

One entry per condition with the action — not a bare code table.

## (a) Reading tool errors

MCP tool errors arrive as ToolError text `code: message` — parse the
leading code before deciding anything.

## (b) 401 Unauthorized

The token is unknown, revoked, or expired. The credential failed, not the
call: retrying the same token never helps — get a new one from the
operator. Revocation and expiry take effect immediately, with zero
grace.

## (c) "Unknown tool"

An "Unknown tool" denial on a tool you expected means it is disabled on
your token or it does not exist — deliberately indistinguishable. Ask the
operator to enable it; don't retry.

## (d) Rate limits

A sustained per-key rate limit applies service-wide, and discovery calls
carry a strict per-key budget. Honor `Retry-After`, space discovery calls
out, never parallel-fire them. Silence is not permission: limiters fail
open on a cache blip, so the absence of a 429 is not evidence of
headroom.

## (e) Create gates

- `duplicate_running_job` — resume the returned `existing_job_id`.
- `site_already_processed` — re-send with `force` true after user
  consent.
- `host_mismatch` — fix the URLs; no force escape.
- `schema_invalid` — run `validate_schema` first.
- `validation_failed` — fix the flagged request fields.

## (f) Readiness vs absence

`not_ready` (poll the flags) vs `output_not_found` (never existed) vs
transient `internal_error` "Output store unavailable." (retry with
backoff).

## (g) discover_fields family

- `homepage_url` — send an item page, not a homepage.
- `blocked_host` — the host is not publicly reachable.
- `site_blocked` — anti-bot won; consider a different sample URL.
- `discovery_unavailable` — the page-render backend is temporarily
  unavailable; retry later.
- `discovery_timeout` — the page was too slow; retry once, then ask.

## (h) Cross-tenancy

A job id that belongs to another tenant returns 404 — don't probe with
neighboring ids; move on.
