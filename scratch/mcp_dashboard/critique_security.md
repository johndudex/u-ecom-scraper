# Security/privacy critique — mcp_dashboard/plan.md (2026-11-30)

Scope: read-only verification of plan claims against code. Scenarios checked:
is_staff gate & house patterns, cross-tenant exposure, query-cost DoS, purge
safety, the three authorized test edits, usage-API spec ripple.

## Verdict: APPROVE-WITH-AMENDMENTS

Counts: 0 BLOCKER · 2 MAJOR · 4 MINOR.

---

## Findings

### F1 — MAJOR: flagged-edit set is incomplete — `test_pagination_bounds` needs a FOURTH (and fifth) edited request line

Plan §4b (lines 324-339) and §7 risk 2 claim the three flagged tests cover
"the complete collision set". Verified false. Seed
(`webapp/tests/test_mcp_admin_api_usage_audit.py:52-74`): self token owns 3
rows (2 real `ci_tool_a`, 1 `__list__` ping). Under default exclusion the
self scope has **2** real rows → 1 page at `page_size=2`.

- `:156` `?page_size=2` → `total_items==3` (:157) fails (2≠3), `total_pages==2`
  (:158) fails — the plan flags this one (loosely, as "a no-params request").
- **`:160` `?page_size=2&page=2` is NOT flagged.** With 2 rows / 1 page,
  `_paginate` raises `invalid_page` → 422 (`mcp_admin.py:456-459`), so
  `:161 assertEqual(page2.status_code, 200)` fails and `:162` KeyErrors.

The edit shape ("append `&include_pings=true` to exactly those requests …
assertions themselves unchanged") leaves an implementer with a red gate and a
forbidden fix (editing assertions). Request lines needing the edit:
`:91`, `:101`, `:130`, `:138`, `:156`, **`:160`**. (`:164 ?page=99` stays
green either way — it asserts the 422. `?ok=false :129`, `?tool=ci_tool_a
:134`, `?error_class :136`, `test_row_field_set_closed :145-153`,
`test_self_foreign_token_id_empty_page :108-121` — all verified green
untouched, as the plan claims.)

**Amendment**: add `:160` to the §4b flagged list; reword the enumeration as
"every no-`include_pings` request in those three tests", not "three edits".

### F2 — MAJOR: spec ripple missed — `docs/specs/sync_api.yaml` documents the usage endpoint's params and the `__list__` first-class sentence

Plan §4b Documentation (lines 340-349) touches only
`scratch/mcp_admin_api/plan.md` §3 row 12 (:233 — verified: params cell exists)
and `mcp_docs.html` prose, correctly noting the urlconf-derived endpoint table
lists no params (`admin_endpoint_table`, `mcp_admin.py:1346-1377` — verified).
But `docs/specs/sync_api.yaml:2507-2537` carries a full parameter list for
`GET /api/mcp/admin/usage/` (`page`, `pageSize`, `ok`, `tool`, `error_class`,
`token_id`, `call_id`) and the description "The internal `__list__`
pseudo-call rows are first-class here" (:2515-2516). After `include_pings`
defaults false, both are stale: `__list__` rows are first-class only under an
explicit ping-name `tool` filter or `?include_pings=true`. The spec is served
to logged-in users (`/docs/sync_api`, `views.py:4607-4610`).

Safe to amend: the path is `x-admin-plane: true`, which `mcp_catalog.py`
skips before tool derivation — a params/description edit cannot ripple into
the MCP tool catalog or the seed drift tests.

**Amendment**: W3 adds to `sync_api.yaml` `/api/mcp/admin/usage/`: an
`include_pings` boolean param (default false; explicit ping-name `tool` filter
implies pings) and a one-clause fix to the "first-class" sentence. Keep
`scratch/mcp/plan_contract.md` untouched (write side — plan already says so).

### F3 — MINOR: "selectors are disjoint by construction" is false; ordering IS load-bearing (for the report, not the data)

Plan §4c (lines 378-385). A ping row older than 90d matches BOTH the 7d ping
selector (`tool__in PING ∧ age>7d`) and the 90d sweep selector (`age>90d`,
`retention.py:735-755`). Data-safe either way (both delete; both folds are
plain windowed `.delete()` — Django fast-path single DELETE, no receivers, no
children, PROTECT irrelevant to child deletes), but the report attribution
shifts with order: ping-first (the plan's chosen order, inserting between
`:703` and `:707` — line refs verified) counts old pings under
`mcp_ping_rows_purged`; reversed, under `mcp_tool_calls_purged`.

**Amendment**: reword to "overlapping selectors, order chosen so ping noise
attributes to the ping fold"; drop "not load-bearing" so a future reorder
doesn't silently shift report semantics.

### F4 — MINOR: a catalog tool named `__list__` would have its REAL rows hidden and purged — no sentinel guard exists

The purge and default-hide key on exact tool-name match. `McpTool.name`
validator regex `^[a-zA-Z0-9_-]{1,64}$` (`models.py:750-759`) **accepts**
`__list__`/`__skills_list__`/`__resources_list__`; the seed derives names via
`_snake_case(operationId)` (`mcp_catalog.py:427-429`, `:524`). Current frozen
catalog verified clean (24 operationIds, none sentinel-shaped;
`resync_catalog` compares only, creates no names — `mcp_admin.py:1104-1113`).
The collision requires a future partner operationId literally `__list__` or a
manual admin add — low likelihood, but the failure is silent real-usage loss
(hidden by default + purged at 7d), exactly the class this wave is building
guards against.

**Amendment**: in W1, alongside the exact-tuple pin, add a one-line guard —
either extend the `McpTool.name` validator to reject the three sentinel names
or a seed-time assert — and a sentence in §1 noting the collision class.

### F5 — MINOR: the docs-§6 staff link must be template-gated; "staff-only line" is ambiguous, and mcp_docs is visible to ALL logged-in users

`mcp_docs` is plain `@login_required` (`views.py:4620`) — non-staff logged-in
users render it. If the link to `/mcp/overview/` is not wrapped in
`{% if user.is_staff %}`, a non-staff user sees a link that 404s — a weak
route-existence oracle. Severity genuinely low: mcp_docs **already** renders
every `/api/mcp/admin/*` path to any logged-in user
(`admin_endpoints` table, `mcp_docs.html:567`), so path disclosure to
logged-in users is an accepted norm here; and the 404 itself reveals nothing
beyond what the endpoint table already names.

**Amendment**: pin the `{% if user.is_staff %}` wrapper in the §2/§4b text and
add it to the W2 page test (non-staff → link absent from docs page body).

### F6 — MINOR: preview fold needs the sibling's `days>0` guard spelled out

The purge fold's `days <= 0 → return 0` kill switch exactly matches the
siblings (`retention.py:746-748`, `:768-770` — verified, semantics correct).
The dry-run preview key `mcp_ping_rows_expired` (beside `:598-604`) isn't
spelled with the sibling's `if mcp_days > 0 … else 0` shape, so an
implementer could emit a count with `RETENTION_DAYS_MCP_PING_ROWS=0` armed.
The W1 test ("kill switch", "preview correct and deletes nothing") covers it
if written against both legs.

**Amendment**: one sentence — mirror the sibling preview guard
(`days <= 0 → report 0`).

---

## Verified clean (claims that held against code)

1. **is_staff gate / house pattern** — no `is_staff` view gate exists anywhere
   (`grep` over `views.py`/`api/*.py`: only operator-plane checks,
   `mcp_admin.py:162`). `@login_required` + `is_staff` + `Http404` matches the
   house 404-no-oracle precedent (`tokens.py:130-137`). The Django admin — the
   is_staff audience — already shows this exact data (`McpTokenAdmin`
   prefixes/service users, `McpToolCallAdmin` rows incl. `error_class`,
   `admin.py:727-753`), so the exposure class is unchanged, and is_staff
   non-superusers are a designed-for population (OperatorKey staff-scope
   requires `owner.is_staff`, `models.py:1021-1027`; test fixtures mint them,
   `test_mcp_admin_api_usage_audit.py:47`).
2. **Sidebar gating** — the whole sidebar is inside
   `{% if user.is_authenticated %}` (`base.html` ~:429), so anonymous users
   never see it at all; `user.is_staff` is valid for every render that reaches
   the sidebar (auth context processor enabled, `settings.py:69-75`). The
   existing superuser block (`base.html:476-482`) is the right "don't put it
   here" call.
3. **Cross-tenant data** — prefixes are display-only, never authenticate
   (`models.py:808-819`); `error_class` is a closed vocab
   (`tool_error|authz_denied|upstream_error|timeout|internal` + `:-NNN`
   suffixes, `middleware.py:60-71`) with no tenant/site identifiers, marked
   "Staff-only, never client-visible" (`models.py:948-950`) — consistent with
   a staff-only page. Plan's leak pin (no `mcp_`/`pk_`/`opk_`, no
   `key_hash`/`paired_key_secret`) matches the standing invariants
   (`test_mcp_models_admin.py:259-284`).
4. **Query cost** — no user-controlled expensive shape: params are a bool and
   an int token id; summaries are fixed single-pass conditional-aggregation
   group-bys over the ≤90d table; `per_token_by_tool` and the error-class
   subquery are token-narrowed (ride `("token","-created_at")`); `ok` never a
   standalone global WHERE. No auto-refresh (the decisive anti-DoS choice —
   health's 10s poll deliberately not copied). Tables are unpaginated but
   bounded (≤3 active pairs per service user, `mcp_docs.html:538-540`;
   revoked accumulate slowly). 1M-row/500ms revisit threshold stated. The
   nightly beat runs purge, not this page; first-run purge volume ≈ 0 (table
   live since 11-27, pings younger than 7d at deploy).
5. **Purge safety** — `skill:<name>` rows can never match
   `tool__in PING_TOOL_NAMES` (exact match); real rows of every age inside 90d
   survive (W1 test pins it); kill-switch semantics byte-match the siblings;
   placement line refs (`:703-707`) accurate.
6. **`?tool=__list__` stays green untouched** — traced: `usage_list` parses
   `tool` as exact filter (`mcp_admin.py:1157-1159`); the plan's guard
   `if not (tool and is_ping_tool(tool))` skips the exclude for
   `tool="__list__"` → row returned → `:135` passes with no edit. The admin
   `get_queryset` intent rule also covers `tool__exact` (the key a CharField
   facet emits) and saved-filter replays.
7. **Test-context assumption** — conftest autouse superuser
   (`webapp/conftest.py:16-23`) makes the W2 "staff = default test superuser"
   assumption valid (`create_superuser` sets `is_staff=True`).
