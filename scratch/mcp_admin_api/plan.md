# Plan — Admin-UI parity REST APIs for MCP management (wave mcp-admin-api)

Author: planner, 2026-11-28. Branch `wave-42e-antibot-section`. Status: **REV 2** — dual
critique folded (security: APPROVE-WITH-AMENDMENTS 0 BLOCKER/3 MAJOR/7 MINOR,
`scratch/mcp_admin_api/critique_security.md`; consistency: APPROVE-WITH-AMENDMENTS 0
BLOCKER/2 MAJOR/11 MINOR, `scratch/mcp_admin_api/critique_consistency.md`) and user Round-2
decisions 5–8 applied (`scratch/mcp_admin_api/w0_decisions.md`). Amendment map in §9.
Ground truth: `scratch/mcp_admin_api/api_inventory.md` (mandate D1 name; the on-disk file is
`inventory.md` — name mapping ratified in the guardian ledger, critique-consistency F12)
enumerating A1–A10, plus `guardian_mandate_draft.md` (D1–D12). Every mechanism cites
file:line against the current working tree.

---

## §0 Objectives and non-goals

**Objective.** Every MCP-management capability the Django admin has (A1–A10) is callable via
REST under `/api/mcp/admin/*`, authenticated by a new **bearer operator key** (`opk_…`),
usable by (a) internal staff/automation and (b) **external clients in self-service mode**
(user decision 2). Rethink resolved as: catalog decoupling (§4) + two-plane tenancy (§2.3)
+ self-scope secret minimization (decision 5) + mint flood cap (decision 6).
Guardian-gated TDD build; done-bar D1–D12.

**Non-goals (explicit dispositions).**
- **No DELETE route anywhere** — parity with `has_delete_permission → False`
  (`webapp/scraper/admin.py:649-650`); revoke is the lifecycle (A9 disposition row).
- **No operator-key lifecycle outside the Django admin** (decision 8: admin add-form only —
  raw-once, no-store; NO API path and NO management command creates operator keys; an
  operator key can never mint another — privilege escalation guard).
- **No edits to the partner urlconf** (`webapp/scraper/api/urls.py` — guardian MUST-NOT),
  no seam behavior changes (`api/mcp_seam.py`), no mcp_service image changes, no changes to
  existing admin behavior, no partner-vocabulary renames (`async_api.yaml` LOCKED; existing
  sync_api operationIds untouched — management ops are ADDITIONS).
- **No session auth, no DRF, no new container** — plain Django views + JsonResponse per
  house pattern; bearer auth makes `csrf_exempt` correct (W4).
- **No CIDR source guard for the admin plane** — external clients are the point; the gate
  is the bearer credential + rate limits + audit (contrast: seam, `api/mcp_seam.py:56-120`).
- Deploy/EB/Railway actions remain the human's click (D12 "EB-READY" bar only).

---

## §1 Data model (migration `0057_operator_key_and_mcp_admin_audit.py`)

Migration tip verified: `webapp/scraper/migrations/` ends at `0056_mcp_tokens_and_tools.py`
→ **0057 is next**. One migration, two models, both in `webapp/scraper/models.py` beside the
MCP block (`models.py:721+`).

### 1.1 `OperatorKey` — the bearer credential (mirrors `ApiKey`, `models.py:597-628`)

| Field | Type | Notes |
|---|---|---|
| `owner` | FK `AUTH_USER_MODEL`, CASCADE, `related_name="operator_keys"` | The authenticated principal. For external clients: their dedicated non-staff service user. |
| `name` | CharField(100, blank, default "") | Display label. |
| `prefix` | CharField(8), db_index | Display-only, NEVER authenticates (hash-only lookups, C3 rule 9). |
| `key_hash` | CharField(64), unique | SHA-256 hex; `hash_key` staticmethod, house idiom (`models.py:624-628`, `869-873`). |
| `scope` | CharField(8), choices `self`/`staff`, default `self` | §2.3 matrix. |
| `created_by` | FK user, SET_NULL, null | Audit trail (admin form only; `McpToken.created_by` precedent `models.py:823-829`). |
| `created_at` / `last_used_at` / `revoked_at` | auto_now_add / null / null | `last_used_at` throttled 300 s stamp (auth path, `api/auth.py:37-40` idiom). |

- Raw format `"opk_" + secrets.token_urlsafe(32)`; `prefix = raw[:8]` → `opk_XXXX`
  (same prefixing trick as `mcp_`/`pk_`, `models.py:809-811` — presentations stay distinct
  and a cross-presentation hash miss is structural, not accidental).
- **Cap: `MAX_OPERATOR_KEYS_PER_OWNER = 3`** active (revoked don't count) — the
  `/intake/tokens` precedent `MAX_ACTIVE_KEYS = 3` (`api/tokens.py:24`), enforced in the
  admin add form AND **re-checked inside the form's save transaction** (best-effort
  race closure — two concurrent staff adds serialize on the owner row; security F8 —
  admin-only surface, sprawl-not-privilege stakes, accepted in writing here).
- **Django admin registration** (mint surface — decision 8): changelist (prefix, name,
  owner, scope, created_at, last_used_at, revoked_at, is_active boolean), add form (owner,
  scope, name), `revoke_selected` action, `has_delete_permission → False`, raw shown
  exactly ONCE in a `response_add` no-store render — a lean copy of the `McpTokenAdmin`
  mint pattern (`admin.py:599-647`). Form validation: `scope=self` refuses superuser owners
  (a self-scope key owned by a superuser can only ever mint-refuse — refuse it at the
  source); `scope=staff` requires `owner.is_staff`.

### 1.2 `McpAdminAudit` — append-only who/what/when (W0 decision 4)

| Field | Type | Notes |
|---|---|---|
| `actor` | FK user, SET_NULL, null, `related_name="mcp_admin_actions"` | The operator key's owner at call time. |
| `operator_key` | FK `OperatorKey`, SET_NULL, null, `related_name="audit_rows"` | SET_NULL: audit survives key revocation/deactivation. |
| `operator_prefix` | CharField(8, blank) | Readable snapshot after the FK nulls. |
| `action` | CharField(64), closed vocab | `mint_token`, `patch_token`, `revoke_token`, `patch_tool`, `deactivate_tool`, `activate_tool`, `resync_catalog`. Reads are NEVER audited. |
| `target` | CharField(128) | e.g. `mcp_token:42`, `mcp_tool:get_job_output`, `operator_key:7`. |
| `detail` | TextField(blank, default "") | Short sanitized summary. NO raws (`mcp_`/`pk_`/`opk_` regex-pinned, D8 as amended). |
| `created_at` | auto_now_add, db_index | Server time only. |

- Indexes: `created_at`; `(actor, -created_at)`. No admin add/change/delete (copy the
  read-only triple from `McpToolCallAdmin`, `admin.py:691-698`); changelist columns
  `created_at, actor, operator_prefix, action, target`.
- **Retention rides `purge_retention`** like `McpToolCall`: new `_purge_mcp_admin_audit`
  beside `_purge_mcp_tool_calls` (`webapp/scraper/retention.py:713-733`), new setting
  `RETENTION_DAYS_MCP_ADMIN_AUDIT` (default **365** — ratified by user Round 2; security
  audit outlives the 90 d usage window; `days <= 0` disables, same guard), reported as
  `mcp_admin_audit_purged` in the dry-run/apply report (`retention.py:588-597` precedent).

---

## §2 Auth plane

### 2.1 Bearer verification — fail-closed, house hash-lookup semantics

New module `webapp/scraper/api/mcp_admin.py` (views + `urlpatterns` list; mounted §3).
`resolve_operator_key(request)` mirrors `resolve_api_key` (`api/auth.py:23-41`) exactly:

1. Read **only** `Authorization: Bearer <raw>`. Missing header / non-Bearer scheme / empty →
   `401 unauthorized`. `X-API-Key` is **never consulted on these routes** (a valid partner
   key in that header changes nothing → still 401).
2. `OperatorKey.objects.filter(key_hash=OperatorKey.hash_key(raw)).select_related("owner")`
   — miss → `401 unauthorized`, **byte-identical to missing** (no oracle; `api/auth.py:26-29`
   idiom). A partner ApiKey raw (`pk_…`) or MCP bearer (`mcp_…`) presented as Bearer is just
   a hash miss in the operator table → the SAME 401 bytes as garbage. Test-pinned three ways
   (D3), and the third probe is **the paired `pk_` key of a LIVE MCP token minted in the
   same fixture** (mandate D3 names it; consistency F8). All three 401 bodies byte-EQUAL.
3. `revoked_at` set → `403 forbidden`. Owner `is_active=False` → `403`. Scope checks:
   `scope="staff"` and not `owner.is_staff` → `403` (key outlived its owner's staff bit);
   `scope="self"` and `owner.is_superuser` → `403` (§1.1 rationale).
4. Success → `(owner, operator_key)`; throttled `last_used_at` stamp (300 s, per-process
   dict guard, `api/auth.py:37-40`).

Timing semantics: per-row hashed-credential lookup (unique index on SHA-256) is the house
standard for ApiKey/McpToken (`models.py:601-603`, `869-873`); constant-time `compare_digest`
is reserved for shared secrets (seam, `api/mcp_seam.py:98-112`). We inherit the hash-lookup
standard — no prefix parsing, no format sniffing before the hash (a format check would ADD
an oracle, not remove one).

### 2.2 CSRF posture, rate limiting, logging discipline, refusal shapes

- **CSRF:** every admin route is `csrf_exempt` — correct for bearer/header auth
  (`/intake/tokens` precedent `api/tokens.py:70-140`; spec note "this namespace is
  CSRF-exempt", `sync_api.yaml:607`). **No session fallback ever** — an authenticated
  session (valid cookies, no Bearer) gets 401. Mixed schemes on one endpoint = FAIL (W4).
- **Rate limiting (house Redis limiter, fail-open, `api/ratelimit.py:12-46`):** global
  per-key budget via `check_rate_limit("mcpadmin:" + key.key_hash[:16])` — namespaced so
  admin and partner buckets never collide; 429 + `Retry-After` (envelope via
  `api/views.py:35-40` pattern). Dedicated budgets (mirror the discovery pattern
  `api/ratelimit.py:49-75`, helpers in `mcp_admin.py`): **mint 6 rpm + 1 concurrent per
  key, lock TTL 10 s**; **resync 2 rpm + 1 concurrent, lock TTL 30 s** (both TTLs exceed
  their request budgets; a lock never outlives its request; over-budget takes
  release-the-slot semantics per `ratelimit.py:68-72` — security/consistency F10).
- **Pre-auth throttle posture (security F7, documented disposition):** the limiter sits
  AFTER resolution (house order, `api/views.py:31-34`) — 401/403 floods are unthrottled by
  design and leave no audit trace (zero-log discipline). Per-request cost is one SHA-256 +
  one unique-index miss; detection of credential-guess campaigns is deferred to platform
  access logs. Accepted in writing here.
- **Logging discipline (security F9 — the seam's pin, not `assertNoLogs`):** the mint path
  follows `api/mcp_seam.py:8-12` zero-log convention, PINNED by the house
  capture-and-scan mechanism — a `_CaptureAll` root handler scanning ALL formatted log
  output for every raw shape (`mcp_`/`pk_`/`opk_`), `test_mcp_seam.py:573-618` pattern.
  The ONLY permitted log line on the admin plane is one ERROR per 500 carrying
  `trace_id + method + path` and NEVER any request header (the `Authorization` header
  carries the raw `opk_`); test-pinned.
- **Error envelope: reuse** `errors.ApiError` → `{code, message, details?}`
  (`api/errors.py:10-22`; spec Error schema `sync_api.yaml:2086-2106`). New factories local
  to `mcp_admin.py` (admin-worded messages; partner `errors.py` text untouched). 500s carry
  a `trace_id` (`errors.internal_error()`). New admin-plane codes added to the spec's Error
  registry description (§5.1; consistency F11): `token_limit_reached` (409 — the
  `/intake/tokens` cap code, `api/tokens.py:105-111`) and `pairing_not_configured` (503 —
  chosen over the existing `not_ready` for precision; registry text documents both the
  choice and the code). 401 body is ONE constant bytestring; 403 bodies follow the house
  401/403 split (unknown=401, known-but-dead=403) so refusals carry no capability
  information beyond the house norm.

### 2.3 Scope enforcement matrix (the tenancy model)

Two planes on one credential model. **Tenancy anchor: the paired ApiKey's owner user**
(`McpToken.api_key.user`) — identical to the partner plane's boundary
(`sync_api.yaml:1842-1844`), ratified by user decision 7. "Own tokens" =
`token.api_key.user == operator_key.owner`.

| Endpoint (§3) | `self` scope | `staff` scope | Extra gate |
|---|---|---|---|
| POST tokens/ (mint) | YES — `service_user` FORCED to `owner`; response carries ONLY the raw `mcp_` token (decision 5) | YES — any active non-superuser user; response carries BOTH raws | per-service-user active-pair cap 3 (decision 6) |
| GET tokens/ · GET tokens/{id} | own tokens only | all | — |
| PATCH tokens/{id} | own only (else 404) | all | — |
| POST tokens/{id}/revoke | own only (else 404) | all | — |
| GET tools/ · GET tools/{id} | YES, **reduced field set + reduced filters** (§3) | full field set + filters | — |
| PATCH tools/{id} | 403 | YES | — |
| POST tools/{id}/deactivate · /activate | 403 | YES (global blast, W7) | — |
| POST tools/resync | 403 | 403 unless `owner.is_superuser` | parity `admin.py:399-403` |
| GET usage/ | rows for own tokens only | all rows | — |
| GET audit/ | 403 | YES | — |

Out-of-scope object ids → **404 not 403** (non-oracle rule, `api/views.py:58-70`), and the
foreign-owned-id 404 body is **byte-equal to the nonexistent-id 404 body** (security F5 —
pinned in §6). Cross-tenant refusals on actions the caller CAN reach (e.g. self passing
another `service_user` at mint) → 403 with a fixed message (the caller is already
authenticated; no oracle concern).

**Staff-plane authority note (security F6, documented delta):** `is_staff` IS the API-plane
authority — the resolver checks `owner.is_staff` alone. Django model permissions
(`add_mctoken` etc.) are an admin-UI concept and are deliberately NOT consulted; minting a
staff operator key is itself an admin action gated on real admin permissions. Accepted in
writing.

---

## §3 Endpoints

**Mount:** `urlpatterns += [path("api/mcp/admin/", include("scraper.api.mcp_admin"))]` in
`webapp/scraper/urls.py` beside the seam block (`urls.py:151-164`). Routes live in the new
module (the app urlconf "or a module it includes" — placement rule satisfied). Trailing
slashes ALWAYS (APPEND_SLASH body-drop lesson, `urls.py:155-157`). `git diff` on
`webapp/scraper/api/urls.py` stays EMPTY at every gate.

**Envelope decisions.**
- **Lists reuse the house shape** `{<rows>, page, page_size, total_items, total_pages}`
  (JobList schema `sync_api.yaml:2560-2575`; Django Paginator, `api/readers.py:280-298`) —
  a local `_paginate` helper mirrors readers.py (no import coupling into partner code).
  Query params `page` (1-based) and `page_size` (1..100, default 20); over-range → 422
  `invalid_page`, bad size → 422 `invalid_page_size`. Justification: external clients
  already parse this shape; inventing a second list envelope is pure cost.
- **Errors reuse** `{code, message, details?}` (§2.2). Justification: one error shape is a
  spec-level contract (`sync_api.yaml:2086+` registry); the admin plane extends the code
  registry (`token_limit_reached` 409, `pairing_not_configured` 503 — §2.2/§5.1) rather
  than the shape.
- **Mint 201** is the only new envelope — mirrors `/intake/tokens` create (raw + note,
  `api/tokens.py:117-121`), scope-dependent per decision 5 (below).

| # | Method + path (under `/api/mcp/admin/`) | Scope | Request | Response (envelope) | Parity (admin mechanic) | Side effects / notes |
|---|---|---|---|---|---|---|
| 1 | `POST tokens/` | self (forced user) / staff | `{name?, expires_at?, enabled_tools?: [tool names], service_user?: <int, staff only — REQUIRED for staff, omitting → 422 (consistency F6, parity with the required form field `admin.py:455`)}` | **self:** `201 {id, prefix, name, service_user, expires_at, enabled_tools, raw_token, note}` — NO `raw_paired_key` (decision 5; note reads "the paired key is forwarded by the service — not needed by clients", `mcp_docs.html` step-3 vocabulary). **staff:** same + `raw_paired_key`. Both + `Cache-Control: no-store` | **A6** — `save_model` mint (`admin.py:599-626`) | **Single `transaction.atomic()` block = ApiKey + McpToken + `McpTokenTool` enablement rows + `McpAdminAudit` row — any failure rolls back ALL FOUR: no partial creation, no unaudited mint** (security F3; matches the admin's effective `_changeform_view` boundary, which wraps `save_model` AND `save_related`/`save_m2m`). Raw formats `"pk_"`/`"mcp_" + token_urlsafe(32)`; `mcp_pairing.assert_configured()` + `encrypt_paired_key` BEFORE any create → unconfigured = **503 `pairing_not_configured`, zero rows**; superuser/inactive `service_user` → 422 `validation_failed` (parity `admin.py:469-476`); paired ApiKey **label parity**: `label=f"mcp-pairing: {name or '(unnamed)'}"` (`admin.py:614`, consistency F5); **cap (decision 6): max 3 ACTIVE pairs per service user** (active = `McpToken.revoked_at is null`; revoke frees a slot; enforced race-safe INSIDE the mint transaction — `select_for_update()` on the service-user row serializes concurrent mints, then the count check runs; over cap → 409 `token_limit_reached`, zero rows; admin-form mint stays uncapped — staff-gated parity, documented delta); `enabled_tools` omitted → pre-check `enabled_by_default=True` rows (parity `admin.py:586-597`); unknown tool names → 422 listing offenders; `created_by = key.owner` (W5); audit row; **non-idempotent, documented** (W0 decision 3); mint budget §2.2. Raw ApiKey Fernet-encrypted into `paired_key_secret` under the DEDICATED `MCP_PAIRING_ENCRYPTION_KEY` (`mcp_pairing.py:4-9`). **Post-commit raw-render failure strategy (security F3, picked and binding):** if ANY exception fires after commit and before the 201 is returned (response construction, broken pipe, mid-request crash), the handler executes a compensating paired revoke of the just-created pair inside the same request (own audited `revoke_token` row, detail `compensating: post-commit response failure`) and returns 503 where the connection still stands — a live pair whose raws were never delivered must not exist unknown-to-everyone. |
| 2 | `GET tokens/` | self=own / staff=all | `page, page_size, include_revoked (default true), q?` — `q` = substring over `prefix`+`name` for BOTH scopes; staff `q` ALSO matches `created_by__username` (A5 `search_fields` parity, `admin.py:505`; consistency F3) | `{tokens: [...], page, page_size, total_items, total_pages}` | **A5** — changelist (`admin.py:494-507`) | Row fields: `id, prefix, name, service_user (integer user id), tool_count (annotated), created_at, expires_at, last_used_at, revoked_at, is_active`. **`created_by` (integer user id) is STAFF-ONLY — omitted from self rows entirely** (consistency F2 + security F10: no staff-identity disclosure to external clients; ids not usernames anywhere). NEVER `key_hash`, `paired_key_secret`, api_key id (W8). |
| 3 | `GET tokens/{token_id}/` | self=own / staff | — | token detail = list row (same scope field rules) + `enabled_tools: [names]` | **A5** change-form read | Out-of-scope → 404 byte-equal to nonexistent (§2.3). |
| 4 | `PATCH tokens/{token_id}/` | self=own / staff | `{name?, expires_at?, enabled_tools?: [names]}` — strict allowlist; **unknown top-level keys silently IGNORED** (extractors PATCH precedent, `sync_api.yaml:444` area; consistency F7); unknown `enabled_tools` NAMES still 422 | updated token detail | **A7** — change form + shuttle (`admin.py:508-579`) | `enabled_tools` replace semantics via `.set()` through `McpTokenTool` (auto `enabled_at` stamps, `models.py:884-901`); introspection reflects on next call (cache-free, `mcp_service` positive-never-cached); audit row. |
| 5 | `POST tokens/{token_id}/revoke` | self=own / staff | — | `200 {id, revoked: true, paired_api_key_revoked: bool}` | **A8** — `revoke_selected` (`admin.py:652-669`) | **Paired revoke**: `McpToken.revoked_at` AND paired `ApiKey.revoked_at` (if not already); idempotent 200 on already-revoked; frees the decision-6 cap slot; zero grace — next introspect returns the byte-identical inactive body (`api/mcp_seam.py:130-134`; D6 proof via `_introspect_token`); audit row. **No DELETE route** (A9). |
| 6 | `GET tools/` | self=reduced / staff=full | staff: `page, page_size, source?, is_mutating?, enabled_by_default?, is_active?, q?` (`q` over name/route/operation_id). **self: `q` matches `name` ONLY, and `source` is NOT an accepted filter (sending it → 422 `validation_failed`)** — hidden-field oracle closed (security F4: `q="jobs/<int"` or `?source=app` must not recover hidden `route`/`operation_id`/`source` values) | `{tools: [...], page, ...}` | **A1** — changelist (`admin.py:367-385`) | Staff row: `id, name, operation_id, route, description, is_mutating, enabled_by_default, is_active, source, created_at, updated_at`. Self row: `name, description, is_mutating, enabled_by_default, is_active` only (clients need names to drive PATCH; route/operation_id/source stay internal). |
| 7 | `GET tools/{tool_id}/` | self=reduced / staff | — | tool detail | **A1** | 404 unknown id. |
| 8 | `PATCH tools/{tool_id}/` | staff | `{name?, operation_id?, route?, description?, is_mutating?, enabled_by_default?, source?}` — allowlist, unknown keys ignored (§3 row 4 rule) | updated tool detail | **A2** — change form | `description` is CLIENT-VISIBLE: API-side guard refuses scheme-bearing/hostname-like strings (regex on `://` and known host tokens) — a deliberate tightening over the admin form, documented; unique `name` + MCP-spec-legal regex enforced (`models.py:748-757`); audit row with before/after summary in `detail` (sanitized). |
| 9 | `POST tools/{tool_id}/deactivate` | staff | — | `200 {id, is_active: false}` | **A3** — `deactivate_selected` (`admin.py:388-395`) | **GLOBAL kill**: tool vanishes from EVERY token's introspect `enabled_tools` instantly (`api/mcp_seam.py:200-205`) — test-pinned; audit row. |
| 10 | `POST tools/{tool_id}/activate` | staff | — | `200 {id, is_active: true}` | **A3 inverse** — change-form `is_active` flip | Un-kill; audit row. |
| 11 | `POST tools/resync` | staff **+ superuser** | — | `200 {seed_report, service: {checked, note, served_only, db_only}}` | **A4** — `resync_catalog` (`admin.py:397-439`) | `call_command("seed_mcp_tools")` then REUSE `_fetch_served_tool_names()` (`admin.py:337-364`) — same best-effort fetch (3 s timeout, unreachable = note, exception CLASS NAME only); never blocks on the service; drift shape identical to the admin action; resync budget §2.2 (lock TTL 30 s); audit row. |
| 12 | `GET usage/` | self=own tokens / staff=all | `page, page_size, ok?, tool?, error_class?, token_id?, call_id?, include_pings?` — `call_id` EXACT match (indexed correlation key, `models.py:936-942`; A10 search parity, consistency F4); `include_pings` default false (enumeration ping rows omitted; an explicit ping-name `tool` filter implies pings — dashboard wave §4b). Self + foreign `token_id` → EMPTY page, same envelope, never rows (security F5) | `{calls: [...], page, ...}` | **A10** — `McpToolCallAdmin` (`admin.py:672-698`) | Row = closed field set `created_at, token_id, token_prefix, tool, ok, error_class, latency_ms, call_id` (Section D; NO payload fields exist to leak); read-only — no write route, the seam stays the ONLY writer; pagination bounds (rows grow until the 90 d purge). |
| 13 | `GET audit/` | staff | `page, page_size, action?, actor?` | `{audit_rows: [...], page, ...}` | W0 decision 4 read surface (new capability, not A-row) | Row: `created_at, actor, operator_prefix, action, target, detail`; append-only; retention §1.2. |

Authz negatives for EVERY endpoint (D3, table-driven in tests): no credential → 401;
garbage Bearer → 401 (byte-identical); revoked operator key → 403; valid partner ApiKey as
Bearer → 401 byte-identical; **the paired ApiKey raw of a LIVE MCP token minted in the same
fixture, as Bearer → 401 byte-identical (mandate D3 names this credential explicitly)**;
valid partner ApiKey in `X-API-Key` → 401 (header ignored); live MCP bearer → 401
byte-identical; `self` key on staff-only endpoint → 403; non-superuser staff key on resync
→ 403; session cookies without Bearer → 401.

---

## §4 Catalog decoupling (the W0 "rethink", decision 2)

**Problem.** `derive_partner_tools()` derives catalog rows from EVERY spec operation whose
(normalized path, method) matches a live PARTNER urlconf route
(`webapp/scraper/mcp_catalog.py:459-536`; `_spec_operations` :443-456; route match against
`scraper.api.urls` :483-486). Management ops added to `sync_api.yaml` (required by decision 2)
match no partner route → they land in `drift.spec_operations_without_route` → the existing
pin `assertEqual(result["drift"]["spec_operations_without_route"], [])`
(`webapp/tests/test_mcp_seed.py:92`) goes RED, and worse, any future accidental
path-collision could seed an admin op as an MCP tool.

**Mechanism (single machine-readable marker + tag for organization).**
1. Every management operation in `sync_api.yaml` carries, at the OPERATION level:
   `x-admin-plane: true` and `tags: [mcp-admin]` (new top-level tag entry). The extension
   is the control; the tag groups the spec UI. One control, not two — tests enforce
   tag⇔marker equivalence so they cannot drift apart.
2. `mcp_catalog.py`: `_spec_operations` yields the operation dict's `x-admin-plane` flag
   too (or `derive_partner_tools` filters inline — minimal diff); ops with the flag truthy
   are skipped BEFORE disposition and route matching, and collected into a NEW report key
   `admin_plane_operations: [operationId, ...]` (visible, never silent). Skipped ops are
   excluded from BOTH drift lists — the existing derivation test stays green UNMODIFIED
   (D4: no existing-test edits).
3. **Red-first sequence (W3):** commit the spec section first → run
   `test_mcp_seed.py::...test_derive_matches_live_routes_and_spec` → capture the RED
   (drift non-empty) as the artifact → implement the skip → green. Genuine red evidence on
   an EXISTING pin, not a manufactured one.
4. **Two-way drift tests (new `webapp/tests/test_mcp_admin_catalog_decoupling.py`):**
   - T1: no `x-admin-plane` op appears in `rows`, `dispositioned_operations`, or either
     drift list; every marked op appears in `admin_plane_operations`.
   - T2 (two-way): set(spec paths under `/api/mcp/admin/**`) == set(paths of marked ops)
     — catches an admin endpoint added WITHOUT the marker AND a partner op wrongly marked.
   - T3 (urlconf↔spec): (method, normalized-path) set from `scraper.api.mcp_admin.urlpatterns`
     (mounted with the `/api/mcp/admin/` prefix, shapes normalized via
     `mcp_catalog.normalize_route` / `normalize_spec_path`, :409-425) == the marked spec ops'
     (method, path) set — the D9 pin, derived from code both sides.
   - T4 (tag⇔marker): every marked op carries `tags: [mcp-admin]`; no unmarked op does.
   - T5 (snapshot integrity): `SNAPSHOT_PARTNER_TOOLS` == derived rows, still exactly 17
     — management ops changed nothing. NOTE (consistency F13): this deliberately
     double-pins `test_mcp_seed.py:57-95` (D4 forbids editing the existing file); the
     test docstring names the coupling so a future legitimate snapshot change knows it
     touches two files.

---

## §5 Docs (D9 — docs lag = FAIL)

### 5.1 `docs/specs/sync_api.yaml`

- New tag `mcp-admin` in the `tags:` block (`sync_api.yaml:146-172`), described as the
  operator-plane management surface, explicitly NOT exposed as MCP tools.
- New path blocks for all 13 operations under `/api/mcp/admin/*` with camelCase
  operationIds: `mintMcpToken`, `listMcpTokens`, `getMcpToken`, `patchMcpToken`,
  `revokeMcpToken`, `listMcpTools`, `getMcpTool`, `patchMcpTool`, `deactivateMcpTool`,
  `activateMcpTool`, `resyncMcpCatalog`, `listMcpUsage`, `listMcpAudit` — each carrying
  `x-admin-plane: true`, `security: [OperatorKeyAuth]` (per-operation override).
- New `components.securitySchemes.OperatorKeyAuth`: `type: http, scheme: bearer`,
  description covering: raw format `opk_…`; shown once at admin mint (decision 8);
  scope model (self vs staff); the paired-key/MCP-token refusal guarantee ("partner
  ApiKeys and MCP tokens are never accepted on this plane — including the paired key of a
  live MCP token"); **raw-once warning** on the mint response (`no-store`, never
  re-displayable, never recoverable); **scope-dependent mint response (decision 5)**:
  self-scope mint returns ONLY the raw `mcp_` token — the paired `pk_` raw is
  staff-scope-only, test-pinned; **non-idempotent mint note** (a retry after timeout mints
  a second live pair; cleanup = revoke — W0 decision 3 verbatim semantics); the
  per-service-user active-pair cap of 3 (decision 6) with the 409 code.
- Mint request schema: `service_user` documented as REQUIRED for staff-scope mints and
  FORBIDDEN (forced) for self-scope (consistency F6).
- **Error registry (consistency F11):** the `Error` schema's code-registry prose
  (`sync_api.yaml:2086-2106`) gains the admin-plane codes `token_limit_reached` (409) and
  `pairing_not_configured` (503, chosen over reusing `not_ready` for precision — the
  registry text records the choice).
- Global `security: ApiKeyAuth` (`sync_api.yaml:143-144`) UNCHANGED — partner contract
  intact; management ops override per-operation.
- `x-rate-limits` block gains an `admin_plane` note (10 rps/30 burst global per operator
  key; mint 6 rpm + 1 concurrent, lock TTL 10 s; resync 2 rpm + 1 concurrent, lock TTL
  30 s; fail-open caveat inherited; pre-auth volume unthrottled per §2.2).
- Reuse `page`/`pageSize` parameter components; new schemas (TokenRow, ToolRow, UsageRow,
  AuditRow, MintResponse) under components; error responses reference the existing `Error`.

### 5.2 `/mcp/docs/` page (`webapp/scraper/templates/scraper/mcp_docs.html`)

- New **section 6 "Managing access via the admin API"** (`#admin-api`, after
  `#usage-troubleshooting` :292-320), TOC entry added (:70-79): auth scheme
  (`Authorization: Bearer opk_…` — contrast box: this is NOT the `mcp_` client token and
  NOT `X-API-Key`), the endpoint table, raw-once warning, **scope-dependent mint note
  (self clients receive only the `mcp_` raw — the paired key is forwarded by the
  service)**, non-idempotent-mint note, the 3-active-pair cap, self-vs-staff scope
  summary, and a pointer that operator keys are minted in the Django admin only
  (decision 8). Section 2's admin walkthrough gains one line pointing at the API path as
  the alternative (inventory E1 gap).
- **Usage-reads ping default (dashboard wave §4b):** the scope-summary prose
  notes usage reads omit the enumeration pings by default —
  `?include_pings=true` shows them (an explicit ping-name `tool` filter
  implies pings).
- **Endpoint table is urlconf-derived, not hand-maintained (provenance closed —
  consistency F9):** `mcp_admin.py` exposes `admin_endpoint_table()` built from the
  module's own urlpatterns — PATHS from the url patterns, METHODS from
  `callback.require_methods` (set by `require_http_methods`; the outermost `csrf_exempt`'s
  `wraps()` preserves it — house pipeline order §2.2, `api/views.py:26-28` precedent),
  scope + description from a route-name→(scope, description) dict that **RAISES on any
  named route lacking an entry** (a route can never silently render blank). The drift
  test asserts `len(table) == len(urlpatterns)`. `views.mcp_docs` (`views.py:4619-4641`)
  passes the table into the template — one code path feeds the page AND the drift test
  (no rotting list, W6).
- Leak discipline inherited: no seam paths, no `MCP_SERVICE_URL`, no raw patterns beyond
  the documented `opk_` prefix shape; `test_mcp_docs_page.py` stays green unmodified; new
  assertions live in the new drift file.

### 5.3 Drift pin (D9)

`webapp/tests/test_mcp_admin_docs_drift.py`: (a) T3 from §4 (urlconf ↔ spec equality);
(b) the rendered `/mcp/docs/` management section contains every (method, path) from
`admin_endpoint_table()`; (c) `reverse()` succeeds for every named admin route (catches
renames); (d) `len(admin_endpoint_table()) == len(scraper.api.mcp_admin.urlpatterns)`
(F9); (e) leak-marker scan over the new section (reuse `test_mcp_docs_page.py`'s marker
vocabulary without editing it).

---

## §6 Test plan (red-first, D4)

Suites are named BEFORE implementation (D4). House rules: one pytest at a time (repo trap:
never two concurrent runs); no existing test edited without a flagged supersession row in
the ledger — this plan edits NONE.

| Suite (new file) | Covers | Key cases |
|---|---|---|
| `webapp/tests/test_mcp_operator_auth.py` (W1) | §2 resolver + guard | Missing/non-Bearer/empty → 401; unknown hash → 401 byte-equal to missing; revoked → 403; owner inactive → 403; staff-scope key whose owner lost `is_staff` → 403; self-scope key with superuser owner → 403; **valid `pk_` as Bearer == paired `pk_` of a LIVE token from the same fixture == valid live `mcp_` as Bearer == garbage — four responses byte-EQUAL** (D3/W1 + consistency F8); valid partner ApiKey in `X-API-Key` → 401 (header ignored); session cookies without Bearer → 401 (no CSRF-exempt session hole, W4); wrong-method 405; `last_used_at` 300 s throttle; limiter: over-budget → 429 + `Retry-After`; mint/resync budgets (rpm + concurrent-lock with TTLs 10 s/30 s and release-on-over-budget semantics, mirror `check_discovery_rate` test shape); **log pin = capture-and-scan** (security F9): `_CaptureAll` root handler over mint/auth request cycles, formatted output scanned for `mcp_`/`pk_`/`opk_` raw shapes (`test_mcp_seam.py:573-618` pattern); the one permitted 500 ERROR line carries trace_id+method+path only, never headers. |
| `webapp/tests/test_mcp_admin_api_tokens.py` (W2) | endpoints 1–5 | Mint happy (self: `service_user` forced; staff: chosen); **scope-dependent raws (decision 5): self mint response contains NO `pk_`-shaped string (regex over full body) and carries the "forwarded by the service" note; staff mint contains `raw_paired_key` exactly once**; **raws exactly once**: no `raw_token`/`raw_paired_key` in ANY later response (list/detail/patch/revoke GETs), mint response carries `Cache-Control: no-store`; **atomicity (security F3): mock `McpAdminAudit` write to raise → ZERO ApiKey/McpToken/McpTokenTool rows exist after the 403/500** — the four-way rollback is pinned; compensating-revoke path: mock post-commit failure → pair exists but is revoked + audited; fail-closed pairing key (override `MCP_PAIRING_ENCRYPTION_KEY=""` → 503, zero rows); superuser/inactive `service_user` → 422; **staff omitting `service_user` → 422** (F6); self passing foreign `service_user` → 403; **cap (decision 6): 4th active pair → 409 `token_limit_reached`, zero rows; revoke then mint → slot freed; race pin — two concurrent mints against a user at cap 2 → exactly one succeeds** (select_for_update serialization); paired ApiKey **label parity** (`mcp-pairing: <name>` / `(unnamed)`, F5); unknown tool names → 422 with offender list; `enabled_by_default` pre-check when omitted; double-mint = two live pairs (non-idempotent pin, W0 decision 3); PATCH allowlist (**unknown top-level keys silently ignored — pinned**; F7) + unknown `enabled_tools` names → 422; `name`/`expires_at`/`enabled_tools` round-trip through `McpTokenTool` with fresh `enabled_at`; revoke cascades paired ApiKey; revoke → `_introspect_token(raw)` returns None (zero-grace proof, D6); revoked tokens listed with `revoked_at`; **out-of-scope token id 404 body byte-equal to nonexistent-id 404 body** (security F5); list envelope + `invalid_page`/`invalid_page_size` 422s; serialization never emits `key_hash`/`paired_key_secret` (W8) and **self rows lack `created_by`** (consistency F2); audit rows written per mutating call with actor + operator_prefix. |
| `webapp/tests/test_mcp_admin_api_tools.py` (W2) | endpoints 6–11 | Field sets by scope (self-reduced vs staff-full — assert `route`/`operation_id`/`source` ABSENT from self rows); **hidden-field oracle closed (security F4): self `q="jobs/<int"` and any route-shaped probe return only name-matched rows; `source` param on self → 422**; PATCH allowlist + name uniqueness + MCP-legal name regex + description guard (scheme-bearing string refused); deactivate → `_introspect_token` on an affected token excludes the tool (GLOBAL effect, D7) then activate restores; resync: staff non-superuser → 403, superuser-staff runs seed (mock `call_command` assertion) + returns the drift shape; resync with unreachable service (mock `_fetch_served_tool_names` → `(None, note)`) returns `checked: false` + note, never 5xx, never blocks; kill-switch + PATCH audited. |
| `webapp/tests/test_mcp_admin_api_usage_audit.py` (W2) | endpoints 12–13 | Usage scoping (self sees ONLY own tokens' rows; staff sees all); **self + foreign `token_id` → EMPTY page, same envelope, never rows** (security F5); filters ok/tool/error_class/token_id/**call_id exact** (F4); pagination + bounds; `__list__` rows visible (first-class, Section D); no POST/PUT on usage (405); audit listing staff-only; audit rows immutable surface (no write routes → 405/404). |
| `webapp/tests/test_mcp_admin_catalog_decoupling.py` (W3) | §4 | T1–T5 as written there (T5 docstring names the deliberate double-pin coupling, F13); the W3 red-first artifact is the EXISTING `test_mcp_seed` derivation pin failing before the skip lands (capture output to `scratch/mcp_admin_api/red/`). |
| `webapp/tests/test_mcp_admin_docs_drift.py` (W3) | §5.3 | urlconf↔spec equality; rendered page contains the endpoint table; `reverse()` per named route; `len(table) == len(urlpatterns)`; builder raises on missing dict entry; leak scan on new section. |
| Table-driven authz negatives (in each endpoint suite, shared helper in the first) | D3 | The full negative matrix from §3 for EVERY endpoint — including the live-token paired-key probe — the guardrail IS the negatives; no suite passes on happy paths alone. |

**Log-capture discipline (D5/D8):** capture-and-scan over the root logger for ALL THREE raw
shapes (`mcp_`/`pk_`/`opk_`) across mint/revoke request cycles (§2.2; the seam's
`_CaptureAll` mechanism, `test_mcp_seam.py:573-618` — NOT bare `assertNoLogs`, security
F9); serialization sweep: regex `mcp_[A-Za-z0-9_-]{43,}` / `pk_[A-Za-z0-9_-]{43,}` /
`opk_[A-Za-z0-9_-]{43,}` over every list/detail/patch response body in tests.

**E2E parity table (D10/D12, W4):** each A-row re-verified against an exercised endpoint
(or the written A9 no-delete disposition); artifacts under `scratch/mcp_admin_api/e2e/`.

---

## §7 Wave breakdown

Build discipline (all waves): serialize heavy steps; compose builds with `--no-deps`;
SINGLE pytest at a time; single-quote the gate's `bash -c` (PIPESTATUS gotcha); secrets
referenced by prefix only.

- **W1 — Models + auth plane.** `OperatorKey` + `McpAdminAudit` + migration `0057`;
  `OperatorKeyAdmin` (mint/revoke, raw-once, in-transaction cap re-check); 
  `resolve_operator_key` + `operator_view` guard (csrf_exempt → require_http_methods →
  resolve → scope/superuser gates → rate limit → handler → ApiError envelope) in
  `webapp/scraper/api/mcp_admin.py`; limiter helpers (TTLs §2.2); retention hook
  `_purge_mcp_admin_audit` + `RETENTION_DAYS_MCP_ADMIN_AUDIT`. Gate:
  `docker compose exec django pytest webapp/tests/test_mcp_operator_auth.py webapp/tests/test_mcp_models_admin.py -q`
  (red artifacts first, then green; existing admin suite untouched-green) +
  `python manage.py makemigrations --check` + `ruff check webapp/ src/`. Guardian diff
  review + commit (house: one commit per wave).
- **W2 — Endpoints + tests.** All 13 handlers + `urlpatterns` + mount in
  `scraper/urls.py`; red-first per §6 (incl. decision-5 raw split, decision-6 cap + race,
  F3 four-way atomicity). Gate: the three endpoint suites + `test_mcp_seam.py` +
  `test_mcp_models_admin.py` green, one run; `git diff webapp/scraper/api/urls.py` EMPTY;
  ruff; `makemigrations --check`.
- **W3 — Docs + spec + drift.** Spec section FIRST (capture the existing derivation pin
  RED), then the `mcp_catalog` skip + `admin_plane_operations`, then decoupling tests,
  then `/mcp/docs/` section 6 + `admin_endpoint_table()` + drift pin. Gate:
  `pytest webapp/tests/test_mcp_seed.py webapp/tests/test_mcp_admin_catalog_decoupling.py webapp/tests/test_mcp_admin_docs_drift.py webapp/tests/test_mcp_docs_page.py -q`
  + ruff.
- **W4 — E2E + gates + EB-ready.** Full django gate
  (`docker compose exec django bash -c 'pytest webapp/ -q 2>&1 | tail -45; exit ${PIPESTATUS[0]}'`
  — judge by summary line); ruff over `webapp/ src/`; **secrets sweep (D8 as amended,
  security F1): regex set `mcp_[A-Za-z0-9_-]{43,}` + `pk_[A-Za-z0-9_-]{43,}` +
  `opk_[A-Za-z0-9_-]{43,}` over ALL wave artifacts, test output, and logs** — zero hits
  outside the one deliberately captured mint transcript under `scratch/mcp_admin_api/`;
  the ledger records the mandate-vocabulary extension; MUST-NOT diffs (partner urlconf,
  seam, mcp_service, admin behavior — existing MCP tests green unmodified); D12 real-HTTP
  closed loop against the local stack (django + mcp_service + db up, health output
  captured): mint via API (staff fixture: both raws; self fixture: `mcp_` only) →
  introspect `active:true` with minted enablement → PATCH enabled_tools → introspect
  reflects → kill-switch → introspect reflects → revoke → introspect collapses to
  inactive; all D3 negatives over real HTTP; **zero scrape jobs fired**; artifacts under
  `scratch/mcp_admin_api/e2e/`; D10 parity table re-verified; final report with EB sync
  steps verbatim (push branch + fork-main sync + PR = human's click).

---

## §8 Risks + open questions

**Risks (with mitigations).**
- **R1 — Mint is a non-idempotent, row-creating, Fernet-touching abuse surface exposed on
  the public host** (`ALLOWED_HOSTS="*"`, `settings.py:12`): mitigated by bearer-only
  fail-closed auth, 6 rpm + 1-concurrent mint budget (lock TTL 10 s), the decision-6
  per-service-user active-pair cap of 3 (the fail-open limiter is no longer the only
  bound), four-way transactional atomicity + compensating revoke, audit rows, `no-store`.
  Residual: cap applies to API mints only (admin mint uncapped — staff-gated parity,
  documented delta).
- **R2 — Spec bloat/confusion for pure partner readers:** mitigated by the `mcp-admin` tag,
  per-operation security override, and the T2 two-way marker test; global ApiKeyAuth
  untouched.
- **R3 — API catalog-edit writes CLIENT-VISIBLE descriptions without the admin's hand-vet
  ritual:** staff-scope only + audit row + the API-side description guard (§3 row 8) +
  docs note; relaxing the guard is a one-line disposition if the user prefers pure parity.
- **R4 — Operator-key compromise = full self-service power:** revocation is immediate and
  un-graceful (same 403 path as revoked), 3-key cap bounds sprawl (in-transaction
  re-check), audit rows name the key prefix on every action; `opk_` raws are inside the
  D8 sweep vocabulary (security F1).
- **R5 — Self-scope clients never see the paired `pk_` raw (decision 5):** if the MCP
  service is down, a self client cannot fall back to direct `/api/v1/*` calls — accepted
  by the user in Round 2 (the pairing is service-forwarded by design); staff can always
  re-mint with both raws for debugging.

**Open questions: NONE remaining.** All four were decided by the user in Round 2
(2026-11-28, `w0_decisions.md`): tenancy anchor = per-user boundary (decision 7); knobs =
3 operator keys/owner + 365 d audit retention + mint 6 rpm/resync 2 rpm (ratified with
decision 6's active-pair cap = 3); operator-key bootstrap = Django admin only, no API, no
management command (decision 8); self-mint raw scope = `mcp_` only (decision 5).

---

## §9 Decision log

**Normative record:** `scratch/mcp_admin_api/w0_decisions.md` — Round 1 (decisions 1–4)
and Round 2 (decisions 5–8), user-verbatim. This plan is the single normative build
document; the decision file is the authority on WHAT was decided, this section maps it
into the build.

| Decision / finding | Disposition in this plan |
|---|---|
| D1 operator key + bearer (R1) | §1.1, §2.1 |
| D2 external clients + spec membership + catalog decoupling + tenancy rethink (R1) | §0, §2.3, §3, §4, §5.1 |
| D3 non-idempotent mint, documented (R1) | §3 row 1, §5.1, §5.2 |
| D4 created_by stamp + audit rows (R1) | §1.2, §3 rows 1/13 |
| D5 self-mint returns ONLY raw `mcp_`; paired `pk_` staff-only (R2; = consistency-F1 MAJOR) | §2.3 row 1, §3 row 1, §5.1, §5.2, §6 tokens suite, R5 |
| D6 per-service-user active-pair cap 3, race-safe in-transaction, house envelope (R2; resolves security-F2 MAJOR) | §3 row 1 (409 `token_limit_reached`), §6 cap+race pins, R1 |
| D7 tenancy = per-user boundary (R2) | §2.3 |
| D8 operator keys admin-only bootstrap, no API, no command (R2) | §0, §1.1 |
| Security F1 (MAJOR): sweep blind to `opk_` | §1.2, §6 log-capture, §7 W4 gate + ledger vocabulary-extension note |
| Security F3 (MAJOR): four-way mint atomicity + post-commit strategy | §3 row 1 (compensating revoke picked), §6 atomicity + compensating pins |
| Security F4: hidden-field oracle (self `q`/`source`) | §3 row 6, §6 tools suite |
| Security F5: foreign-vs-nonexistent 404 byte-equality; usage foreign token_id | §2.3, §3 rows 3/12, §6 |
| Security F6: is_staff vs model-permission delta | §2.3 authority note |
| Security F7: pre-auth volume unthrottled — documented | §2.2 disposition, §5.1 |
| Security F8: operator-key cap race | §1.1 in-transaction re-check |
| Security F9: capture-and-scan replaces `assertNoLogs`; permitted 500 line | §2.2, §6 W1 suite |
| Security F10: `created_by`/`service_user` serialize as integer ids | §3 row 2 (with consistency F2) |
| Consistency F2 (MAJOR): `created_by` staff-only in token rows | §3 row 2, §6 |
| Consistency F3: tokens `q` search parity | §3 row 2 |
| Consistency F4: usage `call_id` filter | §3 row 12 |
| Consistency F5: paired ApiKey label parity | §3 row 1 |
| Consistency F6: staff mint `service_user` required | §3 row 1, §5.1 |
| Consistency F7: PATCH unknown-key semantics (ignored) | §3 row 4, §6 |
| Consistency F8: live-token paired-key negative named | §3 footer, §6 W1 suite |
| Consistency F9: `admin_endpoint_table` method/scope provenance + fail-closed dict | §5.2, §5.3(d) |
| Consistency F10: mint/resync lock TTLs + release semantics | §2.2, §5.1 |
| Consistency F11: spec error-registry codes (`pairing_not_configured` chosen over `not_ready`) | §2.2, §5.1 |
| Consistency F12: inventory filename `api_inventory.md` (mandate D1) | Header note; guardian ledger records the mapping (no file move) |
| Consistency F13: T5 double-pin coupling | §4 T5 docstring note |
