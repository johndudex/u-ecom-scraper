# MCP dashboard wave — read-only inventory (ground truth)

Scope: (1) MCP users+tokens dashboard, (2) ping-free audit trail, (3) per-user/per-token usage aggregation.
All citations are file:line against the working tree on 2026-11-30 (branch wave-42e-antibot-section, post mcp-skills W4).

---

## A. DATA

### McpToken — `webapp/scraper/models.py:807-898`

| Field | Line | Notes |
|---|---|---|
| `name` | 822 | CharField(100), blank ok |
| `prefix` | 823 | CharField(8), `db_index` — display-only, never authenticates |
| `key_hash` | 824 | CharField(64), unique — SHA-256 of `mcp_…` raw |
| `created_by` | 825-831 | FK user, SET_NULL, related_name `mcp_tokens` — staff audit trail only |
| `api_key` | 835-842 | FK **ApiKey**, nullable column but REQUIRED at mint, **PROTECT**, related_name `mcp_tokens` |
| `paired_key_secret` | 843-847 | Fernet-encrypted RAW paired ApiKey (dedicated `MCP_PAIRING_ENCRYPTION_KEY`); never serialized/logged/admin |
| `expires_at` | 848-850 | optional (default none) |
| `revoked_at` | 851 | revoke is THE lifecycle (terminal) |
| `last_used_at` | 852-854 | throttled stamp (300 s) on introspection (`mcp_seam.py:44 LAST_USED_THROTTLE_SECONDS = 300`, applied at `mcp_seam.py:193`) |
| `created_at` | 855 | auto_now_add |
| `enabled_tools` | 856-862 | M2M → McpTool **through `McpTokenTool`** |
| `enabled_skills` | 871-877 | JSONField, default `full_skill_set()`, validated against frozen `SKILLS_MANIFEST` |

- **Owner path**: `token.api_key.user` (the service-account user). This is the tenancy join used everywhere (see E).
- **`is_active` property** — `models.py:892-898`: `revoked_at is None and (expires_at is None or expires_at > now)`. Revoked is terminal; an expired-then-extended token reactivates full (decided posture, comment at 863-870).
- `__str__` = prefix + name only (`models.py:882-884`).
- Through model `McpTokenTool` — `models.py:901-918`, `unique_together ("token","tool")`, `enabled_at` audit stamp.
- Catalog model `McpTool` — `models.py:731-804` (`name` unique + spec-legal validator, `route` db_index, client-visible `description`, `is_active` global kill switch, `source` partner|app).

### McpToolCall — `webapp/scraper/models.py:921-972`

| Field | Line | Notes |
|---|---|---|
| `token` | 934-936 | FK McpToken, **PROTECT**, related_name `tool_calls` (usage history blocks token deletion) |
| `tool` | 937-942 | CharField(64), `db_index`, free-string NAME snapshot (NOT a FK — renamed/removed/unknown names still record); `'__list__'` is first-class |
| `ok` | 943 | BooleanField (failing calls ARE rows — D4) |
| `error_class` | 944-951 | CharField(64) blank default `""`; closed vocab `tool_error \| authz_denied \| upstream_error \| timeout \| internal`, with appended JSON-RPC codes allowed (e.g. `tool_error:-32000` rate-limit, `middleware.py:70`) |
| `latency_ms` | 952 | IntegerField null |
| `call_id` | 953-959 | CharField(128) blank default `""`, `db_index` — JSON-RPC request id; NOT unique (replay duplicates accepted) |
| `created_at` | 960-962 | auto_now_add, `db_index`, **server-side only** (no client clock) |

- **PIN: NO payload fields** — exact field-name set pinned by `webapp/tests/test_mcp_models_admin.py:139-152` (`test_tool_call_field_set_is_exactly_the_audit_shape`, incl. banned-name sweep `args/result/payload/...`). `token` PROTECT pinned at `test_mcp_models_admin.py:158-164`.
- Closed wire field set (service side): `USAGE_ROW_FIELDS = ("token_id","tool","ok","error_class","latency_ms","call_id")` — `mcp_service/middleware.py:55`; Django-side validator `_clean_usage_row` — `webapp/scraper/api/mcp_seam.py:222-260` (unknown extra keys ignored, only closed set persisted).

### McpAdminAudit — `webapp/scraper/models.py:1057-1128`

| Field | Line | Notes |
|---|---|---|
| `actor` | 1086-1092 | FK user, SET_NULL, related_name `mcp_admin_actions` — the operator key's owner at call time |
| `operator_key` | 1093-1099 | FK OperatorKey, SET_NULL, related_name `audit_rows` |
| `operator_prefix` | 1100-1105 | readable snapshot after FK nulls |
| `action` | 1106 | closed 7-vocab choices `models.py:1069-1084` (mint_token, patch_token, revoke_token, patch_tool, deactivate_tool, activate_tool, resync_catalog) |
| `target` | 1107-1109 | `"<model>:<id\|name>"` e.g. `mcp_token:42` |
| `detail` | 1110-1115 | sanitized summary; raw shapes (`mcp_`/`pk_`/`opk_`) regex-swept at write |
| `created_at` | 1116-1121 | auto_now_add, db_index |

- PIN: READS are never audited; both FKs SET_NULL so audit survives deletion. Meta index `(actor, -created_at)` — `models.py:1123-1124`.

### OperatorKey — `webapp/scraper/models.py:980-1054`

`owner` FK user CASCADE related_name `operator_keys` (1007-1012); `prefix` db_index (1013-1019); `key_hash` unique (1020); `scope` self|staff default self (1021-1027); `created_by` SET_NULL (1028-1034); `created_at`/`last_used_at` (throttled 300 s, auth path `mcp_admin.py:185-188`)/`revoked_at` (1035-1041). Bootstrap = Django admin add form ONLY (no API/management command; escalation guard); `MAX_OPERATOR_KEYS_PER_OWNER = 3` — `webapp/scraper/admin.py:773`, form rules at `admin.py:776-811`. Self-scope refuses superuser owners; staff-scope requires `owner.is_staff`.

### ApiKey — `webapp/scraper/models.py:599-630`

`user` FK CASCADE related_name `api_keys` (611-615, FK not OneToOne — multiple keys per user, max enforced at API layer); `prefix` db_index (616); `key_hash` unique (617); `label` (618); `created_at` (619); `last_used_at` (620); `revoked_at` (621). `MAX_ACTIVE_KEYS = 3` — `webapp/scraper/api/tokens.py:24`.

### Indexes on McpToolCall (migration `webapp/scraper/migrations/0056_mcp_tokens_and_tools.py`)

- Field-level `db_index`: `tool` (0056:107), `call_id` (0056:111), `created_at` (0056:112) — plus the implicit FK index on `token`.
- Meta composites (0056:117): `("token","-created_at")` → `scraper_mcp_token_i_e47724_idx`; `("tool","-created_at")` → `scraper_mcp_tool_323426_idx`. Mirrored in model Meta `models.py:964-968`.
- **Not indexed**: `ok`, `error_class`, `latency_ms`; no `(token,tool)` composite; no `(api_key/user, created_at)` anything (per-user aggregation joins `token → api_key → user`; per-token time windows ride `("token","-created_at")`, global windows ride the `created_at` db_index).
- McpAdminAudit: `created_at` db_index + `(actor,-created_at)` — migration `0057_operator_key_and_mcp_admin_audit.py:42,48`.

### Retention — `webapp/scraper/retention.py`

- `_purge_mcp_tool_calls` — `retention.py:735-755`: plain `created_at < now - RETENTION_DAYS_MCP_TOOL_CALLS` window (default **90 d**, `webapp/config/settings.py:558-559`); job-independent; **McpToken rows are never deleted** (revoked-not-deleted keeps "which token made which call" answerable via prefix, 739-745). Days <= 0 disables.
- `_purge_mcp_admin_audit` — `retention.py:758-770`: default **365 d** (`settings.py:564-565`); OperatorKey rows never touched.
- Sweep **preview** counts (operator-facing precedent for count-style queries): `retention.py:595-606` (`report["mcp_tool_calls_expired"] = McpToolCall.objects.filter(created_at__lt=cutoff).count()`) and `retention.py:606-618` for audit.
- Implication: any usage aggregation has a **90-day horizon**; audit trail 365 d.

---

## B. PING DEFINITION (enumeration sentinels)

Written by `mcp_service/middleware.py` (`UsageAuditMiddleware`). Exact accounted shapes:

| Row `tool` value | Constant | Source traffic | Hook (middleware.py) |
|---|---|---|---|
| `__list__` | `LIST_TOOL_ROW_NAME` (line 72) | `tools/list` | `on_list_tools` 174-187 |
| `__skills_list__` | `SKILLS_LIST_ROW_NAME` (line 83) | `skills/list` | `on_request` keyed on `SKILLS_METHODS = frozenset({"skills/list","skills/get"})` (line 89, body 191-228) |
| `__resources_list__` | `RESOURCES_LIST_ROW_NAME` (line 84) | `resources/list` | `on_list_resources` 252-265 |
| `skill:<name>` (family, not fixed) | — | `skills/get` AND `resources/read` of `skill://` URIs (URI collapsed to skill segment, `_skill_name_from_uri` 442-447) | `on_request` 214-218 + `on_read_resource` 230-250 |

- **These four are the complete accounted set — no other sentinels exist.** Deliberately UNACCOUNTED (named dispositions, asserted by test): `initialize`, `resources/templates/list`, notifications/message traffic, and pre-auth 401s (never reach middleware; log-counted only) — `middleware.py:6-8, 191-201, 230-235`; contract §5 amendment at `scratch/mcp/plan_contract.md:178-181`.
- Failure rows: every accounted shape records `ok=False` rows too (D4); rate-limit rejections carry compound class `tool_error:-32000` (`middleware.py:64-70`); skills-surface denial classes: served-but-hidden → `authz_denied`, fabricated → `tool_error` (`middleware.py:334-355`).
- **Mirror-first write ordering** (normative): `_flush_batch` — `middleware.py:369-377` — one JSON log line per row (EXACTLY batch-row fields + `ts`) on logger `mcp.usage` (own stderr handler, 91-106) BEFORE the usage POST is attempted; bounded retry 3 attempts/30 s then drop+count+log (380-401, 424-430). Replay recipe: `grep | jq -c | curl` — duplicates accepted.
- Rows land in Django via `POST /api/mcp/usage/` — `webapp/scraper/api/mcp_seam.py:263-296`: seam-secret + CIDR guard, `USAGE_BATCH_CAP = 500` → 413 zero-rows (line 46, 281-283), unknown `token_id`/malformed dropped+counted (285-291), `bulk_create` (294), envelope `{"accepted": n, "dropped": m}` (296).

### Contract pins — `scratch/mcp/plan_contract.md` §5 "Usage write-back" (lines 132-183)

- Closed field set + `tool` free string, `__list__` first-class — 142-149.
- Eager flush ⇒ `rows_created == calls_made` at check time (D4/W4) — 154-156.
- Mirror-first ordering normative + replay-duplicates-accepted — 157-161.
- Accounting dispositions: `tools/list` IS a row; pre-auth 401s NOT rows; failing calls ARE rows — 162-168.
- **[AMENDMENT 2026-11-29, wave mcp-skills §4/§5.4]** skills/resources traffic joins the same row/field set: `__skills_list__` / `skill:<name>` / `__resources_list__` first-class; `resources/templates/list` + notifications explicitly unaccounted — 169-181.

### Tests pinning usage equality (exact names)

Service side (`mcp_service/tests/test_usage_d4.py`):
- `test_rows_created_equals_calls_made` (line 76) — 3 tools/calls (2 ok + 1 failing) + 1 tools/list == exactly 4 rows; `__list__` row asserted (90-91).
- `test_eager_flush_posts_before_response_returns` (103) — the e2e equality mechanism.
- `test_skills_traffic_rows_mirror_first` (321) — 8 requests == 8 rows, no double-count; asserts `(42,"__skills_list__")`, `(42,"skill:scraper-new-site-playbook")`, `(43,"__resources_list__")`, denial classes, closed field set.
- `test_templates_list_and_initialize_unaccounted` (375) — rows == [] (named disposition asserted, not silent).
- `test_skills_rows_in_mirror_log_lines` (388) — mirror line field set for skills rows.
- Also in file: `test_mirror_log_line_field_set_and_no_credentials` (119), `test_bounded_retry_then_drop_counted_and_reconcilable` (147), `test_endpoint_reported_drops_are_logged` (189), `test_shutdown_flushes_buffered_rows` (214), `test_batches_never_exceed_the_seam_cap` (233).

Django side (`webapp/tests/`):
- `test_mcp_seam.py::TestUsageWriteback::test_usage_writeback_rows_including_failure_and_list` (455) — `__list__` stored verbatim (511), server-side `created_at` on every row (513-514).
- `test_mcp_seam.py::test_usage_drops_unknown_token` (521), `test_usage_batch_cap_413` (538), `test_usage_seam_auth_required` (551), `test_retention_purge_piggyback` (640).
- `test_mcp_admin_api_usage_audit.py::test_filters_ok_tool_error_class_token_call_id_exact` (123; `?tool=__list__` first-class at 135).

E2E (not pytest — `manage.py shell` scripts, runner emits per-token `calls_made` ledger at `mcp_service/e2e/run_e2e.py:571-577`):
- `scratch/mcp/e2e/verify_usage.py` — asserts `rows_created == calls_made` PER TOKEN (D8 verdict; writes db_counts.json).
- `scratch/mcp_skills/e2e/verify_usage.py` — W4 edition: same per-token equality, tool-agnostic (skills sentinels included), plus `skill_row_sentinels_seen`.

---

## C. VIEW PRECEDENTS

### /health/ — the live-refresh dashboard pattern
- URL: `webapp/scraper/urls.py:110` `path("health/", views.health_dashboard, name="health")`; API at `urls.py:121` `path("api/health/", views.health_api, name="health_api")`.
- View: `views.py:3082-3084` — `@login_required`, renders `templates/scraper/health.html` with **no context** (thin shell).
- API: `views.py:3024-3057` — `@login_required`, `JsonResponse` of `{name: {status, latency_ms, detail, label}}` from check functions (incl. `_check_mcp_service` 2847-2874, which probes `settings.MCP_SERVICE_URL/health` with httpx and maps body-state → up/degraded/down).
- Template `health.html` (244 lines): `{% extends "scraper/base.html" %}`, inline `<style>`, vanilla-JS `fetch('{% url "health_api" %}')` every 10 s (REFRESH_INTERVAL line 137), manual Refresh button, cards rendered client-side in a fixed `order` array (216). Zero server-side caching of dashboard data.
- Nav link in sidebar: `templates/scraper/base.html:468-471` (`{% url 'health' %}`, `data-nav="health"`); superuser-only nav block precedent at `base.html:490-500` (Model Config behind `{% if user.is_superuser %}`).
- Tests precedent: `webapp/tests/test_mcp_health_row.py` (status mapping, registration in checks dict, template-renders-the-row via reading the template source).

### /mcp/docs/ — the server-rendered page with real queries
- URL: `urls.py:118` `path("mcp/docs/", views.mcp_docs, name="mcp_docs")`.
- View: `views.py:4620-4647` — `@login_required`, renders `templates/scraper/mcp_docs.html` with context: `mcp_public_url` (settings.MCP_PUBLIC_URL), `partner_tools` (live `McpTool` queryset `source=partner, is_active=True`), `admin_endpoints` (`admin_endpoint_table()` — `mcp_admin.py:1346+`, introspects the module's own urlpatterns).
- Template `mcp_docs.html` (651 lines): extends base, TOC + sections; page-owned markup bracketed by `<div id="mcp-docs-root">` … `<!-- /mcp-docs-root -->` — the leak scan scans exactly this span (`test_mcp_docs_page.py:89-93`, raw-shape regex page-wide at 357).

### /intake/tokens/ — the in-app token UI (AJAX, not a page)
- URLs: `urls.py:141-143` (`intake/tokens/`, `…/create/`, `…/<int:key_id>/revoke/`) → `webapp/scraper/api/tokens.py`.
- Guard `_ajax` (`tokens.py:27-50`): authenticated check (302 JSON), **superuser refused 403** (superusers must not hold ApiKeys), `X-Requested-With: XMLHttpRequest` required.
- `token_list` (71-95): active keys only, blurred (`prefix + "••••••••••••"`), returns `max_active` + connect recipe. `token_create` (99-121): raw `pk_…` shown ONCE, `MAX_ACTIVE_KEYS = 3` → 409. `token_revoke` (124-140): own-key-only, 404 no-oracle.

### Django admin changelists
- `McpTokenAdmin` — `admin.py:529-725`: list_display prefix/name/created_by/tool_count/created_at/expires_at/last_used_at/revoked_at/is_active; `tool_count` via `enabled_tools.count()` (611-613, N+1-style); mint pairs ApiKey+McpToken atomically in `save_model` (654-681) showing both raws exactly once in `response_add` no-store (683-702); add form `service_user` limited to active non-superusers (`admin.py:449-467`, clean 484-498).
- `McpToolCallAdmin` — `admin.py:727-753`: list_display `(created_at, token, tool, ok, error_class, latency_ms, call_id)`; **`list_filter = ("ok", "tool", "error_class")`** (741); `search_fields = ("tool", "call_id", "token__prefix")` (742); `raw_id_fields = ("token",)`; `date_hierarchy = "created_at"`; fully read-only (746-753).
- `McpAdminAudit` admin — `admin.py:958+` (read-only, rows written only by the admin API). `OperatorKeyAdmin` — `admin.py:814+` (mint form + scope rules).

### Which precedent to copy
- A **users+tokens+usage dashboard page** naturally follows the **/health/ pair** (login_required thin page + login_required JSON endpoint, client-side rendering, manual+interval refresh) for live-ness, or **mcp_docs** (login_required server-rendered with queryset context) if mostly static tables. Mount app-level pages in `webapp/scraper/urls.py` alongside `mcp/docs/` (line 118) / `health/` (line 110); add the sidebar link in `base.html` near the Health entry (468).
- Staff-only gating precedent: `{% if user.is_superuser %}` nav block (`base.html:490`) or view-level checks; every existing dashboard view is plain `@login_required`.
- REST-plane alternative: the admin plane already exposes `/api/mcp/admin/usage/` + `/api/mcp/admin/tokens/` under operator-key auth (`urls.py:174` → `mcp_admin.py` urlpatterns 1263-1286) — a session dashboard would re-query the same models directly rather than ride the opk plane.

---

## D. EXISTING AGGREGATION

- **None on McpToolCall today.** No `Count`/`aggregate()`/`values()` grouping over McpToolCall exists anywhere in `webapp/` or `mcp_service/`. The only annotation in the MCP admin plane is `Count("enabled_tools")` on McpToken — `mcp_admin.py:483-488` (`_token_queryset`).
- `/api/mcp/admin/usage/` (`mcp_admin.py:1142-1173`, `usage_list`): a **paginated raw-row listing**, not aggregation. Row shape `_usage_row` (`mcp_admin.py:1128-1139`, closed set pinned by `test_mcp_admin_api_usage_audit.py:145-153`): `created_at, token_id, token_prefix, tool, ok, error_class, latency_ms, call_id`. Queryset `select_related("token").order_by("-created_at","-id")` (1148-1150); self-scope filter `token__api_key__user = request.mcp_admin_owner` (1151-1152); filters `ok, tool, error_class, token_id, call_id` (EXACT, indexed) (1154-1171). Envelope `_list_response` (463-473): `{calls, page, page_size, total_items, total_pages}`; pagination 1..100 default 20 (`_paginate` 442-460).
- `/api/mcp/admin/tokens/` (`token_list` `mcp_admin.py:795-815`): per-token rows with `tool_count` annotation and `service_user` id (`_token_row` 491-511) — the closest thing to a per-token rollup that exists.
- **Cache layer: none for dashboard queries.** `settings.py` defines NO `CACHES` (Django default LocMem). The only dashboard-adjacent cache use is `_check_queue`'s cross-poll memory `cache.get/set("health:unacked_seen", …, timeout=310)` — `views.py:2979-2982`. Redis is used DIRECTLY via `redis_lib.from_url(REDIS_URL)` for queue gauges (`views.py:2907-2920`) and via `scraper.services._get_redis` for admin-plane mint budgets (`mcp_admin.py:276-304`). `webapp/scraper/api/window_cache.py` is an unrelated LRU for output windows. Consequence: a usage dashboard polling like /health/ re-runs aggregation against Postgres on every refresh unless a cache/beat-rollup is added.
- Counting precedent closest to aggregation: retention preview counts (`retention.py:595-606`) and e2e verify scripts' per-token `sum(1 for …)` in Python (`scratch/mcp/e2e/verify_usage.py:35-40`).

---

## E. USERS — what "MCP users" means today

- **The MCP user is the service-account user owning the paired ApiKey**: `McpToken.api_key` (PROTECT) → `ApiKey.user`. Mint always creates the pair (admin `save_model` `admin.py:654-681`; API mint `mcp_admin.py:685`). `service_user` choices at mint = active, non-superuser users (`admin.py:449-467`); superuser-owned pairing refused (clean at 484-498; admin API refuses superuser service users too).
- Every tenancy check walks `token.api_key.user`: usage rows `token__api_key__user` (`mcp_admin.py:1152`), token item/list `api_key__user` (`mcp_admin.py:535, 805, 685`), seam introspect `select_related("api_key","api_key__user")` (`mcp_seam.py:150`).
- **OperatorKey owners are a separate, smaller plane**: `OperatorKey.owner` (`models.py:1007-1012`), self-scope (own tokens/service users) vs staff-scope (global). `McpAdminAudit.actor` = operator key's owner at call time (`models.py:1086-1092`) — the admin-plane "who", orthogonal to token usage.
- Efficient enumeration of distinct users with tokens:
  - `McpToken.objects.exclude(api_key__isnull=True).values_list("api_key__user_id", flat=True).distinct()` (rides the api_key FK index; legacy null-pairing rows excluded).
  - For usernames in one pass: `McpToken.objects.select_related("api_key__user")` and group in Python, or `.values("api_key__user_id", "api_key__user__username").distinct()`.
  - Per-user usage rollup shape: `McpToolCall.objects.values("token__api_key__user_id").annotate(total=Count("id"), errors=Count("id", filter=Q(ok=False)), …)` — note no composite index covers this join+group; volume is bounded by the 90-day retention window.
- E2E seeds the canonical example user: non-superuser `mcp-skills-e2e-svc` — `scratch/mcp_skills/e2e/seed_and_mint.py:33-37` (earlier wave: `mcp-e2e-svc`, see `scratch/mcp/e2e/verify_usage.py:65-67`).

---

## F. CONSTRAINTS (house rules touching this build)

- **Lint scope**: `ruff check webapp/ src/` only (CLAUDE.md; `ruff.toml` header documents the pinned rule breadth — the repo previously had no config and the default breadth rotted). Tests: `pytest webapp/` (mcp_service has its own `pytest.ini`). **No new deps presumed** — health checks already use httpx; nothing else needed for a dashboard.
- **Auth precedent**: every dashboard page/endpoint is `@login_required` (`health_dashboard` views.py:3082, `health_api` 3024, `mcp_docs` 4620, `jobs_dashboard` 3087). Template-side staff gating: `{% if user.is_superuser %}` (`base.html:490`). The tokens UI additionally refuses superusers from HOLDING keys — that rule is about credential ownership, not page visibility.
- **Leak discipline**: full D6 leak scans apply to CLIENT-VISIBLE surfaces (`mcp_docs` span scan `test_mcp_docs_page.py:89-93,357`; `McpTool.description` vetting `models.py:736-740`). A usage/users dashboard is internal/staff — lighter regime, but the standing invariants still bind: raw credential material NEVER rendered (only prefixes; `__str__`s at `models.py:882-884,1046-1048`), `key_hash`/`paired_key_secret` never serialized (`test_mcp_models_admin.py:259-284`), `error_class` marked "staff-only, never client-visible" (`models.py:948-950`).
- **Schema immutability**: McpToolCall field set is test-pinned closed (A) — the dashboard must aggregate, never widen. Usage rows are append-only via the seam ONLY (admin changelist fully read-only `admin.py:746-753`; usage endpoint 405s writes, `test_mcp_admin_api_usage_audit.py:173`).
- **Equality contract is load-bearing**: any dashboard "total calls" must reconcile with `rows_created == calls_made` semantics (eager flush, `__list__`/skills sentinels included) — filtering sentinels out for a "ping-free" metric is a *presentation* choice and must be labeled, not a data change; the log-only downgrade switch for `__list__` "invalidates the E2E equality while on" (`plan_contract.md:164-166`).
- **Retention horizon**: usage aggregations are only meaningful over ≤90 d (`RETENTION_DAYS_MCP_TOOL_CALLS`), audit ≤365 d — default windows surfaced as env-overridable settings (`settings.py:558-565`).
- **MCP service settings** if the dashboard probes the service: `MCP_SERVICE_URL` (internal, `settings.py:571`) vs `MCP_PUBLIC_URL` (client-facing, `settings.py:578`) — never leak the internal one on a client-visible page; `_check_mcp_service` (`views.py:2847`) is the probe precedent.
- Ops: EB push flow + attribution lines per standing reminders; no new files outside the planned dashboard page/endpoint/tests.

---

## Surprises / flags for the build

1. **Zero existing aggregation over McpToolCall** — the dashboard is the first consumer; the only `Count` precedent is `enabled_tools` on tokens (`mcp_admin.py:487`) and retention's preview `.count()`s.
2. **Four accounted shapes, not three**: besides `__list__` / `__skills_list__` / `__resources_list__`, the `skill:<name>` family is accounted usage (enumeration-adjacent reads). A "ping-free" metric must decide whether skill reads and `__list__` count as pings — the data does not distinguish client-handshake pings from heavy enumeration beyond these names.
3. **`initialize` and `resources/templates/list` are deliberately NOT rows** — there is no handshake record at all; "ping-free audit trail" is partly already true by design (pinned by `test_templates_list_and_initialize_unaccounted`).
4. **Compound error_class values exist**: `tool_error:-32000` (rate-limited, `middleware.py:70`) — error-class grouping must split on `:` or treat vocabulary as prefix-match, not exact enum.
5. **No `CACHES` setting** (LocMem default) and /health/ re-queries everything every 10 s poll — a usage dashboard copying that cadence hits Postgres per refresh; consider a short cache or beat-computed rollup if volume grows (mirror log `mcp.usage` on the service is the durable reconcilable record, `middleware.py:91-106`).
6. **`ok` and `error_class` are unindexed** — admin `list_filter` uses them anyway; fine at current volume, worth noting for aggregate filters. `call_id` is exact-match indexed but NOT unique (replay duplicates accepted, `plan_contract.md:160-161`).
7. **Health dashboard already has an `mcp_service` row** (W6, `views.py:2847`, tests `test_mcp_health_row.py`) — nav cluster exists to slot a new page next to Health (`base.html:468`).
8. **Two "user" populations**: token/service users (via `api_key.user`) and operator-key owners (`OperatorKey.owner` + `McpAdminAudit.actor`) — a "users" dashboard must say which plane it is showing (or both, clearly separated).
