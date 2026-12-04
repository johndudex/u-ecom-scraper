# Wave-87 plan — permission simplification (true two-tier)

Normative source: `docs/plans/2026-12-04-permission-simplification-design.md` (owner-approved).
Branch: `wave-87-perm-simplification` (cut from 269d5f8 on wave-42e-antibot-section). Nothing pushed.

## Verified anchors (recon re-checked 2026-12-04 against working tree — all match)

| # | Surface | Anchor | Today | After |
|---|---------|--------|-------|-------|
| S1 | API key auth | `webapp/scraper/api/auth.py:33-34` | superuser-owned key → 403 | allowed; superuser no longer refused; inactive-owner 403 stays |
| S2 | `?all_users` gate | `webapp/scraper/api/views.py:88-103 _wants_all_users` | requires `api_key.admin_read` | `owner.is_superuser OR legacy admin_read` (OR-rule); non-admin wire byte-identical |
| S3 | Intake tokens modal | `webapp/scraper/api/tokens.py:33-52 _ajax` | superuser refused w/ operator_hint + admin_keys_url | refusal removed — admins mint here like everyone |
| S4 | MCP overview gate | `webapp/scraper/views.py:4537` | `is_staff` | `is_superuser` |
| S5 | Operator auth | `webapp/scraper/api/mcp_admin.py:162-171 resolve_operator_key` + `:218-222 operator_view` scope gate | staff-scope-without-staff 403; self-scope-with-superuser 403; decorator compares STORED scope | BOTH refusals replaced by call-time derivation `owner.is_superuser ? staff : self` computed ONCE in `resolve_operator_key` (stamped on the key/owner principal) so `operator_view`'s `scope_required` gate on the 5 staff routes (tool_patch :958, tool_deactivate :1057, tool_activate :1065, tools_resync :1071, audit_list :1182) AND all downstream reads use the DERIVED scope — stored `scope` ignored in enforcement everywhere |
| S6 | Operator scope helpers | `mcp_admin.py:477 _is_staff_key`, `:614 token_mint staff` | read `op_key.scope` | derive from the single derived value (owner.is_superuser) |
| S7 | Operator mint | `mcp_admin.py:631-670 _mint` | staff scope may pick any active non-superuser service_user; self forces owner | ALWAYS `service_user := owner` in both scopes; body `service_user` must be absent-or-==owner.pk else the EXISTING 403 message ("Self-scope mints are created under the operator's own service account.") byte-identical for non-admins; the int type-check (bool/non-int → 422 "service_user must be a user id.") still precedes the ownership check; superuser-service_user validation deleted |
| S8 | MCP seam introspect | `webapp/scraper/api/mcp_seam.py:160` | superuser-owned paired key refused | allowed (active still required) |
| S9 | SSE (both paths) | `webapp/scraper/api/sse.py:136` (token-path superuser mirror) AND `:154-158` (inline all_users gate serving BOTH paths — `_key` is the ApiKey on the header path, None on the token path) | token minted by superuser → 403; admin_read gate shared | superuser-mirror removed; all_users gate becomes `api_user.is_superuser OR (_key and _key.admin_read)` |
| S10 | WSS gateway | `event_gateway/gateway.py:65-87 verify_api_key`, `:90-110 check_ws_token`, `:133-145 _job_row` | superuser owner → auth None; tenancy `user_id = %s` | admin principals authenticate; admin bit threaded through `handle_control`/`_handle_control_body` → `build_snapshot`/`_job_row` so `_job_row`'s SQL accepts owner-admin as wildcard (cross-user READ subscribe); fan-out needs no change (event-type filter only); mutations unaffected (gateway is read-only) |
| S11 | Django admin ApiKeyAdmin | `webapp/scraper/admin.py:284-292` | `admin_read` editable, in list_filter | checkbox hidden/disabled on forms (legacy column stays; list_filter stays for legacy display) |
| S12 | Django admin McpToken mint | `admin.py:440-498 McpTokenAddForm`, `:530+ McpTokenAdmin.save_model`, add_fieldsets (~:600-610 lists service_user), `clean` (~:486-491 reads service_user) | service_user picker (active non-superuser only) | picker DELETED from form AND `clean` AND add_fieldsets in the same edit; `service_user := request.user` in save_model; mint add gated to superuser (`has_add_permission`) |
| S13 | OperatorKey mint form | `admin.py:801-832 OperatorKeyAddForm`, `add_fieldsets` (~:887 lists scope) | scope field + superuser-self 403 + staff requires is_staff | scope field DROPPED from Meta.fields AND add_fieldsets in the same edit; stored scope = derived (`staff` if owner superuser else `self`) written for display; both scope validations removed (MAX-3 cap kept); OperatorKeyAdmin mint ALSO gated to superuser (`has_add_permission`) — vocabulary consistency with S12 |
| S14 | Nav gates | `templates/scraper/base.html :475 is_staff block, :485 is_superuser block` | two gates | collapse to one `is_superuser` block (MCP overview moves under it) |
| S16 | CLI mint command | `webapp/scraper/management/commands/create_api_key.py:29-30` | CommandError superuser refusal | refusal removed (admin-owned keys allowed like every other mint path); docstring updated; no test pins the refusal (round-2 verified) |
| S15 | Intake modal banner | `templates/scraper/intake.html ~3033` operator_hint renderer | renders admin-link banner | removed (dead data path with S3) |
| S17 | MCP docs template gate | `templates/scraper/mcp_docs.html:559 is_staff` | staff-only link block | collapse to `is_superuser` (byte-identical for non-admins; staff-non-superuser count pre-verified = 0) |

Out of scope: `/jobs/` vs intake library inconsistency (pre-existing). mcp_service/ needs NO code change (design line 105) — but its suite runs if any shared file is touched.

## Key design consequences (locked)

- OR-rule only for `all_users`: `request.api_key.user.is_superuser OR request.api_key.admin_read`. Non-admin + no legacy grant → unchanged 403/422 grammar.
- Read-only cross-user: mutating routes never call `_wants_all_users` (unchanged); gateway is read-only by construction.
- Operator scope derivation is NOT OR with stored scope (design line 81): stored `scope` ignored in enforcement.
- `McpTokenAdmin` mint gated to superuser via `has_add_permission` (design: "mint gated to admins").
- `OperatorKeyAddForm.clean` keeps MAX 3 active keys cap; drops both scope validations.
- tokens.py `operator_hint` payload keys removed; intake.html banner renderer removed with it.

## TDD order (RED→GREEN per surface, house style)

Pre-flight (test env): identify every pinned test that asserts OLD behavior. Retarget only where OWNER role is the tested subject; delete pins that exist solely to assert the removed refusal.

Phase A — Django API surface (S1, S2, S3, S9, S16):
1. RED: `tests/test_wave87_perm_simplification.py` (new): admin-owned pk_ authenticates (S1); admin key + `?all_users` → cross-user read (S2); non-admin without admin_read → 403 byte-identical (S2 regression pin); admin POST /intake tokens list/create/revoke succeed (S3); admin stream token works on SSE + `?all_users` (S9); SSE header-key path admin-owned + `?all_users` → cross-user (S9 key path); create_api_key command for superuser succeeds (S16).
2. Retarget old pins: `tests/test_token_manager.py:115` + TestSuperuserMessage:159 (delete — exists solely to assert the removed refusal), `tests/test_partner_api.py:205 test_superuser_rejected` (retarget to allow), `tests/test_wave86_admin_reads.py` (repo-root tests/ — non-admin 403/422 pins survive; sse pins :484 get owner-admin wildcard addition), sse wave-86 pins.
3. GREEN: edit auth.py, views.py `_wants_all_users`, tokens.py `_ajax`, sse.py (:136 + :154-158), create_api_key.py.

Phase B — Admin plane (S5, S6, S7, S12, S13):
1. RED: operator auth — staff-scope opk owned by superuser works; self-scope opk owned by superuser works; staff-scope opk owned by NON-superuser → now self-scope powers (derivation), legacy 403 gone; `_mint` with foreign service_user → 403; `_mint` service_user omitted → owner; admin Django mint: no picker, token created under request.user, non-superuser admin-site user refused add.
2. Retarget (round-1 W3 + round-2 #12 expanded list): `webapp/tests/test_mcp_operator_auth.py` (:335/:341 resolve refusals, :381-403 scope-gate probes, :803/:811/:819 form pins), `test_mcp_admin_api_tokens.py` (:327/:354/:362/:419/:557-558/:625 staff-mint-with-service_user pins, :123 authz matrix, :624 staff list), `test_mcp_models_admin.py` (:295), `test_mcp_admin_api_tools.py` (:55 staff-non-superuser fixture narrows), `test_mcp_admin_api_usage_audit.py` (:47), `test_mcp_ping_visibility_defaults.py` (:198), `test_mcp_usage_aggregation.py`, `test_mcp_skills_token_admin.py`. Survive unchanged: `test_mcp_admin_api_tools.py:352-365` (superuser=True resync gate).
3. GREEN: edit mcp_admin.py (resolve_operator_key, `_is_staff_key`, token_mint/_mint), admin.py (McpTokenAddForm/save_model/has_add_permission, OperatorKeyAddForm).

Phase C — Seam + gateway (S8, S10):
1. RED: seam introspect with admin-owned paired key → 200 (active owner); gateway `verify_api_key`/`check_ws_token` accept admin principal; `_job_row` admin wildcard subscribes cross-user; non-admin tenancy unchanged (byte-identical).
2. Retarget: `webapp/tests/test_mcp_seam.py:188-204` superuser-refusal pins (the :394 leak-scan superuser decoy survives), gateway tests `event_gateway/test_protocol.py:77 test_superuser_rejected`.
3. GREEN: edit mcp_seam.py, gateway.py.

Phase D — UI (S4, S11 admin_read checkbox, S14, S15, S17):
1. RED: non-superuser staff → /mcp/overview/ 404 (wave-86 pin flips); superuser → 200 stays; base.html renders MCP Overview link for superuser only; ApiKeyAdmin add/change form has no editable admin_read; intake.html no banner block; mcp_docs.html link block superuser-only.
2. Retarget: `webapp/tests/test_mcp_overview_page.py` (:177 test_non_staff_gets_404 survives verbatim — plain user is also non-superuser; :191 staff-non-superuser 200 pin flips; the module's is_staff-regression net is deliberately dissolved by two-tier), `webapp/tests/test_wave86_admin_flag_admin.py:48-82` (admin_read editable pins RETARGET to hidden/disabled; `test_minted_key_defaults_not_admin_read` :88-92 RETAINED unchanged — OR-rule handles admin-owned keys at read time), wave-86 UI pins.
3. GREEN: edit views.py:4545, admin.py ApiKeyAdmin (get_form/exclude or disabled), base.html :475/:485, intake.html, mcp_docs.html:559.

Phase E — gate: full pytest + ruff (relative paths from /app/webapp), serialized runs only.

## Commit plan (reviewable groups, this order)
1. `feat(perm): admin-owned keys authenticate + OR-rule all_users (API+SSE)` — Phase A
2. `feat(perm): operator scope derivation + no on-behalf-of minting (mcp_admin+admin.py)` — Phase B
3. `feat(perm): seam + WSS gateway admin read parity` — Phase C
4. `feat(perm): UI gates collapse to superuser; hide admin_read; drop pickers` — Phase D
5. `docs(perm): README/mcp-docs vocabulary under two-tier` — if time allows; else parked.

## Rollout semantics (round-2 #3): the pre-flight gate is COMMIT-gated, not deploy-gated
The behavior flip rides inside Phase B commits, so the pre-flight must pass BEFORE those commits are written. DONE 2026-12-04 (ledger W87-2): (a)=0, (b)=0 non-admin-owned staff-scope opks, (c)=4 legacy non-admin admin_read keys (safe under OR-rule). Cutover permitted; residual drift window is closed because post-cutover the form writes derived scope.

## Pre-flight (prod, read-only, masked cookie data/prod.cookiehdr)
(a) `/admin/auth/user/?is_staff__exact=1&is_superuser__exact=0` count;
(b) staff-scope opks owned by non-admins via `/admin/scraper/operatorkey/?scope__exact=staff`;
(c) `/admin/scraper/apikey/?admin_read__exact=1` owner column check.
(a) or (b) nonzero → STOP before any behavior-flipping commit; report to owner. (c) is safe under OR-rule.

## Safety rails
- NEVER push; NEVER `git add scratch/` or data/ or proxy.json; verify `git ls-files scratch/` empty at end.
- Serialized pytest (one run at a time, /proc check before launching).
- No env-var removal of LANE1_*/RERUN_TRIAGE knobs; no touching unrelated-wave code.
- Full gate: docker compose exec -T django bash -c single-quoted PYTEST_EXIT recipe; PYTEST_TIMEOUT=240.
