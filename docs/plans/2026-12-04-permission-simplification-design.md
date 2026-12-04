# Permission simplification — true two-tier (admin / non-admin)

**Date:** 2026-12-04 · **Status:** draft for approval
**Trigger:** owner: "ideally there should be only admin and non admins; the whole admin_view is very confusing to me and to explain to others in the team."
**Recon:** full permission inventory (Explore agent, 2026-12-04) — summarized below; file:line anchors are the ground truth this design modifies.

## Intent and the why

"Admin" today means four unrelated things: the `is_superuser` user flag (web visibility),
the `is_staff` user flag (MCP dashboard + operator staff scope), the `ApiKey.admin_read`
per-key grant (cross-user API reads), and the operator-key `scope` field. Wave-86 made
cross-user API access possible but only via a two-step ceremony (mint a key under a
separate non-superuser service account, then tick admin_read in Django admin) that the
owner had to be walked through and finds hard to explain.

Goal: **one admin concept.** A user is either admin or non-admin. Everything admin-ish
derives from that one flag at call time. No per-key admin grants, no service-account
ceremony, no mid-tier user flag in our code.

## Goals / non-goals / anti-goals

- **Goal:** collapse to admin (superuser) vs non-admin for all surfaces we own.
- **Goal:** admins can hold API keys / MCP tokens directly, and those are admin-read by design.
- **Goal:** non-admin behavior is byte-identical on the wire (same tenancy, same 403s).
- **Non-goal:** changing what non-admins can do; fine-grained roles (no RBAC table).
- **Non-goal:** restructuring the four credential *presentations* (pk_/mcp_/opk_/stream token) — mechanics stay.
- **Anti-goal:** any path where an admin's key silently carries more scope than documented, or a non-admin key widens without an explicit grant.
- **Anti-goal:** breaking the partner API contract for existing non-admin keys.

## Approaches considered

1. **True two-tier (CHOSEN)** — admin = superuser; admin-owned keys are automatically
   admin-read; operator scope derived from the owner's role; staff checks collapsed.
2. Vocabulary fix only — keep admin_read + ceremony, rename and document. Rejected:
   leaves the two-step mint the team can't explain.
3. Full RBAC — rejected as overkill for team size; revisit only if approver/viewer
   style roles appear.

## The model after the change

**Admin = `is_superuser`.** One flag, checked at call time everywhere we currently check
either `is_superuser` or `is_staff` for our own surfaces.

| Surface | Today | After |
|---|---|---|
| Web job visibility (`views.py:67-79 _get_job/_user_jobs`) | superuser | unchanged |
| `/mcp/overview/` gate (`views.py:4537`) | `is_staff` | `is_superuser` |
| Model Config, maintenance lock, site delete | superuser | unchanged |
| API cross-user reads (`?all_users`, 9 GET surfaces + SSE) | key has `admin_read=True` | **key owner is admin** OR legacy `admin_read=True` (transition, see Migration) |
| API key ownership (`api/auth.py:33`) | superuser-owned key → 403 | **allowed** (an admin's key is admin-read by design) |
| Intake keys modal (`api/tokens.py:33-52`) | superuser refused + banner | **removed** — admins mint here like everyone; banner + hyperlink go away |
| MCP token mint (`admin.py` save_model, service_user picker) | active non-superuser **picker** — any admin-site user can bind a token to any active user | **picker deleted** — a token always acts as its minter (`service_user := request.user`, field hidden on the form; mint gated to admins) |
| Operator-plane mint (`mcp_admin.py:646-660 _mint`) | self-scope forces owner; **staff-scope may pick any service_user** | **always `service_user := owner`** in both scopes — no on-behalf-of minting anywhere |
| MCP introspect owner check (`mcp_seam.py:160`) | superuser-owned paired key refused | allowed |
| WSS gateway mirror (`gateway.py:78,:108`) | superuser key/token rejected | allowed (owner-admin ⇒ admin-read) |
| Operator key self-scope-with-superuser refusal (`mcp_admin.py:167-171`, `admin.py:816-821`) | refused | **allowed** — an admin's opk is staff-scope by design |
| OperatorKey `scope` field semantics | stored value `self\|staff`, staff re-checked against `is_staff` at call time | **derived at call time from `owner.is_superuser`**; stored column becomes advisory-only (transition) then removed |
| Django admin `admin_read` checkbox on ApiKeyAdmin | editable anywhere | **hidden/disabled** (legacy column; see Migration) |

## Key powers of an admin (the whole list, for the team doc)

1. Web UI: see and act on every user's jobs, approvals, all admin surfaces (as today for superuser).
2. Partner API: their `pk_` key works, and passing `?all_users` on the 9 read surfaces + SSE succeeds (non-admin passing `all_users` still gets the wave-86 403 — unchanged).
3. Cross-user scope is **reads only**. Mutating routes (create/cancel/restart/approve) stay own-only at the API — admins do those in the web UI. (**USER CONFIRMED 2026-12-04.**)
4. MCP: mint their own token (service_user = self); the paired key inherits admin-read automatically — no second step.
5. Operator plane: their opk carries the management plane (staff scope derived).
6. WSS gateway: an admin's key/token **authenticates and may subscribe cross-user**, same read power the API grants via `?all_users` — transport parity. (My call from the builder check: the gateway had no admin-read concept at all; leaving subscribe own-only would make an admin's grant hollow — a superuser owns no jobs, so they could connect but never successfully subscribe to anything. Contained change: the gateway's `user_id = %s` tenancy clauses (`gateway.py:133-161`) accept owner-admin as a wildcard.)

## Non-admin MCP self-serve (how tokens get minted without impersonation)

Minting always acts-as-minter (`service_user := minter`) — but plain users can't reach the
Django admin, so the bootstrap path is: **an admin creates an OperatorKey for a team member
in Django admin → that member self-mints MCP tokens via the operator plane** (`_mint`
self-scope already forces `service_user = owner` — extended to all scopes). Integration
identities are real user accounts that receive their own operator key the same way. No
form picker anywhere; `service_user.is_superuser` validation disappears (an admin may now
be their own service_user).

## Transition procedure (builder-check Q3/Q4/Q6 resolved)

- **Enforcement is pure derivation** for operator scope: `owner.is_superuser ? staff-scope : self-scope` at call time. The stored `scope` column is **ignored** in enforcement from cutover (kept for audit/display only). This is deliberately *not* the OR-pattern used for `admin_read`, because scope has no legacy grant worth honoring.
- **Pre-flight gates cutover**: before deploy, count (a) staff-non-superuser users, (b) staff-scope opks owned by non-admins, (c) admin_read keys not owned by admins. Counts (a)/(b) nonzero → **halt the flip** (ship code gated or hold the deploy) and surface to the owner; count (c) is safe (OR-rule keeps them working).
- The `mcp_admin.py:162` staff-scope-without-staff 403 is replaced by the derivation (a legacy staff-scope opk owned by a non-admin becomes self-scope — this widening is only permitted after pre-flight confirms zero such keys exist).

## What gets deleted (the ceremony)

- The `admin_read` checkbox as a decision (admin-owned = admin-read, automatic).
- The service-account mint dance (wave-86 demo needed: user 12 as service account for admin token id 14).
- The intake modal superuser refusal + banner + hyperlink (tokens.py, intake.html ~3033, test_token_manager.py TestSuperuserMessage pins).
- The `is_staff` checks in views.py:4537, mcp_admin.py:162 (replaced by is_superuser), base.html nav gates (~473, ~490).
- The "Superuser accounts may not hold API keys" 403 in api/auth.py:33 and its mirrors (gateway.py:78,:108, mcp_seam.py:160, tokens.py, mcp_admin.py:167).

## Known tensions this resolves / accepts

- **Original mandate** ("superuser keys bypass every tenant boundary", tokens.py docstring): resolved, not violated — an admin key's extra scope is now the *documented, designed* behavior of an explicitly admin account, not an accident of blanket scope. The 403s that defended against *accidental* admin keys become unnecessary because admin keys are intentional.
- **Dead-key trap** (admin_read tickable on superuser-owned keys that can never authenticate): dissolves — superuser-owned keys authenticate again.
- **staff ≠ superuser gaps** (staff sees MCP dashboard but not other users' jobs): collapsed — any staff non-superuser in the DB loses MCP-dashboard access unless promoted. Recon found no evidence of real staff-non-superuser accounts in prod; verify during implementation (`User.objects.filter(is_staff=True, is_superuser=False)`), and if any exist, surface to owner before flipping.
- **`/jobs/` own-only vs intake library shared-to-everyone** (views.py:3861): NOT touched by this wave (pre-existing inconsistency, orthogonal). Noted for a future pass.

## Migration / compatibility

- `ApiKey.admin_read` column **stays** (legacy): enforcement becomes `admin = owner.is_superuser OR legacy admin_read=True`. Existing wave-86 keys (e.g. paired demo key id 43) keep working unchanged. Column removal is a later cleanup once all admin-read keys are admin-owned.
- `OperatorKey.scope` column stays; call-time derivation `owner.is_superuser ? staff-scope : self-scope`. Existing self-scope opks owned by admins widen (desired); existing staff-scope opks owned by non-superuser staff narrow — same verify-first rule as above.
- Wave-86 API contract for non-admins unchanged (403/422 grammar for `all_users` untouched); MCP passthrough envelope unchanged.
- MCP service (mcp_service/) needs no code change — it forwards the introspected key; admin-read is django-side.

## Implementation surfaces (recon-anchored)

`webapp/scraper/api/auth.py` (drop superuser 403) · `api/views.py:80-103` (`_wants_all_users` → owner-based rule) · `api/tokens.py` (drop refusal; drop operator_hint data) · `views.py:4537` (staff→superuser) · `api/mcp_admin.py:162-171` (derive scope from superuser; mint forced owner) · `api/mcp_seam.py:160` (drop refusal) · `api/sse.py:131-137` (token-path superuser mirror) · `event_gateway/gateway.py:65-161` (mirror + admin cross-user subscribe) · `admin.py` (ApiKeyAdmin hide admin_read; OperatorKeyAddForm drop scope; McpTokenAdmin hide service_user, gate to superuser) · `templates/scraper/intake.html` (banner/hyperlink removal) · `templates/scraper/base.html` (nav gates) · tests: test_token_manager.py, wave-86 suite, mcp_admin suite, gateway tests.

## What's left to the builder

- Exact test-matrix refresh for each touched surface (RED→GREEN per house style).
- Prod pre-flight: count staff-non-superuser users and admin-read keys not owned by admins; report before cutover.
- /mcp/docs/ + README + team-facing permission doc rewrite under the new vocabulary.
- Full gate + e2e per standing rules (E2E on real sites before EB push).
