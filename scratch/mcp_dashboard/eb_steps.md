# EB deploy steps — MCP dashboard + ping-free audit wave (2026-11-30)

The agent pushes NOTHING. Every push/merge below is the human's call (standing
ExtractorBuilder sync rules: rsync ls-files → EB branch + fork main + merge-tree;
verify `ls-remote` SHA == HEAD after push).

## What ships (branch `wave-42e-antibot-section`, commits on top of 266d300)

1. `a3ad583` W1 — `webapp/scraper/mcp_usage.py` (aggregation module),
   `RETENTION_DAYS_MCP_PING_ROWS` + `_purge_mcp_ping_rows` + preview key,
   `McpTool.name` sentinel validator, comment-only `mcp_service/middleware.py` touch.
2. `315a9c9` W2 — `/mcp/overview/` staff page (view/template/urls), sidebar +
   docs links (staff-gated).
3. `abd181b` W3 — admin `PingToggleFilter` + changelist ping-free default,
   usage API `include_pings`, sync_api.yaml + plan/spec notes, six authorized
   request-line edits in `test_mcp_admin_api_usage_audit.py`.

## Deploy notes

- **Django-only wave.** No migrations, no new dependencies, no schema change.
  Services that need the new code: django, celery-worker, celery-beat (the
  retention fold runs in the nightly `purge-retention` beat, 03:17 UTC).
- **mcp_service: comment-only diff** (the cons-F7 reciprocity comment). No
  behavior change; its own suite is green (108P). No rebuild is REQUIRED for
  comments — it rides the next service deploy whenever that happens; shipping
  it in the same tree push is harmless.
- **No env vars required.** Optional knob: `RETENTION_DAYS_MCP_PING_ROWS`
  (default 7; `0` = kill switch — disables BOTH the purge fold and the preview
  count). Real calls keep `RETENTION_DAYS_MCP_TOOL_CALLS` (90d) untouched.

## Post-deploy checks (human, in order)

1. Visit `/mcp/overview/` logged in as staff: sections 1-4 render, sidebar
   "MCP Overview" link visible, ping rows hidden by default, the
   "Ping rows: hidden · show" toggle flips and preserves a `?token=` drilldown.
2. Non-staff account: `/mcp/overview/` → 404; `/mcp/docs/` body has NO overview
   link.
3. Django admin → McpToolCalls: default changelist ping-free; the "ping rows:
   show" facet renders and `?pings=1` loads 200 (no `?e=1` error bounce); a
   bookmarked `?tool=__list__` still shows ping rows.
4. Usage API (operator key): `GET /api/mcp/admin/usage/` omits `__list__` rows
   by default; `?include_pings=true` returns them; `?tool=__list__` still
   first-class.
5. After the next 03:17 beat: `mcp_ping_rows_purged` appears in the retention
   report (expected ≈ 0 on first run — table live since 11-27, all pings
   younger than 7d at deploy).

## Rollback

- Code: revert the three commits (no migrations to unwind).
- Behavior-only (if the purge worries you): set `RETENTION_DAYS_MCP_PING_ROWS=0`
  — pings stay recorded and hidden-by-default; nothing is deleted. The read-side
  hide is independent of the purge.
