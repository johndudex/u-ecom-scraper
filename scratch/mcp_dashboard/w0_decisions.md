# W0 decisions — MCP dashboard + ping-free audit wave (user, 2026-11-30)

1. **Ping policy → "Record but hide, but also clear after 7 days"** (user
   amendment to the recommended option): enumeration calls (`__list__`,
   `__resources_list__`, `__skills_list__`) are still WRITTEN to the audit
   (mirror-first contract + abuse visibility intact) but HIDDEN by default
   behind a "show pings" toggle in every surface (dashboard, admin
   changelist default, usage API default) — AND ping rows are PURGED after
   7 days by the retention beat (real calls keep the existing 90-day
   window). Net effect: live trail is ping-free by default; history never
   holds ping noise older than a week.
2. **Dashboard → "Own page, staff login (Recommended)"**: a new
   login-required page in the web app (e.g. /mcp/overview/), visual family
   of /mcp/docs/ + health dashboard, linked from the docs page for staff.
   NOT the Django admin.
3. **Usage depth → "Totals + 30d + per-tool (Recommended)"**: per user —
   token count (active/revoked), total real calls, calls last 30d, last
   activity; per token — same grain + per-tool breakdown + ok/error split.
   Ping-free everywhere (per decision 1's default-hide).

Scope (user's three asks): (1) dashboard listing all MCP users + tokens;
(2) audit trail skips pings (per decision 1); (3) usage per user and per
token, ping-free.
